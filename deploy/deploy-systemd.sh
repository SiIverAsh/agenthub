#!/usr/bin/env bash
set -euo pipefail

# Deploy AgentHub to a Linux server with systemd via SSH.
#
# Required environment variable:
#   SSH_TARGET="user@your-server.example.com"
#
# Optional environment variables:
#   SSH_PORT="22"
#   REMOTE_BASE="/data/agenthub"
#   AGENTHUB_PORT="8765"
#   AGENTHUB_BACKUP_SCHEDULE="03:00"  # daily timer HH:MM (runs only if AGENTHUB_BACKUP_ENABLED=true in .env)
#   SERVICE_USER=""            # e.g. "agenthub" to run systemd unit as a dedicated non-root user
#   UV_DEFAULT_INDEX=""        # optional custom PyPI mirror
#
# Example:
#   SSH_TARGET="user@your-server.example.com" SSH_PORT="22" ./deploy/deploy-systemd.sh

SSH_TARGET="${SSH_TARGET:-${1:-}}"
SSH_PORT="${SSH_PORT:-22}"
REMOTE_BASE="${REMOTE_BASE:-/data/agenthub}"
AGENTHUB_PORT="${AGENTHUB_PORT:-8765}"
AGENTHUB_BACKUP_SCHEDULE="${AGENTHUB_BACKUP_SCHEDULE:-03:00}"
SERVICE_USER="${SERVICE_USER:-}"
UV_DEFAULT_INDEX="${UV_DEFAULT_INDEX:-}"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

if [ -z "${SSH_TARGET}" ]; then
  echo "Error: SSH_TARGET is required." >&2
  echo "Usage: SSH_TARGET=\"user@your-server.example.com\" SSH_PORT=\"22\" $0" >&2
  exit 2
fi

ARCHIVE_PATH="$(mktemp /tmp/agenthub-src.XXXXXX.tar.gz)"
trap 'rm -f "${ARCHIVE_PATH}"' EXIT

echo "==> Packaging local agenthub source from ${REPO_ROOT}"
COPYFILE_DISABLE=1 tar \
    --exclude='.venv' \
    --exclude='node_modules' \
    --exclude='__pycache__' \
    --exclude='.pytest_cache' \
    --exclude='.ruff_cache' \
    --exclude='.git' \
    --exclude='.agenthub-data' \
    --exclude='*.db' \
    --exclude='*.db-shm' \
    --exclude='*.db-wal' \
    --exclude='.env' \
    --exclude='.DS_Store' \
    -czf "${ARCHIVE_PATH}" -C "${REPO_ROOT}" .

echo "==> Preparing ${REMOTE_BASE} on ${SSH_TARGET}:${SSH_PORT}"
ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -p "${SSH_PORT}" "${SSH_TARGET}" \
    "mkdir -p '${REMOTE_BASE}/app' '${REMOTE_BASE}/data' && chmod 700 '${REMOTE_BASE}/data'"

echo "==> Uploading source archive"
scp -o BatchMode=yes -o StrictHostKeyChecking=accept-new -P "${SSH_PORT}" \
    "${ARCHIVE_PATH}" "${SSH_TARGET}:${REMOTE_BASE}/agenthub-src.tar.gz"

echo "==> Installing dependencies with uv and enabling systemd unit"
# shellcheck disable=SC2087
ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -p "${SSH_PORT}" "${SSH_TARGET}" bash -s <<EOF
set -euo pipefail
mkdir -p "${REMOTE_BASE}/app" "${REMOTE_BASE}/data"
# Clean stale source files while keeping .venv intact
rm -rf "${REMOTE_BASE}/app/src" "${REMOTE_BASE}/app/deploy" "${REMOTE_BASE}/app/tests"
tar -xzf "${REMOTE_BASE}/agenthub-src.tar.gz" -C "${REMOTE_BASE}/app"
rm -f "${REMOTE_BASE}/agenthub-src.tar.gz"

cd "${REMOTE_BASE}/app"
UV_BIN="\$(command -v uv || true)"
if [ -z "\${UV_BIN}" ] && [ -x /usr/local/bin/uv ]; then
  UV_BIN="/usr/local/bin/uv"
fi
if [ -z "\${UV_BIN}" ]; then
  echo "Error: uv not found on remote host. Install uv first: https://docs.astral.sh/uv/" >&2
  exit 1
fi

if [ -n "${UV_DEFAULT_INDEX}" ]; then
  UV_DEFAULT_INDEX="${UV_DEFAULT_INDEX}" "\${UV_BIN}" sync --no-dev
else
  "\${UV_BIN}" sync --no-dev
fi

if [ ! -f "${REMOTE_BASE}/.env" ]; then
  TOKEN="aghub_\$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  printf "AGENTHUB_TOKEN=%s\nAGENTHUB_DATA_DIR=%s/data\n" "\${TOKEN}" "${REMOTE_BASE}" > "${REMOTE_BASE}/.env"
  chmod 600 "${REMOTE_BASE}/.env"
  echo "Generated new AGENTHUB_TOKEN in ${REMOTE_BASE}/.env (chmod 600)"
fi

USER_LINE=""
if [ -n "${SERVICE_USER}" ]; then
  chown -R "${SERVICE_USER}:${SERVICE_USER}" "${REMOTE_BASE}"
  USER_LINE="User=${SERVICE_USER}"
fi

cat > /etc/systemd/system/agenthub.service <<UNIT
[Unit]
Description=AgentHub Cross-Host Multi-Agent Session Tree Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
\${USER_LINE}
WorkingDirectory=${REMOTE_BASE}/app
EnvironmentFile=${REMOTE_BASE}/.env
ExecStart=${REMOTE_BASE}/app/.venv/bin/aghub serve --host 127.0.0.1 --port ${AGENTHUB_PORT} --data-dir ${REMOTE_BASE}/data
Restart=on-failure
RestartSec=3
MemoryMax=512M
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
UNIT

cat > /etc/systemd/system/agenthub-backup.service <<UNIT
[Unit]
Description=AgentHub Nightly Google Drive Backup
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
\${USER_LINE}
WorkingDirectory=${REMOTE_BASE}/app
EnvironmentFile=${REMOTE_BASE}/.env
ExecStart=${REMOTE_BASE}/app/.venv/bin/aghub backup now --data-dir ${REMOTE_BASE}/data --if-enabled
MemoryMax=512M
Nice=10
IOSchedulingClass=idle
NoNewPrivileges=true
PrivateTmp=true
UNIT

cat > /etc/systemd/system/agenthub-backup.timer <<UNIT
[Unit]
Description=Run AgentHub Google Drive Backup Daily

[Timer]
OnCalendar=*-*-* ${AGENTHUB_BACKUP_SCHEDULE}:00
RandomizedDelaySec=300
Persistent=true
Unit=agenthub-backup.service

[Install]
WantedBy=timers.target
UNIT

systemctl daemon-reload
systemctl enable agenthub.service
systemctl restart agenthub.service
systemctl enable --now agenthub-backup.timer

HEALTH_OK=0
for i in 1 2 3 4 5 6 7 8 9 10; do
  if curl -fsS "http://127.0.0.1:${AGENTHUB_PORT}/api/health"; then
    echo ""
    HEALTH_OK=1
    break
  fi
  sleep 1
done

if [ "\${HEALTH_OK}" -ne 1 ]; then
  echo "Error: AgentHub health check failed on 127.0.0.1:${AGENTHUB_PORT}" >&2
  journalctl -u agenthub.service -n 30 --no-pager >&2 || true
  exit 1
fi

systemctl --no-pager --lines=8 status agenthub.service || true
EOF

echo ""
echo "==> Done! Open SSH tunnel from your laptop to access Web UI & API:"
echo "    ssh -N -L ${AGENTHUB_PORT}:127.0.0.1:${AGENTHUB_PORT} -p ${SSH_PORT} ${SSH_TARGET}"
echo "    Then visit: http://127.0.0.1:${AGENTHUB_PORT}"
