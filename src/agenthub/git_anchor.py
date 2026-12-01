"""Cross-host project identity resolution and Git metadata/patch capture."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

ANCHOR_FILENAME = ".agenthub-project"
MAX_PATCH_BYTES = 200_000
MAX_UNTRACKED_FILE_BYTES = 100_000


@dataclass
class ProjectAnchor:
    project_id: str
    name: str
    local_path: str | None = None
    remote_url: str | None = None
    root_commit: str | None = None
    branch: str = "main"
    head_commit: str | None = None


def _canonicalize_git_host(host: str) -> str:
    h = host.strip().lower()
    if h in ("github.com", "www.github.com", "ssh.github.com"):
        return "github.com"
    if h.startswith(("github.com-", "github.com_")):
        return "github.com"
    return h


def _is_local_remote_url(raw: str) -> bool:
    u = raw.strip()
    if not u:
        return True
    if u.startswith(("file://", "/", "./", "../", "~")):
        return True
    if re.match(r"^[A-Za-z]:[\\/]", u):
        return True
    return False


def normalize_remote_url(raw: str | None) -> str | None:
    if not raw:
        return None
    url = raw.strip()
    if not url or _is_local_remote_url(url):
        return None

    # Standard scheme URLs: https://user:pass@github.com:443/org/repo.git/
    #                       ssh://git@ssh.github.com:443/org/repo.git
    if "://" in url:
        parsed = urlsplit(url)
        host = _canonicalize_git_host(parsed.hostname or "")
        path = parsed.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4].rstrip("/")
        if host and path:
            return f"{host}/{path}".lower()
        if host:
            return host
        if path:
            return path.lower()
        return None

    # SCP-style SSH URL: git@github.com:org/repo.git -> github.com/org/repo
    #                    git@github.com-work:org/repo.git -> github.com/org/repo
    ssh_match = re.match(r"^(?:[^@]+@)?([^:/]+):(.+)$", url)
    if ssh_match:
        host = _canonicalize_git_host(ssh_match.group(1))
        path = ssh_match.group(2).strip("/")
        if path.endswith(".git"):
            path = path[:-4].rstrip("/")
        return f"{host}/{path}".lower() if path else host

    cleaned = url.strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4].rstrip("/")
    return cleaned.lower() or None


def _run_git(cwd: Path, *args: str, timeout: float = 3.0) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def project_id_from_remote(norm_remote: str) -> tuple[str, str]:
    """Derive canonical (project_id, display_name) from a normalized Git remote URL.

    Examples:
        github.com/owner/paper_draft -> ("github:owner/paper_draft", "owner/paper_draft")
        gitlab.com/team/repo         -> ("git:gitlab.com/team/repo", "team/repo")
    """
    parts = [p for p in norm_remote.split("/") if p]
    if len(parts) >= 3 and parts[0] == "github.com":
        slug = "/".join(parts[1:])
        return f"github:{slug}", slug
    if len(parts) >= 3:
        slug = "/".join(parts[1:])
        return f"git:{norm_remote}", slug
    name = parts[-1] if parts else norm_remote
    return f"git:{norm_remote}", name


def _detect_git_remote(repo_root: Path) -> str | None:
    """Detect primary Git remote URL (prefer non-local origin, then any github.com remote, then first remote)."""
    origin = _run_git(repo_root, "config", "--get", "remote.origin.url")
    if origin and not _is_local_remote_url(origin):
        return origin
    remotes_raw = _run_git(repo_root, "remote")
    if not remotes_raw:
        return None
    first_url: str | None = None
    for remote_name in remotes_raw.splitlines():
        rname = remote_name.strip()
        if not rname:
            continue
        url = _run_git(repo_root, "config", "--get", f"remote.{rname}.url")
        if not url or _is_local_remote_url(url):
            continue
        if first_url is None:
            first_url = url
        norm = normalize_remote_url(url)
        if norm and norm.startswith("github.com/"):
            return url
    return first_url


def _dir_project_id(key: str) -> str:
    digest = hashlib.sha256(key.strip().lower().encode("utf-8")).hexdigest()[:12]
    return f"dir:{digest}"


def _find_git_marker_dir(start: Path) -> Path | None:
    cur = start if start.is_dir() else start.parent
    for cand in (cur, *cur.parents):
        try:
            if (cand / ".git").exists():
                return cand
        except OSError:
            break
    return None


def _git_state_fingerprint(marker_dir: Path) -> tuple[int, int, int]:
    dot_git = marker_dir / ".git"
    m_head = m_cfg = m_packed = 0
    try:
        if dot_git.is_file():
            raw = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if raw.lower().startswith("gitdir:"):
                gdir = (marker_dir / raw.split(":", 1)[1].strip()).resolve()
            else:
                gdir = dot_git
        else:
            gdir = dot_git
        head_f = gdir / "HEAD"
        if head_f.exists():
            m_head = head_f.stat().st_mtime_ns
            ref_txt = head_f.read_text(encoding="utf-8", errors="replace").strip()
            if ref_txt.startswith("ref:"):
                ref_rel = ref_txt.split(":", 1)[1].strip()
                for base in (gdir, gdir.parent.parent):
                    rf = base / ref_rel
                    if rf.exists():
                        m_head ^= rf.stat().st_mtime_ns
                        break
        for cfg_cand in (gdir / "config", gdir.parent.parent / "config"):
            if cfg_cand.exists():
                m_cfg = cfg_cand.stat().st_mtime_ns
                break
        for pk_cand in (gdir / "packed-refs", gdir.parent.parent / "packed-refs"):
            if pk_cand.exists():
                m_packed = pk_cand.stat().st_mtime_ns
                break
    except OSError:
        pass
    return (m_head, m_cfg, m_packed)


@lru_cache(maxsize=256)
def _cached_git_repo_meta(
    marker_dir_str: str,
    _fingerprint: tuple[int, int, int],
) -> tuple[str, str | None, str, str | None, str | None] | None:
    marker = Path(marker_dir_str)
    toplevel_str = _run_git(marker, "rev-parse", "--show-toplevel")
    if not toplevel_str:
        return None
    repo_root = Path(toplevel_str).resolve()
    remote_raw = _detect_git_remote(repo_root)
    branch = _run_git(repo_root, "rev-parse", "--abbrev-ref", "HEAD") or "main"
    if branch == "HEAD":
        branch = "detached"
    head_commit = _run_git(repo_root, "rev-parse", "--short=10", "HEAD")
    root_commits_raw = _run_git(repo_root, "rev-list", "--max-parents=0", "HEAD")
    root_commit = root_commits_raw.splitlines()[0].strip() if root_commits_raw else None
    return (str(repo_root), remote_raw, branch, head_commit, root_commit)


def resolve_project_anchor(
    path: Path | str | None,
    fallback_name: str = "unassigned",
    remote_hint: str | None = None,
) -> ProjectAnchor:
    """Resolve a canonical cross-host project_id for a local directory.

    Priority:
      1. Explicit `.agenthub-project` anchor file in the target folder itself (supports monorepo subdirs or disambiguating same-name folders).
      2. Normalized GitHub / Git remote URL (identical across hosts even with different
         local folder names or shallow clones).
      3. `.agenthub-project` anchor file in Git repo root, or Git root commit hash (for local-only Git repos).
      4. Case-insensitive folder basename hash fallback (automatically merges same-name non-Git folders across hosts/paths).
    """
    if path is None:
        norm_remote = normalize_remote_url(remote_hint)
        if norm_remote:
            pid, name = project_id_from_remote(norm_remote)
            return ProjectAnchor(
                project_id=pid,
                name=name,
                remote_url=norm_remote,
            )
        return ProjectAnchor(project_id=_dir_project_id(fallback_name), name=fallback_name)

    target = Path(path).expanduser()
    if target.is_file():
        target = target.parent
    resolved = target.resolve() if target.exists() else target

    # If target subdir was deleted/moved, walk up to 4 existing parent levels (without crossing $HOME or /)
    # so a deleted subfolder inside an active Git repo still resolves to the repo's GitHub identity.
    probe_dir = resolved if resolved.exists() else None
    if probe_dir is None:
        home_dir = Path.home().resolve()
        cur = resolved.parent
        for _ in range(4):
            if cur == cur.parent or cur == home_dir:
                break
            if cur.exists() and cur.is_dir():
                probe_dir = cur.resolve()
                break
            cur = cur.parent

    if probe_dir is not None:
        # Check explicit anchor in the target directory itself first
        local_explicit = _read_anchor_file(probe_dir)
        marker_dir = _find_git_marker_dir(probe_dir)
        git_meta = (
            _cached_git_repo_meta(str(marker_dir), _git_state_fingerprint(marker_dir))
            if marker_dir
            else None
        )
        if git_meta:
            repo_root_str, detected_remote, branch, head_commit, root_commit = git_meta
            repo_root = Path(repo_root_str)
            remote_raw = detected_remote or remote_hint
            norm_remote = normalize_remote_url(remote_raw)

            # Allow explicit subdir .agenthub-project inside a monorepo to override repo root identity
            if local_explicit and probe_dir != repo_root:
                pid, name = local_explicit
                return ProjectAnchor(
                    project_id=pid,
                    name=name,
                    local_path=str(probe_dir),
                    remote_url=norm_remote,
                    root_commit=root_commit,
                    branch=branch,
                    head_commit=head_commit,
                )

            if norm_remote:
                pid, name = project_id_from_remote(norm_remote)
            else:
                explicit = local_explicit or _read_anchor_file(repo_root)
                if explicit:
                    pid, name = explicit
                elif root_commit:
                    pid = f"git:root_{root_commit[:12]}"
                    name = repo_root.name or fallback_name
                else:
                    name = repo_root.name or fallback_name
                    pid = _dir_project_id(name)

            return ProjectAnchor(
                project_id=pid,
                name=name,
                local_path=str(repo_root),
                remote_url=norm_remote,
                root_commit=root_commit,
                branch=branch,
                head_commit=head_commit,
            )

        # 2. Check .agenthub-project anchor file for non-Git folders
        if local_explicit and resolved.exists():
            pid, name = local_explicit
            return ProjectAnchor(
                project_id=pid,
                name=name,
                local_path=str(resolved),
            )

    # 3. Fallback: normalized remote_hint or folder basename hash (merges same-name folders across hosts)
    norm_remote = normalize_remote_url(remote_hint)
    if norm_remote:
        pid, name = project_id_from_remote(norm_remote)
    else:
        name = resolved.name or fallback_name
        pid = _dir_project_id(name)
    return ProjectAnchor(
        project_id=pid,
        name=name,
        local_path=str(resolved),
        remote_url=norm_remote,
    )


def _read_anchor_file(directory: Path) -> tuple[str, str] | None:
    anchor_file = directory / ANCHOR_FILENAME
    if not anchor_file.exists():
        return None
    try:
        data = json.loads(anchor_file.read_text(encoding="utf-8"))
        pid = str(data.get("project_id", "")).strip()
        name = str(data.get("name", directory.name or "project")).strip()
        if pid:
            return pid, name
    except Exception:
        return None
    return None


def write_project_anchor(
    path: Path | str,
    project_id: str | None = None,
    name: str | None = None,
) -> ProjectAnchor:
    """Create or update `.agenthub-project` in a local folder for cross-host alignment."""
    target = Path(path).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    resolved_name = (name or target.name or "project").strip()
    if project_id:
        resolved_pid = project_id.strip()
    else:
        slug = re.sub(r"[^a-z0-9_-]+", "-", resolved_name.lower()).strip("-") or "proj"
        suffix = hashlib.sha256(f"{target}:{resolved_name}".encode("utf-8")).hexdigest()[:6]
        resolved_pid = f"anchor:{slug}-{suffix}"

    anchor_file = target / ANCHOR_FILENAME
    payload = {"project_id": resolved_pid, "name": resolved_name}
    anchor_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return ProjectAnchor(
        project_id=resolved_pid,
        name=resolved_name,
        local_path=str(target),
    )


def _format_untracked_file_diff(repo_root: Path, rel_path: str) -> str | None:
    """Generate a git-apply-compatible unified diff for an untracked text file."""
    full_path = repo_root / rel_path
    try:
        if not full_path.is_file() or full_path.is_symlink():
            return None
        if full_path.stat().st_size > MAX_UNTRACKED_FILE_BYTES:
            return None
        raw = full_path.read_bytes()
        # Skip binary files (NUL byte heuristic, same as git)
        if b"\x00" in raw[:8192]:
            return None
        proc = subprocess.run(
            ["git", "diff", "--no-index", "--no-color", "--", "/dev/null", rel_path],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3.0,
            check=False,
        )
        # git diff --no-index exits 1 when differences are found
        if proc.returncode not in (0, 1) or not proc.stdout.strip():
            return None
        return proc.stdout
    except (OSError, subprocess.SubprocessError):
        return None


def capture_dirty_patch(path: Path | str, max_bytes: int = MAX_PATCH_BYTES) -> str | None:
    """Capture uncommitted git diff (tracked + untracked text files), safely bounded in size."""
    target = Path(path).expanduser()
    if not target.exists():
        return None
    toplevel_str = _run_git(target, "rev-parse", "--show-toplevel")
    if not toplevel_str:
        return None
    repo_root = Path(toplevel_str).resolve()

    parts: list[str] = []
    tracked = _run_git(repo_root, "diff", "HEAD", "--no-color", timeout=5.0)
    if tracked is None:
        tracked = _run_git(repo_root, "diff", "--no-color", timeout=5.0)
    if tracked:
        parts.append(tracked.rstrip("\n") + "\n")

    # Include non-ignored untracked text files so newly created files are preserved in handoffs
    try:
        ls_proc = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard", "-z"],
            cwd=str(repo_root),
            capture_output=True,
            timeout=3.0,
            check=False,
        )
        if ls_proc.returncode == 0 and ls_proc.stdout:
            current_bytes = sum(len(p.encode("utf-8", errors="replace")) for p in parts)
            for raw_rel in ls_proc.stdout.split(b"\x00"):
                if not raw_rel:
                    continue
                if current_bytes >= max_bytes:
                    break
                rel = raw_rel.decode("utf-8", errors="replace")
                udiff = _format_untracked_file_diff(repo_root, rel)
                if udiff:
                    parts.append(udiff.rstrip("\n") + "\n")
                    current_bytes += len(udiff.encode("utf-8", errors="replace"))
    except (OSError, subprocess.SubprocessError):
        pass

    if not parts:
        return None
    diff = "".join(parts)
    encoded = diff.encode("utf-8", errors="replace")
    if len(encoded) > max_bytes:
        truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
        return f"{truncated}\n\n... [AgentHub truncated dirty patch at {max_bytes} bytes] ...\n"
    return diff


@lru_cache(maxsize=256)
def _cached_verified_ref(
    repo_dir_str: str,
    branch: str,
    _fingerprint: tuple[int, int, int],
) -> bool:
    return bool(_run_git(Path(repo_dir_str), "rev-parse", "--verify", "--quiet", branch))


@lru_cache(maxsize=256)
def _cached_recent_commits(
    repo_dir_str: str,
    ref: str,
    _fingerprint: tuple[int, int, int],
) -> tuple[tuple[int, str], ...]:
    raw = _run_git(Path(repo_dir_str), "log", "-n", "1000", "--format=%ct:%H", ref)
    if not raw:
        return ()
    entries: list[tuple[int, str]] = []
    for ln in raw.splitlines():
        if ":" not in ln:
            continue
        ts_str, sha = ln.split(":", 1)
        try:
            entries.append((int(ts_str.strip()), sha.strip()[:10]))
        except ValueError:
            continue
    return tuple(entries)


def _parse_iso_epoch(iso_timestamp: str) -> float | None:
    s = iso_timestamp.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def infer_commit_at_time(
    path: Path | str | None,
    iso_timestamp: str | None,
    branch: str | None = None,
) -> str | None:
    """Find the Git commit short SHA active at or before iso_timestamp (preferring the session's branch)."""
    if not path or not iso_timestamp:
        return None
    target = Path(path).expanduser()
    if not target.exists():
        return None
    marker_dir = _find_git_marker_dir(target)
    if marker_dir is None:
        return None
    fp = _git_state_fingerprint(marker_dir)

    ref = "HEAD"
    if branch and branch not in ("detached", "HEAD"):
        if _cached_verified_ref(str(marker_dir), branch, fp):
            ref = branch

    epoch = _parse_iso_epoch(iso_timestamp)
    if epoch is not None:
        for cand_ref in ((ref, "HEAD") if ref != "HEAD" else ("HEAD",)):
            commits = _cached_recent_commits(str(marker_dir), cand_ref, fp)
            if commits and (len(commits) < 1000 or epoch >= commits[-1][0]):
                for cts, short_sha in commits:
                    if cts <= epoch:
                        return short_sha
                if len(commits) < 1000:
                    continue

    sha = _run_git(target, "rev-list", "-n", "1", f"--before={iso_timestamp}", ref)
    if not sha and ref != "HEAD":
        sha = _run_git(target, "rev-list", "-n", "1", f"--before={iso_timestamp}", "HEAD")
    return sha[:10] if sha else None
