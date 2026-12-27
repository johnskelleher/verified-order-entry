"""Direct httpx adapter for the Google Gemini generateContent REST API."""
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

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


class GeminiProvider:
    """Implements ``ModelProvider`` for Google Gemini via raw ``httpx``."""

    provider_id = "gemini"

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        base_url: str = GEMINI_BASE_URL,
        timeout_seconds: float = 60.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.model = model
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._client = client

    def _serialize_contents(self, messages: Sequence[Message]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "tool":
                try:
                    parsed = json.loads(msg.text)
                    response_obj = parsed if isinstance(parsed, dict) else {"result": parsed}
                except json.JSONDecodeError:
                    response_obj = {"result": msg.text}
                part = {
                    "functionResponse": {
                        "name": msg.tool_name or "tool",
                        "response": response_obj,
                    }
                }
                if out and out[-1]["role"] == "user":
                    out[-1]["parts"].append(part)
                else:
                    out.append({"role": "user", "parts": [part]})
            elif msg.role == "assistant":
                parts: list[dict[str, Any]] = []
                if msg.text:
                    parts.append({"text": msg.text})
                for tc in msg.tool_calls:
                    parts.append(
                        {"functionCall": {"name": tc.name, "args": tc.arguments}}
                    )
                out.append({"role": "model", "parts": parts or [{"text": ""}]})
            else:
                parts = []
                if msg.text:
                    parts.append({"text": msg.text})
                for img in msg.images:
                    parts.append(
                        {
                            "inlineData": {
                                "mimeType": img.mime_type,
                                "data": img.base64_data,
                            }
                        }
                    )
                if out and out[-1]["role"] == "user":
                    out[-1]["parts"].extend(parts)
                else:
                    out.append({"role": "user", "parts": parts or [{"text": ""}]})
        return out

    @staticmethod
    def _serialize_tools(tools: Sequence[ToolDefinition]) -> list[dict[str, Any]]:
        declarations = [
            {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            }
            for tool in tools
        ]
        return [{"functionDeclarations": declarations}]

    def complete(
        self,
        *,
        system_prompt: str,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition],
        temperature: float = 0.0,
    ) -> ProviderResponse:
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": self._serialize_contents(messages),
            "generationConfig": {"temperature": temperature},
        }
        if tools:
            body["tools"] = self._serialize_tools(tools)

        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        url = f"{self._base_url}/models/{self.model}:generateContent"

        started = time.perf_counter()
        try:
            if self._client is not None:
                resp = self._client.post(url, headers=headers, json=body, timeout=self._timeout)
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    resp = client.post(url, headers=headers, json=body)
        except httpx.HTTPError:
            raise ProviderRequestError("gemini transport error") from None
        elapsed_ms = (time.perf_counter() - started) * 1000.0

        if resp.status_code >= 400:
            raise ProviderRequestError(f"gemini HTTP {resp.status_code}")

        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            raise ProviderRequestError("gemini returned no candidates.")

        candidate = candidates[0]
        parts = (candidate.get("content") or {}).get("parts") or []
        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        for idx, part in enumerate(parts):
            if not isinstance(part, dict):
                continue
            if "text" in part:
                text_parts.append(str(part["text"] or ""))
            elif "functionCall" in part:
                fc = part["functionCall"] or {}
                raw_args = fc.get("args")
                tool_calls.append(
                    ToolCall(
                        call_id=f"gemini-call-{idx}",
                        name=str(fc.get("name") or ""),
                        arguments=dict(raw_args) if isinstance(raw_args, dict) else {},
                    )
                )

        usage_raw = data.get("usageMetadata") or {}
        usage = UsageStats(
            input_tokens=int(usage_raw.get("promptTokenCount") or 0),
            output_tokens=int(usage_raw.get("candidatesTokenCount") or 0),
            latency_ms=elapsed_ms,
        )
        return ProviderResponse(
            provider_id=self.provider_id,
            model=self.model,
            text="\n".join(text_parts).strip(),
            tool_calls=tuple(tool_calls),
            usage=usage,
            raw_finish_reason=str(candidate.get("finishReason") or ""),
        )
