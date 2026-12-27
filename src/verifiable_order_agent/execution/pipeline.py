"""Deterministic preflight -> lease -> commit journal -> write -> read-back pipeline."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from verifiable_order_agent.execution.commit_journal import CommitJournal
from verifiable_order_agent.execution.lease import ExecutionLeaseCoordinator
from verifiable_order_agent.execution.mock_erp import MockERP
from verifiable_order_agent.proposal.contract import DECISION_READY, OrderProposal
from verifiable_order_agent.proposal.validator import ValidationResult


@dataclass(frozen=True)
class ExecutionOutcome:
    status: str  # verified | held_before_write | held_after_readback | unknown
    environment: str
    erp_order_number: str = ""
    reasons: tuple[str, ...] = ()
    stages: tuple[dict[str, str], ...] = ()
    readback_order: dict[str, Any] | None = None
    journal: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "environment": self.environment,
            "erp_order_number": self.erp_order_number,
            "reasons": list(self.reasons),
            "stages": list(self.stages),
            "readback_order": self.readback_order,
            "journal": self.journal,
        }


def _verify_readback(
    *,
    proposal: OrderProposal,
    expected_address: str,
    readback: dict[str, Any] | None,
) -> list[str]:
    mismatches: list[str] = []
    if readback is None:
        return ["Created order could not be read back from ERP."]
    if readback.get("customer_account") != proposal.customer_account:
        mismatches.append("Read-back customer_account mismatch.")
    if readback.get("customer_reference") != proposal.customer_reference:
        mismatches.append("Read-back customer_reference mismatch.")
    if readback.get("delivery_address") != expected_address:
        mismatches.append("Read-back delivery_address mismatch.")

    rb_lines = readback.get("lines") or []
    if len(rb_lines) != len(proposal.lines):
        mismatches.append(
            f"Read-back line count {len(rb_lines)} != expected {len(proposal.lines)}."
        )
        return mismatches

    for idx, (exp, actual) in enumerate(zip(proposal.lines, rb_lines, strict=True)):
        if actual.get("stock_code") != exp.stock_code:
            mismatches.append(f"Line {idx + 1} stock_code mismatch.")
        if int(actual.get("quantity", -1)) != exp.quantity:
            mismatches.append(
                f"Line {idx + 1} ({exp.stock_code}) quantity mismatch: "
                f"expected {exp.quantity}, read back {actual.get('quantity')}."
            )
        if abs(float(actual.get("line_total", -1.0)) - exp.line_total) > 0.01:
            mismatches.append(f"Line {idx + 1} ({exp.stock_code}) line_total mismatch.")
    return mismatches


def execute_verified_order(
    *,
    item_id: str,
    proposal: OrderProposal,
    validation: ValidationResult,
    erp: MockERP,
    lease_coordinator: ExecutionLeaseCoordinator,
    journal_dir: Path,
    environment: str = "sandbox",
) -> ExecutionOutcome:
    """Execute a validated proposal under a single-writer lease with mandatory read-back."""
    stages: list[dict[str, str]] = []

    if validation.effective_decision != DECISION_READY or not validation.valid:
        reasons = tuple(v.message for v in validation.violations) or (
            "Proposal was held prior to execution.",
        )
        stages.append({"stage": "validation_gate", "status": "held"})
        return ExecutionOutcome(
            status="held_before_write",
            environment=environment,
            reasons=reasons,
            stages=tuple(stages),
        )
    stages.append({"stage": "validation_gate", "status": "passed"})

    with lease_coordinator.acquire(item_id=item_id, environment=environment) as lease:
        # 1. Fresh deterministic preflight (never trust cached or model claims)
        customer = erp.get_customer_exact(proposal.customer_account)
        if customer is None or customer.get("status") != "active":
            lease.mark_safe_terminal("held_before_write")
            stages.append({"stage": "preflight", "status": "held"})
            return ExecutionOutcome(
                status="held_before_write",
                environment=environment,
                reasons=(f"Preflight failed: customer '{proposal.customer_account}' not active.",),
                stages=tuple(stages),
            )

        dup = erp.check_duplicate_order(proposal.customer_account, proposal.customer_reference)
        if dup.get("duplicate_found"):
            lease.mark_safe_terminal("held_before_write")
            stages.append({"stage": "preflight", "status": "held"})
            return ExecutionOutcome(
                status="held_before_write",
                environment=environment,
                reasons=(
                    f"Preflight failed: duplicate order already exists for '{proposal.customer_reference}'.",
                ),
                stages=tuple(stages),
            )

        preflight_lines: list[dict[str, Any]] = []
        for line in proposal.lines:
            stock = erp.get_stock_exact(line.stock_code)
            if stock is None:
                lease.mark_safe_terminal("held_before_write")
                stages.append({"stage": "preflight", "status": "held"})
                return ExecutionOutcome(
                    status="held_before_write",
                    environment=environment,
                    reasons=(f"Preflight failed: stock code '{line.stock_code}' no longer exists.",),
                    stages=tuple(stages),
                )
            if int(stock.get("free_stock", 0)) < line.quantity:
                lease.mark_safe_terminal("held_before_write")
                stages.append({"stage": "preflight", "status": "held"})
                return ExecutionOutcome(
                    status="held_before_write",
                    environment=environment,
                    reasons=(
                        f"Preflight failed: insufficient stock for '{line.stock_code}' "
                        f"(requested {line.quantity}, free {stock.get('free_stock')}).",
                    ),
                    stages=tuple(stages),
                )
            preflight_lines.append(
                {
                    "stock_code": line.stock_code,
                    "quantity": line.quantity,
                    "unit_price": float(stock["unit_price"]),
                    "line_total": round(line.quantity * float(stock["unit_price"]), 2),
                }
            )
        stages.append({"stage": "preflight", "status": "passed"})

        expected_address = (
            proposal.delivery_address
            if proposal.delivery_mode == "override" and proposal.delivery_address
            else str(customer["default_address"])
        )

        # 2. Persist point-of-no-return commit journal BEFORE invoking ERP write
        journal = CommitJournal(
            journal_path=journal_dir / f"{lease.lease_id}.json",
            item_id=item_id,
            environment=environment,
            customer_account=proposal.customer_account,
            customer_reference=proposal.customer_reference,
        )
        journal.persist_point_of_no_return()
        stages.append({"stage": "commit_journal", "status": "persisted"})

        # 3. Irreversible ERP write (if this raises, lease stays sticky 'unknown')
        order_number = erp.create_order(
            environment=environment,
            customer_account=proposal.customer_account,
            customer_reference=proposal.customer_reference,
            delivery_address=expected_address,
            lines=preflight_lines,
        )
        journal.mark_write_returned(order_number)
        stages.append({"stage": "erp_write", "status": f"created:{order_number}"})

        # 4. Mandatory independent read-back verification
        readback = erp.read_order_back(order_number)
        mismatches = _verify_readback(
            proposal=proposal,
            expected_address=expected_address,
            readback=readback,
        )
        if mismatches:
            journal.record_event("readback_mismatch", "; ".join(mismatches))
            lease.mark_safe_terminal("held_after_readback")
            stages.append({"stage": "readback_verification", "status": "mismatch"})
            return ExecutionOutcome(
                status="held_after_readback",
                environment=environment,
                erp_order_number=order_number,
                reasons=tuple(mismatches),
                stages=tuple(stages),
                readback_order=readback,
                journal=journal.to_dict(),
            )

        journal.record_event("readback_verified", order_number)
        lease.mark_safe_terminal("verified")
        stages.append({"stage": "readback_verification", "status": "verified"})
        return ExecutionOutcome(
            status="verified",
            environment=environment,
            erp_order_number=order_number,
            stages=tuple(stages),
            readback_order=readback,
            journal=journal.to_dict(),
        )
