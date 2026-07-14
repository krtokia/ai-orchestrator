from .antigravity import AntigravityAdapter
from .base import AgentAdapter, TaskContext
from .claude_code import ClaudeCodeAdapter
from .codex_cli import CodexCliAdapter

ADAPTERS: dict[str, type[AgentAdapter]] = {
    "claude": ClaudeCodeAdapter,
    "codex": CodexCliAdapter,
    "gemini": AntigravityAdapter,
}


def make_adapter(provider: str, provider_cfg: dict) -> AgentAdapter:
    if provider not in ADAPTERS:
        raise ValueError(f"unknown provider: {provider} (available: {list(ADAPTERS)})")
    return ADAPTERS[provider](provider_cfg)
