#!/usr/bin/env bash
set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:${HOME}/.local/bin:${PATH:-/usr/bin:/bin}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PLUGIN_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [ -f "${PLUGIN_DIR}/.agenthub-runtime" ]; then
  # shellcheck disable=SC1091
  source "${PLUGIN_DIR}/.agenthub-runtime"
fi

if [ -n "${AGENTHUB_BIN:-}" ] && [ -x "${AGENTHUB_BIN}" ]; then
  exec "${AGENTHUB_BIN}" mcp "$@"
fi

if [ -n "${AGENTHUB_PYTHON:-}" ] && [ -x "${AGENTHUB_PYTHON}" ]; then
  exec "${AGENTHUB_PYTHON}" -m agenthub.cli.main mcp "$@"
fi

if command -v aghub >/dev/null 2>&1; then
  exec aghub mcp "$@"
fi

if [ -n "${AGENTHUB_REPO:-}" ] && command -v uv >/dev/null 2>&1; then
  exec uv --directory "${AGENTHUB_REPO}" run aghub mcp "$@"
fi

echo "AgentHub runtime not found. Re-run 'aghub plugin install antigravity'." >&2
exit 1
