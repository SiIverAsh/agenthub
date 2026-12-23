"""Scheduling helpers: systemd timer/service rendering, cron, and loop."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Final

from agenthub.backup.config import (
    DEFAULT_BACKUP_SCHEDULE,
    BackupConfig,
    parse_schedule_hhmm,
)
from agenthub.backup.runner import BACKUP_LOGGER_NAME, run_backup

DEFAULT_REMOTE_BASE: Final[str] = "/data/agenthub"
DEFAULT_BACKUP_MEMORY_MAX: Final[str] = "512M"
DEFAULT_RANDOMIZED_DELAY_SEC: Final[int] = 300


def render_systemd_service(
    *,
    remote_base: str = DEFAULT_REMOTE_BASE,
    service_user: str = "",
    data_dir: str | None = None,
    memory_max: str = DEFAULT_BACKUP_MEMORY_MAX,
) -> str:
    """Render a oneshot systemd service unit invoking ``aghub backup now``."""
    base = remote_base.rstrip("/")
    resolved_data = data_dir or f"{base}/data"
    user_lines = (
        f"User={service_user.strip()}\nGroup={service_user.strip()}\n"
        if service_user.strip()
        else (
            "# Uncomment to run under a dedicated non-root user:\n"
            "# User=agenthub\n"
            "# Group=agenthub\n"
        )
    )
    return (
        "[Unit]\n"
        "Description=AgentHub Nightly Google Drive Backup\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"{user_lines}"
        f"WorkingDirectory={base}/app\n"
        f"EnvironmentFile={base}/.env\n"
        f"ExecStart={base}/app/.venv/bin/aghub backup now "
        f"--data-dir {resolved_data} --if-enabled\n"
        f"MemoryMax={memory_max}\n"
        "Nice=10\n"
        "IOSchedulingClass=idle\n"
        "NoNewPrivileges=true\n"
        "PrivateTmp=true\n"
    )


def render_systemd_timer(
    *,
    schedule: str = DEFAULT_BACKUP_SCHEDULE,
    randomized_delay_sec: int = DEFAULT_RANDOMIZED_DELAY_SEC,
) -> str:
    """Render a systemd timer unit matching ``HH:MM`` local wall-clock time."""
    hour, minute = parse_schedule_hhmm(schedule)
    on_calendar = f"*-*-* {hour:02d}:{minute:02d}:00"
    delay_line = (
        f"RandomizedDelaySec={randomized_delay_sec}\n"
        if randomized_delay_sec > 0
        else ""
    )
    return (
        "[Unit]\n"
        "Description=Run AgentHub Google Drive Backup Daily\n"
        "\n"
        "[Timer]\n"
        f"OnCalendar={on_calendar}\n"
        f"{delay_line}"
        "Persistent=true\n"
        "Unit=agenthub-backup.service\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def render_cron_entry(
    *,
    schedule: str = DEFAULT_BACKUP_SCHEDULE,
    remote_base: str = DEFAULT_REMOTE_BASE,
    data_dir: str | None = None,
) -> str:
    """Render a crontab line for servers without systemd timers."""
    hour, minute = parse_schedule_hhmm(schedule)
    base = remote_base.rstrip("/")
    resolved_data = data_dir or f"{base}/data"
    return (
        f"{minute} {hour} * * * "
        f". {base}/.env && "
        f"{base}/app/.venv/bin/aghub backup now "
        f"--data-dir {resolved_data} --if-enabled"
    )


def seconds_until_next_run(
    schedule: str,
    *,
    now: datetime | None = None,
) -> float:
    """Compute positive seconds remaining until the next ``HH:MM`` local run."""
    hour, minute = parse_schedule_hhmm(schedule)
    current = now or datetime.now().astimezone()
    candidate = current.replace(
        hour=hour,
        minute=minute,
        second=0,
        microsecond=0,
    )
    if candidate <= current:
        candidate += timedelta(days=1)
    return max(0.0, (candidate - current).total_seconds())


def run_scheduler_loop(
    config: BackupConfig,
    *,
    stop_event: threading.Event | None = None,
    logger: logging.Logger | None = None,
) -> None:
    """Standalone scheduling loop for non-systemd deployments (e.g. Docker).

    Failures are logged and never crash the loop so the next scheduled run
    still executes cleanly.
    """
    log = logger or logging.getLogger(BACKUP_LOGGER_NAME)
    stop = stop_event or threading.Event()
    if not config.enabled:
        log.info(
            '{"event":"backup_scheduler_disabled",'
            '"reason":"AGENTHUB_BACKUP_ENABLED is false"}'
        )
        return

    config.validate_for_backup(dry_run=False)
    while not stop.is_set():
        wait_seconds = seconds_until_next_run(config.schedule)
        if stop.wait(timeout=wait_seconds):
            break
        try:
            run_backup(config, logger=log)
        except Exception:
            # run_backup already emitted structured ERROR JSON and saved state.
            continue
