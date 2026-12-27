"""Unified provider protocol and message types for multi-model orchestration."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from verifiable_order_agent.ingestion.document_gather import ImagePayload

Role = Literal["user", "assistant", "tool"]


class ProviderConfigError(ValueError):
    """Raised when a requested provider or model is misconfigured or missing a key."""


class ProviderRequestError(RuntimeError):
    """Raised when an upstream LLM API call fails or returns a malformed payload."""


@dataclass(frozen=True)
class ToolDefinition:
    """Provider-neutral read-only tool schema."""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ToolCall:
    """Normalized model-requested tool invocation."""

    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class Message:
    """Normalized conversation turn supporting text, tool calls, tool results, and images."""

    role: Role
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str = ""
    tool_name: str = ""
    images: tuple[ImagePayload, ...] = ()


@dataclass(frozen=True)
class UsageStats:
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "latency_ms": round(self.latency_ms, 2),
        }


@dataclass(frozen=True)
class ProviderResponse:
    """Normalized response from any model provider."""

    provider_id: str
    model: str
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    usage: UsageStats = field(default_factory=UsageStats)
    raw_finish_reason: str = ""


class ModelProvider(Protocol):
    """Hexagonal port implemented by every LLM adapter."""

    provider_id: str
    model: str

    def complete(
        self,
        *,
        system_prompt: str,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition],
        temperature: float = 0.0,
    ) -> ProviderResponse:
        ...
