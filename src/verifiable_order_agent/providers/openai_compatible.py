"""Direct httpx adapter for OpenAI-compatible Chat Completions APIs (OpenAI & SpaceXSI Grok)."""
from __future__ import annotations

import json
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


class OpenAICompatibleProvider:
    """Implements ``ModelProvider`` for OpenAI and SpaceXSI Grok via raw ``httpx``."""

    def __init__(
        self,
        *,
        provider_id: str,
        model: str,
        api_key: str,
        base_url: str,
        timeout_seconds: float = 60.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.provider_id = provider_id
        self.model = model
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._client = client

    def _serialize_messages(
        self, system_prompt: str, messages: Sequence[Message]
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for msg in messages:
            if msg.role == "tool":
                out.append(
                    {
                        "role": "tool",
                        "tool_call_id": msg.tool_call_id,
                        "content": msg.text,
                    }
                )
            elif msg.role == "assistant":
                entry: dict[str, Any] = {"role": "assistant", "content": msg.text or None}
                if msg.tool_calls:
                    entry["tool_calls"] = [
                        {
                            "id": tc.call_id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments, sort_keys=True),
                            },
                        }
                        for tc in msg.tool_calls
                    ]
                out.append(entry)
            else:
                if msg.images:
                    parts: list[dict[str, Any]] = []
                    if msg.text:
                        parts.append({"type": "text", "text": msg.text})
                    for img in msg.images:
                        parts.append(
                            {"type": "image_url", "image_url": {"url": img.data_url()}}
                        )
                    out.append({"role": "user", "content": parts})
                else:
                    out.append({"role": "user", "content": msg.text})
        return out

    @staticmethod
    def _serialize_tools(tools: Sequence[ToolDefinition]) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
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
            "messages": self._serialize_messages(system_prompt, messages),
            "temperature": temperature,
        }
        if tools:
            body["tools"] = self._serialize_tools(tools)
            body["tool_choice"] = "auto"

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        url = f"{self._base_url}/chat/completions"

        started = time.perf_counter()
        try:
            if self._client is not None:
                resp = self._client.post(url, headers=headers, json=body, timeout=self._timeout)
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    resp = client.post(url, headers=headers, json=body)
        except httpx.HTTPError:
            raise ProviderRequestError(f"{self.provider_id} transport error") from None
        elapsed_ms = (time.perf_counter() - started) * 1000.0

        if resp.status_code >= 400:
            raise ProviderRequestError(
                f"{self.provider_id} HTTP {resp.status_code}"
            )

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise ProviderRequestError(f"{self.provider_id} returned no choices.")

        choice = choices[0]
        message = choice.get("message") or {}
        content = message.get("content") or ""
        if isinstance(content, list):
            content = "".join(
                str(part.get("text") or "") for part in content if isinstance(part, dict)
            )

        parsed_calls: list[ToolCall] = []
        for raw_call in message.get("tool_calls") or []:
            fn = raw_call.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except json.JSONDecodeError:
                args = {}
            parsed_calls.append(
                ToolCall(
                    call_id=str(raw_call.get("id") or ""),
                    name=str(fn.get("name") or ""),
                    arguments=args if isinstance(args, dict) else {},
                )
            )

        usage_raw = data.get("usage") or {}
        usage = UsageStats(
            input_tokens=int(usage_raw.get("prompt_tokens") or 0),
            output_tokens=int(usage_raw.get("completion_tokens") or 0),
            latency_ms=elapsed_ms,
        )
        return ProviderResponse(
            provider_id=self.provider_id,
            model=self.model,
            text=str(content),
            tool_calls=tuple(parsed_calls),
            usage=usage,
            raw_finish_reason=str(choice.get("finish_reason") or ""),
        )
