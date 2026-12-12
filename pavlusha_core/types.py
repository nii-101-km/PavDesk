"""Shared model response and error types."""
from dataclasses import dataclass
from typing import Any


class AgentError(RuntimeError):
    """The runtime could not complete an operation."""


@dataclass
class ProviderTurn:
    content: str
    reasoning_content: str
    finish_reason: str | None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    tool_calls: list[dict[str, Any]] | None = None
    cache_slot: int | None = None
    cache_digest: str | None = None
