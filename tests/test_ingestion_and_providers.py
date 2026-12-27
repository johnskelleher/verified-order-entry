"""Tests for structure-preserving ingestion and all 4 HTTP LLM provider adapters."""
from __future__ import annotations

import io
import json
from typing import Any

import httpx
from openpyxl import Workbook
from PIL import Image

from verifiable_order_agent.ingestion.document_gather import (
    AttachmentInput,
    DocumentSource,
    list_attachments,
    open_attachment,
)
from verifiable_order_agent.proposal.contract import ORDER_TOOLS
from verifiable_order_agent.providers.base import Message
from verifiable_order_agent.providers.registry import ProviderRegistry
from verifiable_order_agent.security.api_write_auth import InMemoryKeyring


def _make_png(width: int, height: int) -> bytes:
    img = Image.new("RGB", (width, height), color=(10, 20, 30))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_xlsx() -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "PO"
    ws.append(["SKU", "Qty", "Pack Size"])
    ws.append(["BLT-M8-50", 2, 100])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_document_gather_preserves_coordinates_and_separates_images() -> None:
    source = DocumentSource(
        source_id="SRC-TEST",
        channel="email",
        sender="purchasing@buyer01.example",
        subject="PO",
        body="See attached",
        received_at="2026-12-27T10:00:00Z",
        attachments=(
            AttachmentInput(
                name="order.xlsx",
                mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                content=_make_xlsx(),
            ),
            AttachmentInput(
                name="banner.png",
                mime_type="image/png",
                content=_make_png(300, 80),
            ),
        ),
    )

    listed = list_attachments(source)
    atts = {a["name"]: a for a in listed.payload["attachments"]}
    assert atts["order.xlsx"]["sheet_names"] == ["PO"]
    assert atts["banner.png"]["width_px"] == 300
    assert atts["banner.png"]["height_px"] == 80
    assert atts["banner.png"]["megapixels"] == 0.024

    opened_xlsx = open_attachment(source, "order.xlsx")
    rows = opened_xlsx.payload["sheets"][0]["rows"]
    assert rows[1]["cells"] == {"A2": "BLT-M8-50", "B2": 2, "C2": 100}

    opened_img = open_attachment(source, "banner.png")
    assert len(opened_img.images) == 1
    assert "base64" not in opened_img.output_json()


def test_openai_and_grok_wire_adapters() -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("Authorization"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "find_customer",
                                        "arguments": '{"query": "buyer01"}',
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    registry = ProviderRegistry(
        keyring_backend=InMemoryKeyring(),
        env={"OPENAI_API_KEY": "sk-test-openai-key-1234", "XAI_API_KEY": "xai-test-grok-key-1234"},
        http_client=client,
    )

    for prov_id, expected_host in (("openai", "api.openai.com"), ("grok", "api.x.ai")):
        provider = registry.create_provider(prov_id)
        resp = provider.complete(
            system_prompt="You are a test agent.",
            messages=[Message(role="user", text="Hello")],
            tools=ORDER_TOOLS,
        )
        assert resp.provider_id == prov_id
        assert len(resp.tool_calls) == 1
        assert resp.tool_calls[0].name == "find_customer"
        assert resp.tool_calls[0].arguments == {"query": "buyer01"}
        assert expected_host in captured[-1]["url"]
        assert len(captured[-1]["body"]["tools"]) == len(ORDER_TOOLS)


def test_anthropic_wire_adapter() -> None:
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(request.headers))
        body = json.loads(request.content.decode("utf-8"))
        assert body["system"] == "System rules"
        assert body["tools"][0]["input_schema"]["type"] == "object"
        return httpx.Response(
            200,
            json={
                "stop_reason": "tool_use",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_01",
                        "name": "search_stock",
                        "input": {"query": "BLT-M8-50"},
                    }
                ],
                "usage": {"input_tokens": 88, "output_tokens": 19},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    registry = ProviderRegistry(
        keyring_backend=InMemoryKeyring(),
        env={"ANTHROPIC_API_KEY": "sk-ant-test-key-123456"},
        http_client=client,
    )
    provider = registry.create_provider("anthropic", model="claude-sonnet-4-5")
    resp = provider.complete(
        system_prompt="System rules",
        messages=[Message(role="user", text="Check stock")],
        tools=ORDER_TOOLS,
    )
    assert seen_headers["x-api-key"] == "sk-ant-test-key-123456"
    assert seen_headers["anthropic-version"] == "2023-06-01"
    assert resp.tool_calls[0].call_id == "toolu_01"
    assert resp.tool_calls[0].arguments == {"query": "BLT-M8-50"}


def test_gemini_wire_adapter() -> None:
    seen_url = ""

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen_url
        seen_url = str(request.url)
        assert request.headers["x-goog-api-key"] == "AIza-test-gemini-key-1234"
        body = json.loads(request.content.decode("utf-8"))
        assert "functionDeclarations" in body["tools"][0]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "check_duplicate_order",
                                        "args": {
                                            "customer_account": "DEMO-001",
                                            "customer_reference": "PO-1",
                                        },
                                    }
                                }
                            ],
                        },
                    }
                ],
                "usageMetadata": {"promptTokenCount": 75, "candidatesTokenCount": 14},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    registry = ProviderRegistry(
        keyring_backend=InMemoryKeyring(),
        env={"GEMINI_API_KEY": "AIza-test-gemini-key-1234"},
        http_client=client,
    )
    provider = registry.create_provider("gemini", model="gemini-2.5-pro")
    resp = provider.complete(
        system_prompt="System rules",
        messages=[Message(role="user", text="Check duplicates")],
        tools=ORDER_TOOLS,
    )
    assert "models/gemini-2.5-pro:generateContent" in seen_url
    assert resp.tool_calls[0].name == "check_duplicate_order"
    assert resp.usage.input_tokens == 75
