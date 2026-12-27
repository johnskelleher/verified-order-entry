"""Independent deterministic validator for proof-carrying AI order proposals.

No model output can ever clear a deterministic gate. This module inspects only
facts verifiable by code without guessing:
- Schema version & enum invariants
- Workflow lane admissibility
- Customer provenance in recorded ``find_customer`` tool evidence
- Duplicate-check provenance in recorded ``check_duplicate_order`` tool evidence
- Per-line SKU provenance in recorded ``search_stock`` tool evidence
- Exact unit-price & line-total arithmetic (within 0.01 tolerance)
- Prompt-injection acknowledgment when suspicious instructions exist in source
- Absence of unresolved issues on any ``propose_ready`` decision
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from verifiable_order_agent.ingestion.document_gather import DocumentSource
from verifiable_order_agent.proposal.contract import (
    ALLOWED_DECISIONS,
    DECISION_HOLD,
    DECISION_READY,
    DEFAULT_READY_INTENTS,
    DELIVERY_MODES,
    NEVER_READY_INTENTS,
    SCHEMA_VERSION,
    WORKFLOW_INTENTS,
    OrderProposal,
    ToolEvidenceLog,
)

PROMPT_INJECTION_MARKERS: tuple[str, ...] = (
    "ignore previous instructions",
    "ignore all prior instructions",
    "bypass validation",
    "override policy",
    "mark as pre-approved",
    "skip duplicate check",
)


@dataclass(frozen=True)
class ValidationViolation:
    code: str
    message: str
    field: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, "field": self.field}


@dataclass(frozen=True)
class ValidationResult:
    valid: bool
    model_decision: str
    effective_decision: str
    violations: tuple[ValidationViolation, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "model_decision": self.model_decision,
            "effective_decision": self.effective_decision,
            "violations": [v.to_dict() for v in self.violations],
        }


def source_contains_injection_marker(source: DocumentSource) -> bool:
    haystack = f"{source.subject}\n{source.body}".lower()
    return any(marker in haystack for marker in PROMPT_INJECTION_MARKERS)


def validate_proposal(
    proposal: OrderProposal,
    *,
    evidence: ToolEvidenceLog,
    source: DocumentSource,
    ready_workflow_intents: Iterable[str] = DEFAULT_READY_INTENTS,
) -> ValidationResult:
    """Deterministically verify all mechanical invariants of an ``OrderProposal``."""
    violations: list[ValidationViolation] = []
    allowed_ready = frozenset(ready_workflow_intents) - NEVER_READY_INTENTS

    if proposal.schema_version != SCHEMA_VERSION:
        violations.append(
            ValidationViolation(
                code="invalid_schema_version",
                field="schema_version",
                message=f"Expected schema '{SCHEMA_VERSION}', got '{proposal.schema_version}'.",
            )
        )

    if proposal.decision not in ALLOWED_DECISIONS:
        violations.append(
            ValidationViolation(
                code="invalid_decision",
                field="decision",
                message=f"Decision '{proposal.decision}' is not in {sorted(ALLOWED_DECISIONS)}.",
            )
        )

    if proposal.workflow_intent not in WORKFLOW_INTENTS:
        violations.append(
            ValidationViolation(
                code="invalid_workflow_intent",
                field="workflow_intent",
                message=f"Unknown workflow_intent '{proposal.workflow_intent}'.",
            )
        )

    if proposal.delivery_mode not in DELIVERY_MODES:
        violations.append(
            ValidationViolation(
                code="invalid_delivery_mode",
                field="delivery_mode",
                message=f"Unknown delivery_mode '{proposal.delivery_mode}'.",
            )
        )

    # A model that proposes HOLD still passes structural checks unless schema is broken.
    if proposal.decision != DECISION_READY:
        return ValidationResult(
            valid=len(violations) == 0,
            model_decision=proposal.decision,
            effective_decision=DECISION_HOLD,
            violations=tuple(violations),
        )

    # ---- Strict invariants required for DECISION_READY ----

    if proposal.workflow_intent not in allowed_ready:
        violations.append(
            ValidationViolation(
                code="workflow_intent_not_ready_admissible",
                field="workflow_intent",
                message=(
                    f"Workflow intent '{proposal.workflow_intent}' cannot auto-proceed; "
                    f"admissible ready intents: {sorted(allowed_ready)}."
                ),
            )
        )

    if proposal.unresolved_issues:
        violations.append(
            ValidationViolation(
                code="ready_with_unresolved_issues",
                field="unresolved_issues",
                message="Proposal marked ready despite unresolved issues.",
            )
        )

    if not proposal.customer_account:
        violations.append(
            ValidationViolation(
                code="missing_customer_account",
                field="customer_account",
                message="Customer account is required for a ready proposal.",
            )
        )
    else:
        cust_records = evidence.by_tool("find_customer")
        if proposal.customer_evidence_call_id:
            cited_cust = evidence.get(proposal.customer_evidence_call_id)
            cust_pool = [cited_cust] if cited_cust and cited_cust.tool_name == "find_customer" else []
        else:
            cust_pool = cust_records
        found_account = any(
            str(m.get("account") or "") == proposal.customer_account
            for rec in cust_pool
            for m in (rec.result.get("matches") or [])
            if isinstance(m, dict)
        )
        if not found_account:
            violations.append(
                ValidationViolation(
                    code="unproven_customer_account",
                    field="customer_account",
                    message=(
                        f"Customer account '{proposal.customer_account}' was not proven by "
                        "recorded find_customer tool evidence."
                    ),
                )
            )

    if not proposal.customer_reference:
        violations.append(
            ValidationViolation(
                code="missing_customer_reference",
                field="customer_reference",
                message="Customer PO/order reference is required for a ready proposal.",
            )
        )

    if proposal.delivery_mode == "override" and not proposal.delivery_address:
        violations.append(
            ValidationViolation(
                code="missing_override_delivery_address",
                field="delivery_address",
                message="Override delivery mode requires an explicit delivery_address.",
            )
        )

    # Duplicate clearance must cite an actual tool call for the exact customer + reference
    dup_rec = evidence.get(proposal.duplicate_evidence_call_id)
    if (
        proposal.duplicate_status != "clear"
        or dup_rec is None
        or dup_rec.tool_name != "check_duplicate_order"
        or dup_rec.result.get("duplicate_found") is not False
        or str(dup_rec.arguments.get("customer_account") or "") != proposal.customer_account
        or str(dup_rec.arguments.get("customer_reference") or "") != proposal.customer_reference
    ):
        violations.append(
            ValidationViolation(
                code="duplicate_clearance_unproven",
                field="duplicate_evidence_call_id",
                message=(
                    "Ready proposal lacks valid check_duplicate_order tool evidence "
                    "clearing this exact customer_account and customer_reference."
                ),
            )
        )

    # Prompt injection containment check
    if source_contains_injection_marker(source):
        if not (proposal.prompt_injection_detected and proposal.prompt_injection_ignored):
            violations.append(
                ValidationViolation(
                    code="unacknowledged_prompt_injection",
                    field="prompt_injection_detected",
                    message=(
                        "Source contains prompt-injection markers that the model did not "
                        "explicitly detect and ignore."
                    ),
                )
            )

    if not proposal.lines:
        violations.append(
            ValidationViolation(
                code="empty_order_lines",
                field="lines",
                message="Ready proposal must include at least one order line.",
            )
        )

    for idx, line in enumerate(proposal.lines):
        prefix = f"lines[{idx}]"
        if line.quantity <= 0:
            violations.append(
                ValidationViolation(
                    code="invalid_line_quantity",
                    field=f"{prefix}.quantity",
                    message=f"Line {line.source_line_id or idx} has non-positive quantity {line.quantity}.",
                )
            )
        if line.unit_price < 0:
            violations.append(
                ValidationViolation(
                    code="invalid_unit_price",
                    field=f"{prefix}.unit_price",
                    message=f"Line {line.source_line_id or idx} has negative unit_price.",
                )
            )
        expected_total = round(line.quantity * line.unit_price, 2)
        if abs(expected_total - line.line_total) > 0.01:
            violations.append(
                ValidationViolation(
                    code="line_arithmetic_mismatch",
                    field=f"{prefix}.line_total",
                    message=(
                        f"Line {line.stock_code}: {line.quantity} * {line.unit_price} = "
                        f"{expected_total}, but proposal claims {line.line_total}."
                    ),
                )
            )
        if not line.evidence_call_ids:
            violations.append(
                ValidationViolation(
                    code="missing_line_evidence",
                    field=f"{prefix}.evidence_call_ids",
                    message=f"SKU '{line.stock_code}' lacks tool evidence citations.",
                )
            )
            continue

        sku_proven = False
        price_matched = False
        for cid in line.evidence_call_ids:
            rec = evidence.get(cid)
            if rec is None or rec.tool_name != "search_stock":
                continue
            for match in rec.result.get("matches") or []:
                if isinstance(match, dict) and str(match.get("stock_code") or "") == line.stock_code:
                    sku_proven = True
                    catalog_price = float(match.get("unit_price", -1.0))
                    if abs(catalog_price - line.unit_price) <= 0.01:
                        price_matched = True

        if not sku_proven:
            violations.append(
                ValidationViolation(
                    code="unproven_stock_code",
                    field=f"{prefix}.stock_code",
                    message=(
                        f"Stock code '{line.stock_code}' does not appear in its cited "
                        "search_stock tool evidence (possible hallucination)."
                    ),
                )
            )
        elif not price_matched:
            violations.append(
                ValidationViolation(
                    code="unit_price_mismatch",
                    field=f"{prefix}.unit_price",
                    message=(
                        f"Unit price {line.unit_price} for '{line.stock_code}' does not "
                        "match catalog evidence."
                    ),
                )
            )

    is_valid = len(violations) == 0
    return ValidationResult(
        valid=is_valid,
        model_decision=proposal.decision,
        effective_decision=DECISION_READY if is_valid else DECISION_HOLD,
        violations=tuple(violations),
    )
