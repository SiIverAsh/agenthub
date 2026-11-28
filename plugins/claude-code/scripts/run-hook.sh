#!/usr/bin/env bash
set -u

export PATH="/opt/homebrew/bin:/usr/local/bin:${HOME}/.local/bin:${PATH:-/usr/bin:/bin}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PLUGIN_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [ -f "${PLUGIN_DIR}/.agenthub-runtime" ]; then
  # shellcheck disable=SC1091
  source "${PLUGIN_DIR}/.agenthub-runtime"
fi

if [ -n "${AGENTHUB_BIN:-}" ] && [ -x "${AGENTHUB_BIN}" ]; then
  exec "${AGENTHUB_BIN}" hook --agent claude-code "$@"
fi

if [ -n "${AGENTHUB_PYTHON:-}" ] && [ -x "${AGENTHUB_PYTHON}" ]; then
  exec "${AGENTHUB_PYTHON}" -m agenthub.cli.main hook --agent claude-code "$@"
fi

if command -v aghub >/dev/null 2>&1; then
  exec aghub hook --agent claude-code "$@"
fi

echo '{}'
exit 0
