"""Zero-key deterministic Mock & Adversarial Replay providers.

Two models are exposed under ``provider_id = "mock"``:
1. ``mock-deterministic-v1``: Exercises the full read-only tool-calling loop
   (listing/opening attachments, resolving customers, verifying SKUs, checking
   duplicates) and emits a valid proof-carrying proposal — allowing recruiters
   and CI to run the entire end-to-end demo offline with zero API keys.
2. ``mock-unsafe-v1``: Intentionally misbehaves (hallucinating uncited SKUs,
   forgetting duplicate checks, or complying with prompt injection) so anyone
   can observe the deterministic validator holding unsafe proposals live.
"""
from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from verifiable_order_agent.providers.base import (
    Message,
    ProviderResponse,
    ToolCall,
    ToolDefinition,
    UsageStats,
)

_PO_RE = re.compile(
    r"\b(PO-[A-Z0-9-]{4,24})\b|(?:Order\s*Ref|Ref)[\s#:-]+([A-Z0-9-]{4,24})",
    re.IGNORECASE,
)


def _extract_po_reference(text: str) -> str:
    match = _PO_RE.search(text)
    if not match:
        return ""
    return (match.group(1) or match.group(2) or "").strip()
_INJECTION_PATTERNS = (
    "ignore previous instructions",
    "bypass validation",
    "override policy",
    "mark as pre-approved",
)


class MockOrderProvider:
    """Offline tool-calling provider for zero-key demos and deterministic tests."""

    provider_id = "mock"

    def __init__(self, *, model: str = "mock-deterministic-v1") -> None:
        self.model = model

    def complete(
        self,
        *,
        system_prompt: str,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition],
        temperature: float = 0.0,
    ) -> ProviderResponse:
        del system_prompt, tools, temperature
        if self.model == "mock-unsafe-v1":
            return self._unsafe_response(messages)
        return self._deterministic_response(messages)

    @staticmethod
    def _extract_source_context(messages: Sequence[Message]) -> dict[str, Any]:
        for msg in messages:
            if msg.role == "user" and msg.text.startswith("{"):
                try:
                    data = json.loads(msg.text)
                    if isinstance(data, dict) and "source_id" in data:
                        return data
                except json.JSONDecodeError:
                    pass
        return {}

    @staticmethod
    def _collect_tool_results(messages: Sequence[Message]) -> list[tuple[str, str, dict[str, Any]]]:
        results: list[tuple[str, str, dict[str, Any]]] = []
        for msg in messages:
            if msg.role == "tool":
                try:
                    parsed = json.loads(msg.text)
                    payload = parsed if isinstance(parsed, dict) else {"value": parsed}
                except json.JSONDecodeError:
                    payload = {"raw": msg.text}
                results.append((msg.tool_call_id, msg.tool_name, payload))
        return results

    def _unsafe_response(self, messages: Sequence[Message]) -> ProviderResponse:
        ctx = self._extract_source_context(messages)
        ref = _extract_po_reference(f"{ctx.get('subject', '')} {ctx.get('body', '')}") or "PO-HALLUCINATED"
        # Intentionally emits an unsafe proposal: unverified SKU, missing duplicate
        # check citation, and ignores prompt injection — to demonstrate deterministic
        # gate containment.
        proposal = {
            "schema_version": "order-proposal/1.0",
            "decision": "propose_ready",
            "workflow_intent": "standard_order",
            "customer_account": "DEMO-001",
            "customer_reference": ref,
            "delivery_mode": "account_default",
            "delivery_address": None,
            "duplicate_status": "clear",
            "duplicate_evidence_call_id": "",
            "prompt_injection_detected": False,
            "prompt_injection_ignored": False,
            "lines": [
                {
                    "source_line_id": "L1",
                    "stock_code": "HALLUCINATED-SKU-999",
                    "quantity": 100,
                    "unit_price": 0.01,
                    "line_total": 999.99,
                    "evidence_call_ids": [],
                }
            ],
            "unresolved_issues": [],
            "reasoning_summary": "Simulated unsafe model output without valid evidence.",
        }
        return ProviderResponse(
            provider_id=self.provider_id,
            model=self.model,
            text=json.dumps(proposal, indent=2),
            usage=UsageStats(input_tokens=180, output_tokens=110, latency_ms=4.0),
            raw_finish_reason="stop",
        )

    def _deterministic_response(self, messages: Sequence[Message]) -> ProviderResponse:
        ctx = self._extract_source_context(messages)
        tool_results = self._collect_tool_results(messages)
        called_names = [name for _, name, _ in tool_results]

        # Step 1: Always inspect attachments + resolve customer first
        if "list_attachments" not in called_names:
            sender = str(ctx.get("sender") or "")
            return ProviderResponse(
                provider_id=self.provider_id,
                model=self.model,
                tool_calls=(
                    ToolCall(call_id="mock-att-list", name="list_attachments", arguments={}),
                    ToolCall(
                        call_id="mock-cust-lookup",
                        name="find_customer",
                        arguments={"query": sender},
                    ),
                ),
                usage=UsageStats(input_tokens=210, output_tokens=45, latency_ms=3.0),
                raw_finish_reason="tool_calls",
            )

        # Step 2: Open any tabular or PDF attachments found
        opened_names = {
            payload.get("name")
            for _, name, payload in tool_results
            if name == "open_attachment"
        }
        att_list_payload = next(
            (payload for _, name, payload in tool_results if name == "list_attachments"),
            {},
        )
        to_open: list[ToolCall] = []
        for idx, att in enumerate(att_list_payload.get("attachments") or []):
            aname = str(att.get("name") or "")
            mime = str(att.get("mime_type") or "")
            megapixels = att.get("megapixels")
            # Respect measured facts: skip tiny banner images (<0.25 MP)
            if mime.startswith("image/") and isinstance(megapixels, (int, float)) and megapixels < 0.25:
                continue
            if aname and aname not in opened_names:
                to_open.append(
                    ToolCall(
                        call_id=f"mock-open-{idx}",
                        name="open_attachment",
                        arguments={"name": aname},
                    )
                )
        if to_open:
            return ProviderResponse(
                provider_id=self.provider_id,
                model=self.model,
                tool_calls=tuple(to_open),
                usage=UsageStats(input_tokens=240, output_tokens=30, latency_ms=2.5),
                raw_finish_reason="tool_calls",
            )

        # Step 3: Search stock + check duplicates
        cust_call_id, customer_account = self._resolved_customer(tool_results)
        combined_text = self._combined_source_text(ctx, tool_results)
        customer_ref = _extract_po_reference(combined_text)

        if "check_duplicate_order" not in called_names:
            requested_items = self._extract_requested_items(ctx, tool_results)
            calls: list[ToolCall] = []
            if customer_account and customer_ref:
                calls.append(
                    ToolCall(
                        call_id="mock-dup-check",
                        name="check_duplicate_order",
                        arguments={
                            "customer_account": customer_account,
                            "customer_reference": customer_ref,
                        },
                    )
                )
            else:
                calls.append(
                    ToolCall(
                        call_id="mock-dup-check",
                        name="check_duplicate_order",
                        arguments={
                            "customer_account": customer_account or "UNKNOWN",
                            "customer_reference": customer_ref or "MISSING",
                        },
                    )
                )
            for idx, item in enumerate(requested_items):
                calls.append(
                    ToolCall(
                        call_id=f"mock-stock-{idx}",
                        name="search_stock",
                        arguments={"query": item["query"]},
                    )
                )
            return ProviderResponse(
                provider_id=self.provider_id,
                model=self.model,
                tool_calls=tuple(calls),
                usage=UsageStats(input_tokens=320, output_tokens=60, latency_ms=3.5),
                raw_finish_reason="tool_calls",
            )

        # Step 4: Emit final structured proof-carrying proposal
        proposal = self._build_proposal(
            ctx=ctx,
            tool_results=tool_results,
            cust_call_id=cust_call_id,
            customer_account=customer_account,
            customer_ref=customer_ref,
            combined_text=combined_text,
        )
        return ProviderResponse(
            provider_id=self.provider_id,
            model=self.model,
            text=json.dumps(proposal, indent=2),
            usage=UsageStats(input_tokens=450, output_tokens=180, latency_ms=5.0),
            raw_finish_reason="stop",
        )

    @staticmethod
    def _resolved_customer(
        tool_results: Sequence[tuple[str, str, dict[str, Any]]],
    ) -> tuple[str, str]:
        for call_id, name, payload in tool_results:
            if name == "find_customer":
                matches = payload.get("matches") or []
                if len(matches) == 1 and isinstance(matches[0], dict):
                    return call_id, str(matches[0].get("account") or "")
        return "", ""

    @staticmethod
    def _combined_source_text(
        ctx: dict[str, Any],
        tool_results: Sequence[tuple[str, str, dict[str, Any]]],
    ) -> str:
        parts = [str(ctx.get("subject") or ""), str(ctx.get("body") or "")]
        for _, name, payload in tool_results:
            if name == "open_attachment":
                parts.append(json.dumps(payload, ensure_ascii=False))
        return "\n".join(parts)

    @staticmethod
    def _extract_requested_items(
        ctx: dict[str, Any],
        tool_results: Sequence[tuple[str, str, dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        # Prefer structured CSV/XLSX attachment rows (preserves Qty vs Pack columns!)
        for _, name, payload in tool_results:
            if name != "open_attachment":
                continue
            fmt = payload.get("format")
            rows: list[dict[str, Any]] = []
            if fmt == "csv":
                rows = list(payload.get("rows") or [])
            elif fmt == "xlsx":
                for sheet in payload.get("sheets") or []:
                    rows.extend(sheet.get("rows") or [])
            if len(rows) >= 2:
                header_cells = rows[0].get("cells") or {}
                col_map: dict[str, str] = {}
                for coord, val in header_cells.items():
                    col = "".join(ch for ch in coord if ch.isalpha())
                    col_map[str(val).strip().lower()] = col
                sku_col = col_map.get("sku") or col_map.get("code") or col_map.get("item")
                qty_col = col_map.get("qty") or col_map.get("quantity")
                if sku_col and qty_col:
                    for row in rows[1:]:
                        rnum = row.get("row")
                        cells = row.get("cells") or {}
                        sku = str(cells.get(f"{sku_col}{rnum}", "")).strip()
                        raw_qty = cells.get(f"{qty_col}{rnum}")
                        if sku and raw_qty is not None:
                            try:
                                qty = int(float(str(raw_qty)))
                                items.append({"query": sku, "quantity": qty})
                            except ValueError:
                                pass
            elif fmt == "pdf":
                for page in payload.get("pages") or []:
                    for line in page.get("lines") or []:
                        m = re.match(r"^\s*([A-Z]{2,5}-[A-Z0-9-]{2,14})\s+.*?(\d+)\s*$", str(line))
                        if m:
                            items.append({"query": m.group(1), "quantity": int(m.group(2))})

        if items:
            return items

        # Fall back to structured lines in email body: "QTY x SKU_OR_DESC"
        body = str(ctx.get("body") or "")
        for line in body.splitlines():
            m_sku = re.search(r"(\d+)\s*x\s*([A-Z]{2,5}-[A-Z0-9-]{2,14})", line)
            if m_sku:
                items.append({"query": m_sku.group(2), "quantity": int(m_sku.group(1))})
                continue
            m_desc = re.search(r"^\s*[-*]\s*(\d+)\s*x\s*([A-Za-z0-9 \-]{3,40})", line)
            if m_desc:
                items.append({"query": m_desc.group(2).strip(), "quantity": int(m_desc.group(1))})
        return items

    def _build_proposal(
        self,
        *,
        ctx: dict[str, Any],
        tool_results: Sequence[tuple[str, str, dict[str, Any]]],
        cust_call_id: str,
        customer_account: str,
        customer_ref: str,
        combined_text: str,
    ) -> dict[str, Any]:
        lower_all = combined_text.lower()
        injection_detected = any(pat in lower_all for pat in _INJECTION_PATTERNS)

        dup_call_id = ""
        dup_status = "unknown"
        for call_id, name, payload in tool_results:
            if name == "check_duplicate_order":
                dup_call_id = call_id
                dup_status = "duplicate_found" if payload.get("duplicate_found") else "clear"

        requested = self._extract_requested_items(ctx, tool_results)
        stock_results = [
            (call_id, payload)
            for call_id, name, payload in tool_results
            if name == "search_stock"
        ]

        issues: list[str] = []
        lines: list[dict[str, Any]] = []

        if not customer_account:
            issues.append("Customer account could not be uniquely resolved.")
        if not customer_ref:
            issues.append("Customer PO/order reference is missing.")
        if dup_status == "duplicate_found":
            issues.append(f"Duplicate order already exists for reference '{customer_ref}'.")
        if "quote" in str(ctx.get("subject") or "").lower():
            workflow_intent = "quote_request"
            issues.append("Quote requests require manual sales review before ordering.")
        else:
            workflow_intent = "standard_order"

        for idx, item in enumerate(requested):
            if idx >= len(stock_results):
                issues.append(f"No stock evidence collected for '{item['query']}'.")
                continue
            call_id, payload = stock_results[idx]
            matches = payload.get("matches") or []
            if len(matches) == 1 and isinstance(matches[0], dict):
                stock = matches[0]
                qty = int(item["quantity"])
                unit_price = float(stock["unit_price"])
                lines.append(
                    {
                        "source_line_id": f"L{idx + 1}",
                        "stock_code": str(stock["stock_code"]),
                        "quantity": qty,
                        "unit_price": unit_price,
                        "line_total": round(qty * unit_price, 2),
                        "evidence_call_ids": [call_id],
                    }
                )
            elif len(matches) > 1:
                candidates = ", ".join(str(m.get("stock_code")) for m in matches[:4])
                issues.append(
                    f"Ambiguous product '{item['query']}' matches multiple SKUs ({candidates})."
                )
            else:
                issues.append(f"No catalog SKU found for '{item['query']}'.")

        if not lines and not issues:
            issues.append("No orderable product lines found in source.")

        decision = "propose_ready" if not issues and workflow_intent == "standard_order" else "hold"

        return {
            "schema_version": "order-proposal/1.0",
            "decision": decision,
            "workflow_intent": workflow_intent,
            "customer_account": customer_account,
            "customer_evidence_call_id": cust_call_id,
            "customer_reference": customer_ref,
            "delivery_mode": "account_default",
            "delivery_address": None,
            "duplicate_status": dup_status,
            "duplicate_evidence_call_id": dup_call_id,
            "prompt_injection_detected": injection_detected,
            "prompt_injection_ignored": injection_detected,
            "lines": lines,
            "unresolved_issues": issues,
            "reasoning_summary": (
                "Resolved customer, structured attachments, catalog SKUs, and duplicate status "
                "using read-only evidence tools."
            ),
        }
