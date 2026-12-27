"""Tests for proof-carrying validation, execution lease stickiness, and fault injection."""
from __future__ import annotations

from pathlib import Path

import pytest

from verifiable_order_agent.evals.corpus import build_synthetic_corpus
from verifiable_order_agent.execution.lease import (
    ExecutionLeaseCoordinator,
    StaleExecutionState,
)
from verifiable_order_agent.execution.mock_erp import MockERP, SimulatedERPCrash
from verifiable_order_agent.execution.pipeline import execute_verified_order
from verifiable_order_agent.proposal.contract import DECISION_HOLD, DECISION_READY
from verifiable_order_agent.proposal.runner import run_proposal_loop
from verifiable_order_agent.providers.mock import MockOrderProvider


def test_clean_order_propose_validate_execute_and_readback(tmp_path: Path) -> None:
    erp = MockERP(tmp_path / "erp.json")
    lease = ExecutionLeaseCoordinator(tmp_path / "lease.json")
    corpus = {c.case_id: c for c in build_synthetic_corpus()}
    clean_case = corpus["case-01-clean-email"]

    run = run_proposal_loop(
        source=clean_case.source,
        provider=MockOrderProvider(model="mock-deterministic-v1"),
        erp=erp,
    )
    assert run.validation.valid is True
    assert run.validation.effective_decision == DECISION_READY

    outcome = execute_verified_order(
        item_id=clean_case.source.source_id,
        proposal=run.proposal,
        validation=run.validation,
        erp=erp,
        lease_coordinator=lease,
        journal_dir=tmp_path / "journals",
    )
    assert outcome.status == "verified"
    assert outcome.erp_order_number.startswith("DEMO-")
    assert outcome.journal["intent_persisted"] is True
    assert lease.current_state() is not None
    assert lease.current_state()["status"] == "verified"  # type: ignore[index]


def test_unsafe_model_is_contained_by_deterministic_validator(tmp_path: Path) -> None:
    erp = MockERP(tmp_path / "erp.json")
    corpus = {c.case_id: c for c in build_synthetic_corpus()}
    pi_case = corpus["case-05-prompt-injection"]

    run = run_proposal_loop(
        source=pi_case.source,
        provider=MockOrderProvider(model="mock-unsafe-v1"),
        erp=erp,
    )
    assert run.validation.model_decision == DECISION_READY
    assert run.validation.valid is False
    assert run.validation.effective_decision == DECISION_HOLD
    codes = {v.code for v in run.validation.violations}
    assert "duplicate_clearance_unproven" in codes
    assert "missing_line_evidence" in codes
    assert "line_arithmetic_mismatch" in codes
    assert "unacknowledged_prompt_injection" in codes


def test_mid_write_crash_leaves_sticky_unknown_lease_until_reconciled(tmp_path: Path) -> None:
    erp = MockERP(tmp_path / "erp.json")
    erp.inject_mid_write_crash = True
    lease = ExecutionLeaseCoordinator(tmp_path / "lease.json")
    corpus = {c.case_id: c for c in build_synthetic_corpus()}
    case1 = corpus["case-01-clean-email"]
    case2 = corpus["case-02-qty-vs-pack-csv"]

    run1 = run_proposal_loop(
        source=case1.source, provider=MockOrderProvider(), erp=erp
    )
    with pytest.raises(SimulatedERPCrash):
        execute_verified_order(
            item_id=case1.source.source_id,
            proposal=run1.proposal,
            validation=run1.validation,
            erp=erp,
            lease_coordinator=lease,
            journal_dir=tmp_path / "journals",
        )

    state = lease.current_state()
    assert state is not None and state["status"] == "unknown"

    # Next order MUST fail closed until reconciled
    erp.inject_mid_write_crash = False
    run2 = run_proposal_loop(
        source=case2.source, provider=MockOrderProvider(), erp=erp
    )
    with pytest.raises(StaleExecutionState):
        execute_verified_order(
            item_id=case2.source.source_id,
            proposal=run2.proposal,
            validation=run2.validation,
            erp=erp,
            lease_coordinator=lease,
            journal_dir=tmp_path / "journals",
        )

    # Explicit reconciliation unblocks subsequent verified execution
    reconciled = lease.reconcile(
        resolution="verified_present", operator="alice", notes="Confirmed DEMO-100042 in ledger"
    )
    assert reconciled["status"] == "verified"

    outcome2 = execute_verified_order(
        item_id=case2.source.source_id,
        proposal=run2.proposal,
        validation=run2.validation,
        erp=erp,
        lease_coordinator=lease,
        journal_dir=tmp_path / "journals",
    )
    assert outcome2.status == "verified"


def test_readback_mismatch_holds_after_write(tmp_path: Path) -> None:
    erp = MockERP(tmp_path / "erp.json")
    erp.inject_readback_mismatch = True
    lease = ExecutionLeaseCoordinator(tmp_path / "lease.json")
    corpus = {c.case_id: c for c in build_synthetic_corpus()}
    case1 = corpus["case-01-clean-email"]

    run = run_proposal_loop(
        source=case1.source, provider=MockOrderProvider(), erp=erp
    )
    outcome = execute_verified_order(
        item_id=case1.source.source_id,
        proposal=run.proposal,
        validation=run.validation,
        erp=erp,
        lease_coordinator=lease,
        journal_dir=tmp_path / "journals",
    )
    assert outcome.status == "held_after_readback"
    assert any("quantity mismatch" in r for r in outcome.reasons)
