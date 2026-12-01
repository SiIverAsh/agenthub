"""Read-only adapter for local Antigravity brain transcripts and project registry."""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

import httpx

from agenthub.adapters.base import BaseAdapter, ScannedSession, derive_title
from agenthub.models import TranscriptTurn

_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>")
_FILE_URL_RE = re.compile(r"file://(/[^)\s\"'#]+|[A-Za-z]:[^)\s\"'#]+)")
_ABS_PATH_RE = re.compile(r"(/(?:Users|home|data|workspace|opt|srv|Volumes|mnt|root|tmp|var|private)/[^\s\"'`,;)]+)")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SUBAGENT_CID_RE = re.compile(r'"conversationId"\s*:\s*"([0-9a-fA-F-]{16,})"')


def _unwrap_user_request(raw: str) -> str:
    m = _USER_REQUEST_RE.search(raw)
    if m:
        return m.group(1).strip()
    # Skip system-only injected messages without explicit user request
    if raw.lstrip().startswith("The following is a <SYSTEM_MESSAGE>"):
        return ""
    return raw.strip()


def _decode_file_uri(uri: str) -> str | None:
    uri = uri.strip()
    if uri.startswith("file://localhost/"):
        decoded = unquote(uri[len("file://localhost") :])
    elif uri.startswith("file://"):
        decoded = unquote(uri[len("file://") :])
    elif uri.startswith("/") or _WIN_DRIVE_RE.match(uri):
        decoded = unquote(uri)
    else:
        return None
    # Strip Windows leading slash before drive letter (e.g. /C:/foo -> C:/foo)
    if len(decoded) >= 3 and decoded[0] == "/" and decoded[2] == ":" and decoded[1].isalpha():
        decoded = decoded[1:]
    if len(decoded) > 1:
        decoded = decoded.rstrip("/")
    return decoded or None


def _load_known_project_roots(projects_dir: Path) -> list[Path]:
    roots: list[Path] = []
    if not projects_dir.exists():
        return roots
    for pf in sorted(projects_dir.glob("*.json")):
        try:
            data = json.loads(pf.read_text(encoding="utf-8"))
        except Exception:
            continue

        # Real Antigravity format: projectResources.resources[].folderUri
        proj_res = data.get("projectResources")
        if isinstance(proj_res, dict):
            resources = proj_res.get("resources")
            if isinstance(resources, list):
                for res in resources:
                    if isinstance(res, dict):
                        for uk in ("folderUri", "uri", "path"):
                            raw_u = res.get(uk)
                            if isinstance(raw_u, str):
                                decoded = _decode_file_uri(raw_u)
                                if decoded:
                                    p = Path(decoded).expanduser()
                                    if p not in roots:
                                        roots.append(p)

        # Fallback generic keys
        for key in ("path", "root", "workspace", "workspacePath", "directory"):
            val = data.get(key)
            if isinstance(val, str):
                decoded = _decode_file_uri(val)
                if decoded:
                    p = Path(decoded).expanduser()
                    if p not in roots:
                        roots.append(p)
        workspaces = data.get("workspaces")
        if isinstance(workspaces, list):
            for w in workspaces:
                raw_u = w if isinstance(w, str) else (w.get("path") or w.get("folderUri") if isinstance(w, dict) else None)
                if isinstance(raw_u, str):
                    decoded = _decode_file_uri(raw_u)
                    if decoded:
                        p = Path(decoded).expanduser()
                        if p not in roots:
                            roots.append(p)

    # Also include symlink-resolved variants (e.g. macOS /var -> /private/var)
    expanded: list[Path] = []
    for p in roots:
        if p not in expanded:
            expanded.append(p)
        if p.exists():
            try:
                rp = p.resolve()
                if rp not in expanded:
                    expanded.append(rp)
            except OSError:
                pass
    # Prefer deeper paths first for prefix matching
    expanded.sort(key=lambda p: len(str(p)), reverse=True)
    return expanded


def _fetch_live_conversation_meta() -> dict[str, dict[str, str | None]]:
    """Best-effort enrichment from local Antigravity ConversationService when env vars exist."""
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if not ls_addr or not csrf:
        return {}
    url = f"http://{ls_addr}/product.v1.ConversationService/ListConversations"
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": csrf,
    }
    try:
        with httpx.Client(timeout=2.0, trust_env=False) as client:
            resp = client.post(url, headers=headers, json={"pageSize": 200})
        if resp.status_code != 200:
            return {}
        data = resp.json()
    except Exception:
        return {}

    meta: dict[str, dict[str, str | None]] = {}
    convs = data.get("conversations") or []
    for c in convs:
        if not isinstance(c, dict):
            continue
        cid = c.get("conversationId") or c.get("id")
        if not isinstance(cid, str) or not cid:
            continue
        ann = c.get("annotations") if isinstance(c.get("annotations"), dict) else {}
        title = ann.get("title") or c.get("title") # type: ignore
        parent_id = c.get("parentConversationId")
        ws_path: str | None = None
        for wk in ("workspaceUris", "workspaces"):
            wlist = c.get(wk)
            if isinstance(wlist, list) and wlist:
                first = wlist[0]
                if isinstance(first, str):
                    ws_path = _decode_file_uri(first)
                elif isinstance(first, dict):
                    raw = first.get("folderUri") or first.get("uri") or first.get("path")
                    if isinstance(raw, str):
                        ws_path = _decode_file_uri(raw)
                if ws_path:
                    break
        meta[cid] = {
            "title": str(title).strip() if isinstance(title, str) and title.strip() else None,
            "parent_id": str(parent_id) if isinstance(parent_id, str) and parent_id else None,
            "cwd": ws_path,
        }
    return meta


def _infer_workspace_from_paths(paths: list[str], known_roots: list[Path]) -> str | None:
    counts: Counter[str] = Counter()
    for raw in paths:
        decoded = unquote(raw)
        norm_dec = decoded.replace("\\", "/")
        # Skip internal Antigravity brain / builtin / config paths when inferring user project
        if "/.gemini/antigravity/" in norm_dec or "/.gemini/config/" in norm_dec:
            continue
        matched = False
        dec_cmp = norm_dec.rstrip("/").lower() if os.name == "nt" else norm_dec.rstrip("/")
        for kr in known_roots:
            kr_str = str(kr)
            kr_norm = kr_str.replace("\\", "/").rstrip("/")
            kr_cmp = kr_norm.lower() if os.name == "nt" else kr_norm
            if dec_cmp == kr_cmp or dec_cmp.startswith(kr_cmp + "/"):
                counts[kr_str] += 4
                matched = True
                break
        if matched:
            continue
        p = Path(decoded)
        # Walk up to find a .git directory or .agenthub-project anchor if path exists
        cur = p if p.is_dir() else p.parent
        for _ in range(8):
            if cur == cur.parent:
                break
            if (cur / ".git").exists() or (cur / ".agenthub-project").exists():
                counts[str(cur)] += 2
                break
            cur = cur.parent
    if not counts:
        return None
    return counts.most_common(1)[0][0]


class AntigravityAdapter(BaseAdapter):
    name = "antigravity"

    def __init__(
        self,
        brain_dir: Path | None = None,
        projects_config_dir: Path | None = None,
        use_live_service: bool = True,
    ) -> None:
        self.brain_dir = (
            brain_dir or Path.home() / ".gemini" / "antigravity" / "brain"
        ).expanduser()
        self.projects_config_dir = (
            projects_config_dir or Path.home() / ".gemini" / "config" / "projects"
        ).expanduser()
        self.use_live_service = use_live_service

    def scan(
        self,
        project_filter: Path | None = None,
        limit: int | None = None,
    ) -> list[ScannedSession]:
        if not self.brain_dir.exists():
            return []

        known_roots = _load_known_project_roots(self.projects_config_dir)
        live_meta = _fetch_live_conversation_meta() if self.use_live_service else {}
        filter_resolved = project_filter.expanduser().resolve() if project_filter else None

        transcript_files = list(self.brain_dir.glob("*/.system_generated/logs/transcript.jsonl"))
        transcript_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        # Bound pre-parse work when caller asks for a small recent window without project filtering
        if limit and not filter_resolved:
            max_candidates = max(limit * 4, 100)
            transcript_files = transcript_files[:max_candidates]

        parsed_by_id: dict[str, ScannedSession] = {}
        child_to_parent: dict[str, str] = {}

        for tf in transcript_files:
            conv_id = tf.parents[2].name
            parsed, spawned_children = self._parse_transcript(
                conv_id, tf, known_roots, live_meta.get(conv_id)
            )
            if not parsed or not parsed.turns:
                continue
            for child_cid in spawned_children:
                child_to_parent[child_cid] = conv_id
            parsed_by_id[conv_id] = parsed

        # Attach discovered subagent parent links and inherit workspace cwd when missing
        for child_cid, parent_cid in child_to_parent.items():
            if child_cid in parsed_by_id:
                child_sess = parsed_by_id[child_cid]
                if parent_cid not in child_sess.parent_refs:
                    child_sess.parent_refs.append(parent_cid)
                if not child_sess.cwd and parent_cid in parsed_by_id and parsed_by_id[parent_cid].cwd:
                    child_sess.cwd = parsed_by_id[parent_cid].cwd

        sessions: list[ScannedSession] = []
        for tf in transcript_files:
            conv_id = tf.parents[2].name
            parsed = parsed_by_id.get(conv_id)
            if not parsed:
                continue
            # Skip pure internal subagent logs with zero user turns (parent already summarizes outcome)
            if not any(t.role == "user" for t in parsed.turns):
                continue
            if filter_resolved:
                if not parsed.cwd:
                    continue
                try:
                    cwd_res = Path(parsed.cwd).expanduser().resolve()
                except OSError:
                    continue
                if cwd_res != filter_resolved and filter_resolved not in cwd_res.parents:
                    continue
            sessions.append(parsed)
            if limit and len(sessions) >= limit:
                break

        return sessions

    def scan_single(
        self,
        conv_id: str,
        transcript_path: Path | str | None = None,
        cwd_hint: str | None = None,
    ) -> ScannedSession | None:
        """Fast single-session parser for hook-driven incremental push."""
        tf = Path(transcript_path).expanduser() if transcript_path else None
        if tf is None or not tf.exists():
            tf = self.brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        if not tf.exists():
            return None

        known_roots = _load_known_project_roots(self.projects_config_dir)
        live_meta = _fetch_live_conversation_meta() if self.use_live_service else {}
        parsed, _ = self._parse_transcript(conv_id, tf, known_roots, live_meta.get(conv_id))
        if not parsed or not parsed.turns:
            return None
        if not any(t.role == "user" for t in parsed.turns):
            return None
        if cwd_hint:
            hint_path = _decode_file_uri(cwd_hint) if cwd_hint.startswith("file://") else cwd_hint.strip()
            if hint_path:
                parsed.cwd = hint_path
        return parsed

    def _parse_transcript(
        self,
        conv_id: str,
        transcript_path: Path,
        known_roots: list[Path],
        live_info: dict[str, str | None] | None = None,
    ) -> tuple[ScannedSession | None, list[str]]:
        turns: list[TranscriptTurn] = []
        touched_paths: list[str] = []
        parent_refs: list[str] = []
        spawned_children: list[str] = []
        started_at: str | None = None
        ended_at: str | None = None

        try:
            raw_lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None, []

        pending_subagents = 0

        for line in raw_lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue

            ts = rec.get("created_at")
            if isinstance(ts, str) and ts:
                if started_at is None:
                    started_at = ts
                ended_at = ts

            rec_type = rec.get("type")
            source = rec.get("source")
            content = rec.get("content") or ""

            if rec_type == "USER_INPUT" and source == "USER_EXPLICIT" and isinstance(content, str):
                text = _unwrap_user_request(content)
                if text:
                    turns.append(TranscriptTurn(role="user", text=text, timestamp=ts))
                    touched_paths.extend(_ABS_PATH_RE.findall(text))
                pending_subagents = 0

            elif rec_type == "PLANNER_RESPONSE" and source == "MODEL":
                model = rec.get("model") if isinstance(rec.get("model"), str) else None
                if isinstance(content, str) and content.strip():
                    turns.append(
                        TranscriptTurn(role="agent", text=content.strip(), timestamp=ts, model=model)
                    )
                    for fu in _FILE_URL_RE.findall(content):
                        touched_paths.append(unquote(fu))

                tool_calls = rec.get("tool_calls")
                if isinstance(tool_calls, list):
                    for tc in tool_calls:
                        if not isinstance(tc, dict):
                            continue
                        if tc.get("name") == "invoke_subagent":
                            pending_subagents += 1
                        args = tc.get("args")
                        if isinstance(args, dict):
                            for key in ("Path", "TargetFile", "path", "Cwd", "ScriptPath"):
                                val = args.get(key)
                                if isinstance(val, str):
                                    clean_p = unquote(val.strip().strip('"'))
                                    if clean_p.startswith("/") or _WIN_DRIVE_RE.match(clean_p):
                                        touched_paths.append(clean_p)
                            cmd = args.get("CommandLine")
                            if isinstance(cmd, str):
                                touched_paths.extend(_ABS_PATH_RE.findall(cmd))

            elif rec_type == "GENERIC" and pending_subagents > 0 and isinstance(content, str):
                matched = _SUBAGENT_CID_RE.findall(content)
                if matched:
                    for m in matched:
                        if m != conv_id and m not in spawned_children:
                            spawned_children.append(m)
                    pending_subagents = max(0, pending_subagents - len(matched))

            parent_cid = rec.get("parentConversationId") or rec.get("parent_conversation_id")
            if isinstance(parent_cid, str) and parent_cid and parent_cid not in parent_refs:
                parent_refs.append(parent_cid)

        if not turns:
            return None, spawned_children

        live_cwd = live_info.get("cwd") if live_info else None
        live_title = live_info.get("title") if live_info else None
        live_parent = live_info.get("parent_id") if live_info else None
        if live_parent and live_parent not in parent_refs:
            parent_refs.append(live_parent)

        cwd = live_cwd or _infer_workspace_from_paths(touched_paths, known_roots)

        # Deduplicate touched files relative to workspace when possible
        files: list[str] = []
        seen_f: set[str] = set()
        cwd_norm = cwd.replace("\\", "/").rstrip("/") if cwd else ""
        cwd_cmp = cwd_norm.lower() if (cwd_norm and os.name == "nt") else cwd_norm
        for tp in touched_paths:
            decoded = unquote(tp)
            norm_dec = decoded.replace("\\", "/")
            if "/.gemini/antigravity/" in norm_dec or "/.gemini/config/" in norm_dec:
                continue
            rel = decoded
            if cwd_norm:
                dec_cmp = norm_dec.rstrip("/").lower() if os.name == "nt" else norm_dec.rstrip("/")
                if dec_cmp == cwd_cmp:
                    continue
                if dec_cmp.startswith(cwd_cmp + "/"):
                    rel = norm_dec[len(cwd_norm) + 1 :]
            if rel and rel not in seen_f and len(rel) < 200:
                seen_f.add(rel)
                files.append(rel)

        return (
            ScannedSession(
                agent="antigravity",
                source_session_id=conv_id,
                title=live_title or derive_title(turns, f"antigravity-{conv_id[:8]}"),
                turns=turns,
                cwd=cwd,
                files=files[:40],
                parent_refs=parent_refs,
                started_at=started_at,
                ended_at=ended_at,
                status="done",
            ),
            spawned_children,
        )
