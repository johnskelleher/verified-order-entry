"""Direct httpx adapter for the Anthropic Messages API (Claude)."""
from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

import httpx

from verifiable_order_agent.providers.base import (
    Message,
    ProviderRequestError,
    ProviderResponse,
    ToolCall,
    ToolDefinition,
    UsageStats,
)

ANTHROPIC_BASE_URL = "https://api.anthropic.com/v1"
ANTHROPIC_VERSION = "2023-06-01"


class AnthropicProvider:
    """Implements ``ModelProvider`` for Anthropic Claude via raw ``httpx``."""

    provider_id = "anthropic"

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        base_url: str = ANTHROPIC_BASE_URL,
        max_tokens: int = 4096,
        timeout_seconds: float = 60.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.model = model
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._max_tokens = max_tokens
        self._timeout = timeout_seconds
        self._client = client

    def _serialize_messages(self, messages: Sequence[Message]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "tool":
                block = {
                    "type": "tool_result",
                    "tool_use_id": msg.tool_call_id,
                    "content": msg.text,
                }
                if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                    out[-1]["content"].append(block)
                else:
                    out.append({"role": "user", "content": [block]})
            elif msg.role == "assistant":
                blocks: list[dict[str, Any]] = []
                if msg.text:
                    blocks.append({"type": "text", "text": msg.text})
                for tc in msg.tool_calls:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": tc.call_id,
                            "name": tc.name,
                            "input": tc.arguments,
                        }
                    )
                out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
            else:
                blocks = []
                if msg.text:
                    blocks.append({"type": "text", "text": msg.text})
                for img in msg.images:
                    blocks.append(
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": img.mime_type,
                                "data": img.base64_data,
                            },
                        }
                    )
                if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                    out[-1]["content"].extend(blocks)
                else:
                    out.append({"role": "user", "content": blocks or [{"type": "text", "text": ""}]})
        return out

    @staticmethod
    def _serialize_tools(tools: Sequence[ToolDefinition]) -> list[dict[str, Any]]:
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.parameters,
            }
            for tool in tools
        ]

    def complete(
        self,
        *,
        system_prompt: str,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition],
        temperature: float = 0.0,
    ) -> ProviderResponse:
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self._max_tokens,
            "system": system_prompt,
            "messages": self._serialize_messages(messages),
            "temperature": temperature,
        }
        if tools:
            body["tools"] = self._serialize_tools(tools)

        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "Content-Type": "application/json",
        }
        url = f"{self._base_url}/messages"

        started = time.perf_counter()
        try:
            if self._client is not None:
                resp = self._client.post(url, headers=headers, json=body, timeout=self._timeout)
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    resp = client.post(url, headers=headers, json=body)
        except httpx.HTTPError:
            raise ProviderRequestError("anthropic transport error") from None
        elapsed_ms = (time.perf_counter() - started) * 1000.0

        if resp.status_code >= 400:
            raise ProviderRequestError(
                f"anthropic HTTP {resp.status_code}"
            )

        data = resp.json()
        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        for block in data.get("content") or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text_parts.append(str(block.get("text") or ""))
            elif btype == "tool_use":
                raw_input = block.get("input")
                tool_calls.append(
                    ToolCall(
                        call_id=str(block.get("id") or ""),
                        name=str(block.get("name") or ""),
                        arguments=dict(raw_input) if isinstance(raw_input, dict) else {},
                    )
                )

        usage_raw = data.get("usage") or {}
        usage = UsageStats(
            input_tokens=int(usage_raw.get("input_tokens") or 0),
            output_tokens=int(usage_raw.get("output_tokens") or 0),
            latency_ms=elapsed_ms,
        )
        return ProviderResponse(
            provider_id=self.provider_id,
            model=self.model,
            text="\n".join(text_parts).strip(),
            tool_calls=tuple(tool_calls),
            usage=usage,
            raw_finish_reason=str(data.get("stop_reason") or ""),
        )
