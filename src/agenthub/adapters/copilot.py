"""Read-only adapter for GitHub Copilot CLI, GitHub Copilot App, and VS Code Copilot Chat."""

from __future__ import annotations

import json
import os
import platform
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from agenthub.adapters.base import BaseAdapter, ScannedSession, derive_title
from agenthub.git_anchor import normalize_remote_url, resolve_project_anchor
from agenthub.models import TranscriptTurn

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", re.MULTILINE)
_SYSTEM_REMINDER_RE = re.compile(r"<system_reminder>[\s\S]*?</system_reminder>", re.IGNORECASE)
_GENERIC_TITLES = {"new session", "new chat", "untitled", "chat", "copilot"}


def _clean_local_path(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip().strip('"').strip("'")
    if not val:
        return None
    if val.startswith("file://localhost/"):
        val = unquote(val[len("file://localhost") :])
    elif val.startswith("file://"):
        val = unquote(val[len("file://") :])
    if len(val) >= 3 and val[0] == "/" and val[2] == ":" and val[1].isalpha():
        val = val[1:]
    # Strip Windows extended-length path prefixes (\\?\C:\... or \\?\UNC\server\share)
    if val.startswith("\\\\?\\UNC\\"):
        val = "\\\\" + val[len("\\\\?\\UNC\\") :]
    elif val.startswith("\\\\?\\"):
        val = val[4:]
    if len(val) > 3:
        val = val.rstrip("/\\")
    return val or None


def _repo_to_remote_hint(repo: str | None, host_type: str | None = None) -> str | None:
    if not repo or not isinstance(repo, str):
        return None
    cleaned = repo.strip().strip("/")
    if not cleaned:
        return None
    if "://" in cleaned or cleaned.startswith("git@"):
        return cleaned
    ht = (host_type or "github").strip().lower()
    if "/" in cleaned and ht in ("", "github", "github.com"):
        return f"https://github.com/{cleaned}"
    return None


def _epoch_ms_to_iso(raw: object) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        if "T" in s or "-" in s[:8]:
            return s
        try:
            num = float(s)
        except ValueError:
            return None
    elif isinstance(raw, (int, float)):
        num = float(raw)
    else:
        return None
    if num <= 0:
        return None
    secs = num / 1000.0 if num > 100_000_000_000 else num
    try:
        return (
            datetime.fromtimestamp(secs, tz=timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
    except (OverflowError, OSError, ValueError):
        return None


def _normalize_title(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    collapsed = " ".join(part.strip() for part in raw.splitlines() if part.strip()).strip()
    if not collapsed or collapsed.lower() in _GENERIC_TITLES:
        return None
    return collapsed[:80] + ("..." if len(collapsed) > 80 else "")


def _is_meaningful_title(raw: str | None) -> bool:
    return _normalize_title(raw) is not None


def _clean_user_text(raw: str) -> str:
    cleaned = _SYSTEM_REMINDER_RE.sub("", raw).strip()
    return cleaned


def _parse_simple_yaml(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    for line in lines:
        if not line or line.startswith((" ", "\t", "#")) or ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip()
        val = v.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def _open_sqlite_ro(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=1.5)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        try:
            conn = sqlite3.connect(str(db_path), timeout=1.5)
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.Error:
            return None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(r[1]) for r in rows}
    except sqlite3.Error:
        return set()


@dataclass
class _AppSessionMeta:
    title: str | None = None
    branch: str | None = None
    source_path: str | None = None
    main_repo_path: str | None = None
    remote_hint: str | None = None
    parent_refs: list[str] = field(default_factory=list)
    start_commit: str | None = None
    end_commit: str | None = None
    status: str = "done"


def _load_app_metadata(copilot_dir: Path) -> dict[str, _AppSessionMeta]:
    """Best-effort read-only enrichment from GitHub Copilot App's `~/.copilot/data.db`."""
    conn = _open_sqlite_ro(copilot_dir / "data.db")
    if conn is None:
        return {}

    meta_by_id: dict[str, _AppSessionMeta] = {}
    try:
        s_cols = _table_columns(conn, "sessions")
        if "id" not in s_cols:
            return {}
        w_cols = _table_columns(conn, "workspaces")
        p_cols = _table_columns(conn, "projects")

        if "session_id" in w_cols and "id" in p_cols and "project_id" in w_cols:
            query = """
                SELECT
                    s.id AS sid,
                    s.title AS s_title,
                    s.forked_from_session_id AS forked_from,
                    s.is_running AS is_running,
                    w.branch AS w_branch,
                    w.name AS w_name,
                    w.source_path AS source_path,
                    w.creator_session_id AS creator_sid,
                    p.main_repo_path AS main_repo_path,
                    p.github_owner AS gh_owner,
                    p.github_repo AS gh_repo
                FROM sessions s
                LEFT JOIN workspaces w ON w.session_id = s.id
                LEFT JOIN projects p ON p.id = w.project_id
            """
            for row in conn.execute(query).fetchall():
                sid = str(row["sid"] or "").strip()
                if not sid:
                    continue
                m = meta_by_id.setdefault(sid, _AppSessionMeta())
                s_title = _normalize_title(row["s_title"])
                w_name = _normalize_title(row["w_name"])
                if s_title:
                    m.title = s_title
                elif w_name:
                    m.title = w_name
                if row["w_branch"] and str(row["w_branch"]).strip():
                    m.branch = str(row["w_branch"]).strip()
                if row["source_path"]:
                    m.source_path = _clean_local_path(str(row["source_path"]))
                if row["main_repo_path"]:
                    m.main_repo_path = _clean_local_path(str(row["main_repo_path"]))
                if row["gh_owner"] and row["gh_repo"]:
                    m.remote_hint = f"https://github.com/{row['gh_owner']}/{row['gh_repo']}"
                if row["is_running"]:
                    m.status = "running"
                for pref in (row["forked_from"], row["creator_sid"]):
                    if (
                        isinstance(pref, str)
                        and pref.strip()
                        and pref.strip() != sid
                        and pref.strip() not in m.parent_refs
                    ):
                        m.parent_refs.append(pref.strip())
        else:
            title_expr = "title" if "title" in s_cols else "NULL"
            fork_expr = "forked_from_session_id" if "forked_from_session_id" in s_cols else "NULL"
            run_expr = "is_running" if "is_running" in s_cols else "0"
            for row in conn.execute(
                f"SELECT id AS sid, {title_expr} AS s_title, {fork_expr} AS forked_from, {run_expr} AS is_running FROM sessions"
            ).fetchall():
                sid = str(row["sid"] or "").strip()
                if not sid:
                    continue
                m = meta_by_id.setdefault(sid, _AppSessionMeta())
                s_t = _normalize_title(row["s_title"])
                if s_t:
                    m.title = s_t
                if row["is_running"]:
                    m.status = "running"
                pref = row["forked_from"]
                if isinstance(pref, str) and pref.strip() and pref.strip() != sid:
                    m.parent_refs.append(pref.strip())

        cpl_cols = _table_columns(conn, "chat_parent_links")
        if {"session_id", "parent_session_id"}.issubset(cpl_cols):
            for row in conn.execute(
                "SELECT session_id, parent_session_id FROM chat_parent_links"
            ).fetchall():
                sid = str(row["session_id"] or "").strip()
                pid = str(row["parent_session_id"] or "").strip()
                if sid and pid and pid != sid:
                    m = meta_by_id.setdefault(sid, _AppSessionMeta())
                    if pid not in m.parent_refs:
                        m.parent_refs.append(pid)

        chk_cols = _table_columns(conn, "session_checkpoints")
        if {"session_id", "commit_sha"}.issubset(chk_cols):
            order_col = "created_at" if "created_at" in chk_cols else "rowid"
            for row in conn.execute(
                f"SELECT session_id, commit_sha FROM session_checkpoints ORDER BY {order_col} ASC"
            ).fetchall():
                sid = str(row["session_id"] or "").strip()
                sha = str(row["commit_sha"] or "").strip()
                if not sid or not sha:
                    continue
                short_sha = sha[:10]
                m = meta_by_id.setdefault(sid, _AppSessionMeta())
                if m.start_commit is None:
                    m.start_commit = short_sha
                m.end_commit = short_sha
    except sqlite3.Error:
        pass
    finally:
        conn.close()

    return meta_by_id


def _default_vscode_storage_dirs() -> list[Path]:
    sys_name = platform.system()
    home = Path.home()
    bases: list[Path] = []
    if sys_name == "Windows":
        appdata = os.environ.get("APPDATA")
        if appdata:
            bases.append(Path(appdata))
        bases.append(home / "AppData" / "Roaming")
    elif sys_name == "Darwin":
        bases.append(home / "Library" / "Application Support")
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        if xdg:
            bases.append(Path(xdg))
        bases.append(home / ".config")

    out: list[Path] = []
    seen: set[str] = set()
    for b in bases:
        for variant in ("Code", "Code - Insiders"):
            cand = b / variant / "User" / "workspaceStorage"
            key = str(cand)
            if key not in seen and cand.exists():
                seen.add(key)
                out.append(cand)
    return out


def _relativize_file(raw_path: str, cwd: str | None) -> str | None:
    cleaned = _clean_local_path(raw_path)
    if not cleaned:
        return None
    norm_f = cleaned.replace("\\", "/")
    # Ignore internal Copilot scratch/memory paths when collecting repo touched files
    if "/.copilot/" in norm_f:
        return None
    rel = cleaned
    if cwd:
        cwd_norm = cwd.replace("\\", "/").rstrip("/")
        f_cmp = norm_f.lower() if os.name == "nt" else norm_f
        c_cmp = cwd_norm.lower() if os.name == "nt" else cwd_norm
        if f_cmp == c_cmp:
            return None
        if f_cmp.startswith(c_cmp + "/"):
            rel = norm_f[len(cwd_norm) + 1 :]
    if len(rel) >= 240:
        return None
    return rel


def _extract_paths_from_tool_args(args: object) -> list[str]:
    found: list[str] = []
    if isinstance(args, str):
        for m in _PATCH_FILE_RE.findall(args):
            if m.strip():
                found.append(m.strip())
        if args.lstrip().startswith("{"):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                return found
    if isinstance(args, dict):
        for key in ("path", "file_path", "target_file", "filePath", "TargetFile"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                found.append(val.strip())
        patch_txt = args.get("patch") or args.get("diff") or args.get("input")
        if isinstance(patch_txt, str):
            for m in _PATCH_FILE_RE.findall(patch_txt):
                if m.strip():
                    found.append(m.strip())
    return found


def _reconstruct_vscode_delta_jsonl(raw_text: str) -> dict[str, Any]:
    state: dict[str, Any] = {}
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        kind = obj.get("kind")
        if kind == 0:
            v = obj.get("v")
            state = v if isinstance(v, dict) else {}
            continue
        path = obj.get("k")
        if not isinstance(path, list) or not path:
            continue
        cur: Any = state
        ok = True
        for seg in path[:-1]:
            if (
                isinstance(cur, dict) and isinstance(seg, str) and seg in cur
            ) or (
                isinstance(cur, list) and isinstance(seg, int) and 0 <= seg < len(cur)
            ):
                cur = cur[seg]
            else:
                ok = False
                break
        if not ok:
            continue
        last = path[-1]
        if kind == 1:
            if isinstance(cur, dict) and isinstance(last, str):
                cur[last] = obj.get("v")
            elif (
                isinstance(cur, list)
                and isinstance(last, int)
                and 0 <= last < len(cur)
            ):
                cur[last] = obj.get("v")
        elif kind == 2:
            target = None
            if isinstance(cur, dict) and isinstance(last, str):
                target = cur.get(last)
            elif isinstance(cur, list) and isinstance(last, int) and 0 <= last < len(cur):
                target = cur[last]
            if isinstance(target, list):
                value = obj.get("v")
                items = value if isinstance(value, list) else []
                idx = obj.get("i")
                if isinstance(idx, int) and 0 <= idx <= len(target):
                    target[idx:] = items
                else:
                    target.extend(items)
        elif kind == 3:
            if isinstance(cur, dict) and isinstance(last, str):
                cur.pop(last, None)
    return state


def _extract_vscode_response_text(resp_items: object) -> tuple[str, list[str]]:
    if isinstance(resp_items, str):
        return resp_items.strip(), []
    if not isinstance(resp_items, list):
        return "", []
    chunks: list[str] = []
    touched: list[str] = []
    for item in resp_items:
        if isinstance(item, str):
            chunks.append(item)
            continue
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind in (None, "markdownContent"):
            val = item.get("value")
            if isinstance(val, str):
                chunks.append(val)
            elif isinstance(val, dict) and isinstance(val.get("value"), str):
                chunks.append(val["value"])
        elif kind in ("textEditGroup", "codeblockUri"):
            uri = item.get("uri")
            if isinstance(uri, dict):
                fs_p = uri.get("fsPath") or uri.get("path")
                if isinstance(fs_p, str) and fs_p.strip():
                    touched.append(fs_p.strip())
            elif isinstance(uri, str) and uri.strip():
                touched.append(uri.strip())
    return "".join(chunks).strip(), touched


class CopilotAdapter(BaseAdapter):
    """Scans GitHub Copilot CLI/App (`~/.copilot`) and VS Code Copilot Chat (`chatSessions`)."""

    name = "copilot"

    def __init__(
        self,
        copilot_dir: Path | None = None,
        vscode_storage_dirs: list[Path] | None = None,
    ) -> None:
        self.copilot_dir = (copilot_dir or Path.home() / ".copilot").expanduser()
        if vscode_storage_dirs is not None:
            self.vscode_storage_dirs = [Path(p).expanduser() for p in vscode_storage_dirs]
        elif copilot_dir is not None:
            self.vscode_storage_dirs = []
        else:
            self.vscode_storage_dirs = _default_vscode_storage_dirs()

    def scan(
        self,
        project_filter: Path | None = None,
        limit: int | None = None,
    ) -> list[ScannedSession]:
        filter_resolved: Path | None = None
        filter_norm_remote: str | None = None
        if project_filter:
            filter_resolved = project_filter.expanduser().resolve()
            f_anchor = resolve_project_anchor(filter_resolved)
            filter_norm_remote = normalize_remote_url(f_anchor.remote_url)

        app_meta = _load_app_metadata(self.copilot_dir)
        collected: list[ScannedSession] = []
        seen_ids: set[str] = set()

        # 1. Primary: ~/.copilot/session-state/<id>/events.jsonl
        ss_dir = self.copilot_dir / "session-state"
        if ss_dir.exists():
            event_files = sorted(
                ss_dir.glob("*/events.jsonl"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if limit and limit > 0 and not filter_resolved:
                event_files = event_files[: max(limit * 3, 60)]
            for ev_path in event_files:
                sid = ev_path.parent.name
                parsed = self._parse_session_state_dir(ev_path.parent, app_meta.get(sid))
                if not parsed or not parsed.turns:
                    continue
                seen_ids.add(parsed.source_session_id)
                if filter_resolved and not self._matches_filter(
                    parsed, app_meta.get(sid), filter_resolved, filter_norm_remote
                ):
                    continue
                collected.append(parsed)

        # 2. Fallback: ~/.copilot/session-store.db for sessions without events.jsonl
        for parsed in self._scan_session_store_db(seen_ids, app_meta):
            seen_ids.add(parsed.source_session_id)
            if filter_resolved and not self._matches_filter(
                parsed, app_meta.get(parsed.source_session_id), filter_resolved, filter_norm_remote
            ):
                continue
            collected.append(parsed)

        # 3. VS Code Copilot Chat: workspaceStorage/*/chatSessions/*.{jsonl,json}
        for parsed in self._scan_vscode_chats(seen_ids):
            seen_ids.add(parsed.source_session_id)
            if filter_resolved and not self._matches_filter(
                parsed, None, filter_resolved, filter_norm_remote
            ):
                continue
            collected.append(parsed)

        collected.sort(
            key=lambda s: (s.ended_at or s.started_at or "", s.source_session_id),
            reverse=True,
        )
        if limit and limit > 0:
            return collected[:limit]
        return collected

    def scan_single(
        self,
        session_id: str,
        transcript_path: Path | str | None = None,
        cwd_hint: str | None = None,
    ) -> ScannedSession | None:
        """Fast single-session parser for GitHub Copilot incremental sync."""
        app_meta = _load_app_metadata(self.copilot_dir)
        meta = app_meta.get(session_id)

        if transcript_path:
            tp = Path(transcript_path).expanduser()
            if tp.exists():
                if tp.is_dir():
                    parsed = self._parse_session_state_dir(tp, meta)
                elif tp.name == "events.jsonl":
                    parsed = self._parse_session_state_dir(tp.parent, meta)
                else:
                    parsed = self._parse_vscode_chat_file(tp, workspace_cwd=cwd_hint)
                if parsed and parsed.turns:
                    if cwd_hint and not parsed.cwd:
                        parsed.cwd = _clean_local_path(cwd_hint)
                    return parsed

        state_dir = self.copilot_dir / "session-state" / session_id
        if (state_dir / "events.jsonl").exists():
            parsed = self._parse_session_state_dir(state_dir, meta)
            if parsed and parsed.turns:
                if cwd_hint and not parsed.cwd:
                    parsed.cwd = _clean_local_path(cwd_hint)
                return parsed

        for parsed in self._scan_session_store_db(set(), app_meta, target_session_id=session_id):
            if cwd_hint and not parsed.cwd:
                parsed.cwd = _clean_local_path(cwd_hint)
            return parsed

        for ws_root in self.vscode_storage_dirs:
            for ext in ("jsonl", "json"):
                for match in ws_root.glob(f"*/chatSessions/{session_id}.{ext}"):
                    ws_cwd = self._read_vscode_workspace_cwd(match.parent.parent) or cwd_hint
                    parsed = self._parse_vscode_chat_file(match, workspace_cwd=ws_cwd)
                    if parsed and parsed.turns:
                        return parsed
        return None

    @staticmethod
    def _matches_filter(
        sess: ScannedSession,
        meta: _AppSessionMeta | None,
        filter_resolved: Path,
        filter_norm_remote: str | None,
    ) -> bool:
        candidate_paths = [sess.cwd]
        if meta:
            candidate_paths.extend([meta.source_path, meta.main_repo_path])
        for raw_p in candidate_paths:
            if not raw_p:
                continue
            try:
                res = Path(raw_p).expanduser().resolve()
                if res == filter_resolved or filter_resolved in res.parents:
                    return True
            except OSError:
                continue
        return bool(
            filter_norm_remote
            and sess.remote_hint
            and normalize_remote_url(sess.remote_hint) == filter_norm_remote
        )

    def _parse_session_state_dir(
        self,
        session_dir: Path,
        meta: _AppSessionMeta | None = None,
    ) -> ScannedSession | None:
        ev_file = session_dir / "events.jsonl"
        if not ev_file.exists():
            return None

        ws = _parse_simple_yaml(session_dir / "workspace.yaml")
        session_id = ws.get("id") or session_dir.name
        cwd = _clean_local_path(ws.get("git_root") or ws.get("cwd"))
        branch = ws.get("branch") or (meta.branch if meta else None)
        remote_hint = _repo_to_remote_hint(ws.get("repository"), ws.get("host_type")) or (
            meta.remote_hint if meta else None
        )
        ws_title = _normalize_title(ws.get("name"))

        started_at: str | None = ws.get("created_at") or None
        ended_at: str | None = None
        model: str | None = None
        turns: list[TranscriptTurn] = []
        raw_touched: list[str] = []
        parent_refs: list[str] = list(meta.parent_refs) if meta else []

        try:
            lines = ev_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None

        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue

            ts = rec.get("timestamp") if isinstance(rec.get("timestamp"), str) else None
            if ts:
                if started_at is None:
                    started_at = ts
                ended_at = ts

            etype = rec.get("type")
            data = rec.get("data")
            if not isinstance(data, dict):
                data = {}

            if etype == "session.start":
                if isinstance(data.get("sessionId"), str) and data["sessionId"].strip():
                    session_id = data["sessionId"].strip()
                if isinstance(data.get("startTime"), str) and not started_at:
                    started_at = data["startTime"]
                if isinstance(data.get("selectedModel"), str) and data["selectedModel"].strip():
                    model = data["selectedModel"].strip()
                ctx = data.get("context")
                if isinstance(ctx, dict):
                    if not cwd:
                        cwd = _clean_local_path(ctx.get("gitRoot") or ctx.get("cwd"))
                    if not branch and isinstance(ctx.get("branch"), str) and ctx["branch"].strip():
                        branch = ctx["branch"].strip()
                    if not remote_hint and isinstance(ctx.get("repository"), str):
                        remote_hint = _repo_to_remote_hint(ctx.get("repository"))

            elif etype == "session.model_change":
                if isinstance(data.get("newModel"), str) and data["newModel"].strip():
                    model = data["newModel"].strip()

            elif etype == "session.auto_mode_resolved":
                if isinstance(data.get("chosenModel"), str) and data["chosenModel"].strip():
                    model = data["chosenModel"].strip()

            elif etype == "user.message":
                raw_u = data.get("content")
                if isinstance(raw_u, str):
                    text_u = _clean_user_text(raw_u)
                    if text_u and (not turns or turns[-1].role != "user" or turns[-1].text != text_u):
                        turns.append(TranscriptTurn(role="user", text=text_u, timestamp=ts))

            elif etype == "assistant.message":
                raw_model = data.get("model")
                msg_model = (
                    raw_model.strip()
                    if isinstance(raw_model, str) and raw_model.strip()
                    else model
                )
                raw_a = data.get("content")
                if isinstance(raw_a, str) and raw_a.strip():
                    text_a = raw_a.strip()
                    if not turns or turns[-1].role != "agent" or turns[-1].text != text_a:
                        turns.append(
                            TranscriptTurn(role="agent", text=text_a, timestamp=ts, model=msg_model)
                        )
                treqs = data.get("toolRequests")
                if isinstance(treqs, list):
                    for tr in treqs:
                        if isinstance(tr, dict):
                            raw_touched.extend(_extract_paths_from_tool_args(tr.get("arguments")))

            elif etype in ("tool.execution_start", "external_tool.requested"):
                tname = str(data.get("toolName") or "").lower()
                if tname in ("edit", "create", "apply_patch", "write_file", "delete", "rename"):
                    raw_touched.extend(_extract_paths_from_tool_args(data.get("arguments")))

        if not any(t.role == "user" for t in turns):
            return None

        # Treat internal ~/.copilot/chats/* scratch directories as standalone chats without a repo cwd
        if cwd and "/.copilot/chats/" in cwd.replace("\\", "/"):
            cwd = None

        # Fall back to App source_path / main_repo_path if worktree path was cleaned up
        if meta and (not cwd or not Path(cwd).exists()):
            for fallback_p in (meta.source_path, meta.main_repo_path):
                if fallback_p and Path(fallback_p).exists():
                    cwd = fallback_p
                    break
            if not cwd:
                cwd = meta.source_path or meta.main_repo_path

        files: list[str] = []
        seen_f: set[str] = set()
        for rp in raw_touched:
            rel = _relativize_file(rp, cwd)
            if rel and rel not in seen_f:
                seen_f.add(rel)
                files.append(rel)

        title = (
            ws_title
            or (meta.title if meta and meta.title else None)
            or derive_title(turns, f"copilot-{session_id[:8]}")
        )

        return ScannedSession(
            agent="copilot",
            source_session_id=session_id,
            title=title,
            turns=turns,
            cwd=cwd,
            remote_hint=remote_hint,
            branch=branch,
            start_commit=meta.start_commit if meta else None,
            end_commit=meta.end_commit if meta else None,
            files=files[:40],
            parent_refs=parent_refs,
            started_at=started_at,
            ended_at=ended_at or ws.get("updated_at") or started_at,
            status=meta.status if meta else "done",
        )

    def _scan_session_store_db(
        self,
        exclude_ids: set[str],
        app_meta: dict[str, _AppSessionMeta],
        target_session_id: str | None = None,
    ) -> list[ScannedSession]:
        conn = _open_sqlite_ro(self.copilot_dir / "session-store.db")
        if conn is None:
            return []

        out: list[ScannedSession] = []
        try:
            s_cols = _table_columns(conn, "sessions")
            t_cols = _table_columns(conn, "turns")
            if "id" not in s_cols or "session_id" not in t_cols:
                return []

            if target_session_id:
                s_rows = conn.execute(
                    "SELECT * FROM sessions WHERE id = ?", (target_session_id,)
                ).fetchall()
            else:
                s_rows = conn.execute(
                    "SELECT * FROM sessions ORDER BY COALESCE(updated_at, created_at) DESC"
                ).fetchall()

            has_files_tbl = {"session_id", "file_path"}.issubset(_table_columns(conn, "session_files"))

            for srow in s_rows:
                sid = str(srow["id"] or "").strip()
                if not sid or sid in exclude_ids:
                    continue
                t_rows = conn.execute(
                    "SELECT user_message, assistant_response, timestamp FROM turns WHERE session_id = ? ORDER BY turn_index ASC",
                    (sid,),
                ).fetchall()
                turns: list[TranscriptTurn] = []
                for trow in t_rows:
                    ts = str(trow["timestamp"]) if trow["timestamp"] else None
                    u_txt = _clean_user_text(str(trow["user_message"] or ""))
                    a_txt = str(trow["assistant_response"] or "").strip()
                    if u_txt:
                        turns.append(TranscriptTurn(role="user", text=u_txt, timestamp=ts))
                    if a_txt:
                        turns.append(TranscriptTurn(role="agent", text=a_txt, timestamp=ts))
                if not any(t.role == "user" for t in turns):
                    continue

                meta = app_meta.get(sid)
                cwd = _clean_local_path(srow["cwd"] if "cwd" in s_cols else None)
                if cwd and "/.copilot/chats/" in cwd.replace("\\", "/"):
                    cwd = None
                if meta and (not cwd or not Path(cwd).exists()):
                    cwd = meta.source_path or meta.main_repo_path or cwd

                repo = srow["repository"] if "repository" in s_cols else None
                htype = srow["host_type"] if "host_type" in s_cols else None
                remote_hint = _repo_to_remote_hint(repo, htype) or (meta.remote_hint if meta else None)
                branch = (srow["branch"] if "branch" in s_cols and srow["branch"] else None) or (
                    meta.branch if meta else None
                )

                files: list[str] = []
                if has_files_tbl:
                    seen_f: set[str] = set()
                    for frow in conn.execute(
                        "SELECT file_path FROM session_files WHERE session_id = ? ORDER BY id ASC",
                        (sid,),
                    ).fetchall():
                        rel = _relativize_file(str(frow["file_path"] or ""), cwd)
                        if rel and rel not in seen_f:
                            seen_f.add(rel)
                            files.append(rel)

                raw_sum = srow["summary"] if "summary" in s_cols else None
                title = (
                    (meta.title if meta and meta.title else None)
                    or (str(raw_sum).strip()[:72] if _is_meaningful_title(raw_sum) else None)
                    or derive_title(turns, f"copilot-{sid[:8]}")
                )
                started_at = (
                    str(srow["created_at"])
                    if "created_at" in s_cols and srow["created_at"]
                    else (turns[0].timestamp if turns else None)
                )
                ended_at = (
                    str(srow["updated_at"])
                    if "updated_at" in s_cols and srow["updated_at"]
                    else (turns[-1].timestamp if turns else started_at)
                )

                out.append(
                    ScannedSession(
                        agent="copilot",
                        source_session_id=sid,
                        title=title,
                        turns=turns,
                        cwd=cwd,
                        remote_hint=remote_hint,
                        branch=branch,
                        start_commit=meta.start_commit if meta else None,
                        end_commit=meta.end_commit if meta else None,
                        files=files[:40],
                        parent_refs=list(meta.parent_refs) if meta else [],
                        started_at=started_at,
                        ended_at=ended_at,
                        status=meta.status if meta else "done",
                    )
                )
        except sqlite3.Error:
            pass
        finally:
            conn.close()
        return out

    @staticmethod
    def _read_vscode_workspace_cwd(ws_hash_dir: Path) -> str | None:
        ws_json = ws_hash_dir / "workspace.json"
        if not ws_json.exists():
            return None
        try:
            data = json.loads(ws_json.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        raw = data.get("folder") or data.get("workspace")
        if isinstance(raw, str):
            p = _clean_local_path(raw)
            if p and p.endswith(".code-workspace"):
                return str(Path(p).parent)
            return p
        return None

    def _scan_vscode_chats(self, exclude_ids: set[str]) -> list[ScannedSession]:
        out: list[ScannedSession] = []
        seen_local: set[str] = set(exclude_ids)
        candidates: list[tuple[float, Path, str | None]] = []

        for ws_root in self.vscode_storage_dirs:
            if not ws_root.exists():
                continue
            for cs_dir in ws_root.glob("*/chatSessions"):
                if not cs_dir.is_dir():
                    continue
                ws_cwd = self._read_vscode_workspace_cwd(cs_dir.parent)
                for cf in cs_dir.iterdir():
                    if cf.suffix.lower() not in (".jsonl", ".json") or not cf.is_file():
                        continue
                    try:
                        mtime = cf.stat().st_mtime
                    except OSError:
                        mtime = 0.0
                    candidates.append((mtime, cf, ws_cwd))

        candidates.sort(key=lambda t: t[0], reverse=True)
        for _, cf, ws_cwd in candidates:
            if cf.stem in seen_local:
                continue
            parsed = self._parse_vscode_chat_file(cf, workspace_cwd=ws_cwd)
            if not parsed or not parsed.turns or parsed.source_session_id in seen_local:
                continue
            seen_local.add(parsed.source_session_id)
            out.append(parsed)
        return out

    def _parse_vscode_chat_file(
        self,
        chat_file: Path,
        workspace_cwd: str | None = None,
    ) -> ScannedSession | None:
        try:
            raw = chat_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        if not raw.strip():
            return None

        if chat_file.suffix.lower() == ".jsonl":
            state = _reconstruct_vscode_delta_jsonl(raw)
        else:
            try:
                loaded = json.loads(raw)
                state = loaded if isinstance(loaded, dict) else {}
            except json.JSONDecodeError:
                return None

        reqs = state.get("requests")
        if not isinstance(reqs, list) or not reqs:
            return None

        sid = str(state.get("sessionId") or chat_file.stem).strip()
        started_at = _epoch_ms_to_iso(state.get("creationDate"))
        ended_at = started_at
        turns: list[TranscriptTurn] = []
        raw_touched: list[str] = []

        for req in reqs:
            if not isinstance(req, dict) or req.get("hiddenFromTranscript"):
                continue
            ts = _epoch_ms_to_iso(req.get("timestamp"))
            resp_ts = _epoch_ms_to_iso(req.get("responseTimestamp")) or ts
            if ts and started_at is None:
                started_at = ts
            if resp_ts:
                ended_at = resp_ts

            msg = req.get("message")
            u_text = ""
            if isinstance(msg, dict) and isinstance(msg.get("text"), str):
                u_text = msg["text"].strip()
            elif isinstance(msg, str):
                u_text = msg.strip()
            if u_text:
                turns.append(TranscriptTurn(role="user", text=u_text, timestamp=ts))

            model_id = req.get("modelId") if isinstance(req.get("modelId"), str) else None
            a_text, r_files = _extract_vscode_response_text(req.get("response"))
            raw_touched.extend(r_files)
            if a_text:
                turns.append(
                    TranscriptTurn(role="agent", text=a_text, timestamp=resp_ts, model=model_id)
                )

        if not any(t.role == "user" for t in turns):
            return None

        cwd = _clean_local_path(workspace_cwd)
        files: list[str] = []
        seen_f: set[str] = set()
        for rp in raw_touched:
            rel = _relativize_file(rp, cwd)
            if rel and rel not in seen_f:
                seen_f.add(rel)
                files.append(rel)

        custom_title = _normalize_title(state.get("customTitle"))
        title = custom_title or derive_title(turns, f"copilot-{sid[:8]}")

        return ScannedSession(
            agent="copilot",
            source_session_id=sid,
            title=title,
            turns=turns,
            cwd=cwd,
            files=files[:40],
            started_at=started_at,
            ended_at=ended_at,
            status="done",
        )
