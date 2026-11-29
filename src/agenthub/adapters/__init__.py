"""Session adapters for scanning heterogeneous local AI coding agents."""

from .antigravity import AntigravityAdapter
from .base import BaseAdapter, ScannedSession
from .claude_code import ClaudeCodeAdapter
from .codex import CodexAdapter
from .copilot import CopilotAdapter
from .dsh import DshAdapter
from .generic import load_generic_file

ADAPTER_REGISTRY: dict[str, type[BaseAdapter]] = {
    "antigravity": AntigravityAdapter,
    "codex": CodexAdapter,
    "claude-code": ClaudeCodeAdapter,
    "copilot": CopilotAdapter,
    "github-copilot": CopilotAdapter,
    "dsh": DshAdapter,
    "deepseek": DshAdapter,
}

__all__ = [
    "ADAPTER_REGISTRY",
    "AntigravityAdapter",
    "BaseAdapter",
    "ClaudeCodeAdapter",
    "CodexAdapter",
    "CopilotAdapter",
    "DshAdapter",
    "ScannedSession",
    "load_generic_file",
]
