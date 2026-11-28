"""Client- and server-side secret redaction (strictly idempotent)."""

from __future__ import annotations

import re
from collections import Counter

from agenthub.models import SessionPushItem, TranscriptTurn

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "PRIVATE_KEY",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            re.MULTILINE,
        ),
    ),
    (
        "ANTHROPIC_KEY",
        re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}\b"),
    ),
    (
        "OPENAI_KEY",
        re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{20,}\b"),
    ),
    (
        "GITHUB_TOKEN",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{22,}\b"),
    ),
    (
        "GITLAB_TOKEN",
        re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}\b"),
    ),
    (
        "STRIPE_KEY",
        re.compile(r"\b(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{20,}\b"),
    ),
    (
        "NPM_TOKEN",
        re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b"),
    ),
    (
        "PYPI_TOKEN",
        re.compile(r"\bpypi-[A-Za-z0-9_\-]{20,}\b"),
    ),
    (
        "GOOGLE_API_KEY",
        re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}\b"),
    ),
    (
        "AWS_ACCESS_KEY",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ),
    (
        "SLACK_TOKEN",
        re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b"),
    ),
    (
        "HF_TOKEN",
        re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
    ),
    (
        "AGENTHUB_TOKEN",
        re.compile(r"\baghub_[A-Za-z0-9_\-]{20,}\b"),
    ),
    (
        "URL_CREDENTIALS",
        re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)([^:\s/@\[\]]+):([^@\s/]{4,})@"),
    ),
    (
        "URL_TOKEN",
        re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)([A-Za-z0-9_\-.]{20,})@"),
    ),
    (
        "BEARER_TOKEN",
        re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9\-._~+/]{16,}=*)"),
    ),
    (
        "BASIC_AUTH",
        re.compile(r"(?i)\b(Basic\s+)([A-Za-z0-9+/]{12,}={0,2})"),
    ),
    (
        "JWT",
        re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
    ),
    (
        "ENV_SECRET",
        re.compile(
            r"(?i)\b((?:[A-Z0-9_]*?(?:API_KEY|SECRET_ACCESS_KEY|SECRET_KEY|ACCESS_KEY|ACCESS_TOKEN|AUTH_TOKEN|PRIVATE_TOKEN|REFRESH_TOKEN|CLIENT_SECRET|SESSION_SECRET|SIGNING_KEY|JWT_SECRET|PRIVATE_KEY|PASSWORD|PASSWD|DB_PASS|WANDB_API_KEY|OPENAI_API_KEY|ANTHROPIC_API_KEY|GEMINI_API_KEY|DEEPSEEK_API_KEY)|[A-Z0-9_]+_TOKEN))\s*([:=]\s*['\"]?)([^\s'\",;)}\]>]{8,})(['\"]?)"
        ),
    ),
]


def redact_text(text: str) -> tuple[str, dict[str, int]]:
    """Scrub secrets from text and return (redacted_text, counts_by_category).

    Strictly idempotent: running redact_text on already-redacted output yields zero new hits.
    """
    if not text:
        return text, {}

    counts: Counter[str] = Counter()
    result = text

    for category, pattern in _PATTERNS:
        if category == "URL_CREDENTIALS":

            def _repl_url(m: re.Match[str]) -> str:
                if m.group(3).startswith("[REDACTED:"):
                    return m.group(0)
                counts["URL_CREDENTIALS"] += 1
                return f"{m.group(1)}{m.group(2)}:[REDACTED:URL_CREDENTIALS]@"

            result = pattern.sub(_repl_url, result)
        elif category == "URL_TOKEN":

            def _repl_url_token(m: re.Match[str]) -> str:
                val = m.group(2)
                if val.startswith("[REDACTED:"):
                    return m.group(0)
                # Avoid redacting plain SSH-style usernames lacking digits/underscores
                if not any(ch.isdigit() or ch in ("_", "-") for ch in val):
                    return m.group(0)
                counts["URL_CREDENTIALS"] += 1
                return f"{m.group(1)}[REDACTED:URL_CREDENTIALS]@"

            result = pattern.sub(_repl_url_token, result)
        elif category in ("BEARER_TOKEN", "BASIC_AUTH"):

            def _repl_auth(m: re.Match[str], cat: str = category) -> str:
                if m.group(2).startswith("[REDACTED:"):
                    return m.group(0)
                counts[cat] += 1
                return f"{m.group(1)}[REDACTED:{cat}]"

            result = pattern.sub(_repl_auth, result)
        elif category == "ENV_SECRET":

            def _repl_env(m: re.Match[str]) -> str:
                val = m.group(3)
                if val.startswith("[REDACTED:"):
                    return m.group(0)
                counts["ENV_SECRET"] += 1
                return f"{m.group(1)}{m.group(2)}[REDACTED:ENV_SECRET]{m.group(4)}"

            result = pattern.sub(_repl_env, result)
        else:

            def _repl_simple(_m: re.Match[str], cat: str = category) -> str:
                counts[cat] += 1
                return f"[REDACTED:{cat}]"

            result = pattern.sub(_repl_simple, result)

    return result, dict(counts)


def redact_session_item(item: SessionPushItem) -> tuple[SessionPushItem, dict[str, int]]:
    """Return a copy of SessionPushItem with all text-bearing fields scrubbed."""
    total: Counter[str] = Counter()

    def _scrub(s: str | None) -> str | None:
        if s is None:
            return None
        cleaned, c = redact_text(s)
        total.update(c)
        return cleaned

    new_turns: list[TranscriptTurn] = []
    for turn in item.transcript:
        cleaned_text = _scrub(turn.text) or ""
        new_turns.append(turn.model_copy(update={"text": cleaned_text}))

    new_todos = [_scrub(t) or "" for t in item.todos]
    new_files = [_scrub(f) or "" for f in item.files]
    updated = item.model_copy(
        update={
            "title": _scrub(item.title) or item.title,
            "handoff_summary": _scrub(item.handoff_summary) or "",
            "remote_url": _scrub(item.remote_url),
            "todos": new_todos,
            "files": new_files,
            "dirty_patch": _scrub(item.dirty_patch),
            "transcript": new_turns,
            "redaction_count": item.redaction_count + sum(total.values()),
        }
    )
    return updated, dict(total)
