"""Bounded multi-provider proposal loop with read-only evidence tool execution."""
from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from verifiable_order_agent.ingestion.document_gather import (
    DocumentSource,
    list_attachments,
    open_attachment,
)
from verifiable_order_agent.proposal.contract import (
    DECISION_HOLD,
    DEFAULT_READY_INTENTS,
    ORDER_TOOLS,
    SCHEMA_VERSION,
    SYSTEM_PROMPT,
    EvidenceRecord,
    OrderProposal,
    ToolEvidenceLog,
)
from verifiable_order_agent.proposal.validator import ValidationResult, validate_proposal
from verifiable_order_agent.providers.base import Message, ModelProvider, UsageStats

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


class ReadOnlyERP(Protocol):
    """Read-only ERP interface exposed to the AI proposal loop."""

    def find_customer(self, query: str) -> list[dict[str, Any]]: ...
    def search_stock(self, query: str) -> list[dict[str, Any]]: ...
    def check_duplicate_order(
        self, customer_account: str, customer_reference: str
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class ProposalRunResult:
    provider_id: str
    model: str
    proposal: OrderProposal
    validation: ValidationResult
    evidence: ToolEvidenceLog
    turns: int
    total_usage: UsageStats
    parse_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "model": self.model,
            "proposal": self.proposal.to_dict(),
            "validation": self.validation.to_dict(),
            "evidence": self.evidence.to_list(),
            "turns": self.turns,
            "usage": self.total_usage.to_dict(),
            "parse_error": self.parse_error,
        }


def _extract_json_object(text: str) -> dict[str, Any]:
    stripped = text.strip()
    fence = _JSON_FENCE_RE.search(stripped)
    if fence:
        stripped = fence.group(1).strip()
    else:
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start != -1 and end != -1 and end > start:
            stripped = stripped[start : end + 1]
    parsed = json.loads(stripped)
    if not isinstance(parsed, dict):
        raise ValueError("Proposal JSON must be an object.")
    return parsed


def _execute_read_only_tool(
    *,
    name: str,
    arguments: dict[str, Any],
    source: DocumentSource,
    erp: ReadOnlyERP,
) -> tuple[dict[str, Any], tuple[Any, ...]]:
    """Run a single bounded read-only tool; never raises into the model loop."""
    try:
        if name == "list_attachments":
            res = list_attachments(source)
            return res.payload, res.images
        if name == "open_attachment":
            att_name = str(arguments.get("name") or "")
            res = open_attachment(source, att_name)
            return res.payload, res.images
        if name == "find_customer":
            query = str(arguments.get("query") or "")
            matches = erp.find_customer(query)
            return {"query": query, "match_count": len(matches), "matches": matches[:10]}, ()
        if name == "search_stock":
            query = str(arguments.get("query") or "")
            matches = erp.search_stock(query)
            return {"query": query, "match_count": len(matches), "matches": matches[:10]}, ()
        if name == "check_duplicate_order":
            account = str(arguments.get("customer_account") or "")
            ref = str(arguments.get("customer_reference") or "")
            return erp.check_duplicate_order(account, ref), ()
        return {"error": "unknown_tool", "tool_name": name}, ()
    except Exception:
        return {"error": "tool_execution_error"}, ()


def run_proposal_loop(
    *,
    source: DocumentSource,
    provider: ModelProvider,
    erp: ReadOnlyERP,
    max_turns: int = 8,
    ready_workflow_intents: Iterable[str] = DEFAULT_READY_INTENTS,
) -> ProposalRunResult:
    """Run the bounded read-only tool loop and deterministically validate the proposal."""
    initial_payload = {
        "source_id": source.source_id,
        "channel": source.channel,
        "sender": source.sender,
        "subject": source.subject,
        "received_at": source.received_at,
        "body": source.body,
        "attachment_names": [a.name for a in source.attachments],
    }
    messages: list[Message] = [
        Message(role="user", text=json.dumps(initial_payload, ensure_ascii=False, indent=2))
    ]
    evidence = ToolEvidenceLog()
    total_in = 0
    total_out = 0
    total_ms = 0.0
    final_text = ""
    turns = 0

    for turn in range(1, max_turns + 1):
        turns = turn
        response = provider.complete(
            system_prompt=SYSTEM_PROMPT,
            messages=messages,
            tools=ORDER_TOOLS,
            temperature=0.0,
        )
        total_in += response.usage.input_tokens
        total_out += response.usage.output_tokens
        total_ms += response.usage.latency_ms

        if response.tool_calls:
            messages.append(
                Message(role="assistant", text=response.text, tool_calls=response.tool_calls)
            )
            followup_images: list[Any] = []
            for tc in response.tool_calls:
                payload, images = _execute_read_only_tool(
                    name=tc.name,
                    arguments=tc.arguments,
                    source=source,
                    erp=erp,
                )
                evidence.add(
                    EvidenceRecord(
                        call_id=tc.call_id,
                        tool_name=tc.name,
                        arguments=tc.arguments,
                        result=payload,
                    )
                )
                messages.append(
                    Message(
                        role="tool",
                        text=json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        tool_call_id=tc.call_id,
                        tool_name=tc.name,
                    )
                )
                followup_images.extend(images)
            if followup_images:
                messages.append(
                    Message(
                        role="user",
                        text="Attached image payload(s) from open_attachment for visual inspection.",
                        images=tuple(followup_images),
                    )
                )
            continue

        final_text = response.text
        break

    usage = UsageStats(input_tokens=total_in, output_tokens=total_out, latency_ms=total_ms)
    parse_error = ""
    try:
        raw_obj = _extract_json_object(final_text)
        proposal = OrderProposal.from_dict(raw_obj)
    except Exception:
        parse_error = "Model did not return a valid JSON proposal."
        proposal = OrderProposal(
            schema_version=SCHEMA_VERSION,
            decision=DECISION_HOLD,
            workflow_intent="unknown",
            customer_account="",
            customer_reference="",
            unresolved_issues=(parse_error,),
            reasoning_summary="Fail-closed hold after malformed model output.",
        )

    validation = validate_proposal(
        proposal,
        evidence=evidence,
        source=source,
        ready_workflow_intents=ready_workflow_intents,
    )
    return ProposalRunResult(
        provider_id=provider.provider_id,
        model=provider.model,
        proposal=proposal,
        validation=validation,
        evidence=evidence,
        turns=turns,
        total_usage=usage,
        parse_error=parse_error,
    )
