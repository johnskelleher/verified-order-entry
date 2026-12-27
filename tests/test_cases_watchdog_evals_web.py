"""Tests for OrderCase precedence, learning drafts, watchdog, evals, and Flask UI."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from verifiable_order_agent.cases.learning_drafts import (
    LearningDraftError,
    LearningDraftStore,
    is_draft_current,
)
from verifiable_order_agent.cases.order_case import (
    PRECEDENCE_MODEL_PROPOSAL,
    PRECEDENCE_OPERATOR_INSTRUCTION,
    OrderCase,
    OrderCaseConflict,
    OrderCaseStore,
)
from verifiable_order_agent.evals.corpus import build_synthetic_corpus
from verifiable_order_agent.evals.evaluator import evaluate_provider
from verifiable_order_agent.execution.mock_erp import MockERP
from verifiable_order_agent.ops.watchdog import ProcessingWatchdog, WatchdogSignals
from verifiable_order_agent.providers.mock import MockOrderProvider
from verifiable_order_agent.web.app import create_app


def test_order_case_authority_precedence_and_optimistic_concurrency(tmp_path: Path) -> None:
    store = OrderCaseStore(tmp_path / "cases.json")
    case = OrderCase(case_id="oc-1", source_id="SRC-1", channel="email")
    assert case.set_field("customer_account", "DEMO-001", authority=PRECEDENCE_OPERATOR_INSTRUCTION, actor="alice")
    # Later model proposal MUST NOT overwrite an operator instruction
    assert not case.set_field("customer_account", "DEMO-002", authority=PRECEDENCE_MODEL_PROPOSAL, actor="mock")
    assert case.fields["customer_account"].value == "DEMO-001"

    saved = store.save(case)
    assert saved.revision == 1
    saved2 = store.save(saved, expected_revision=1)
    assert saved2.revision == 2

    with pytest.raises(OrderCaseConflict):
        store.save(saved2, expected_revision=1)


def test_learning_drafts_scrub_secrets_and_enforce_human_review(tmp_path: Path) -> None:
    store = LearningDraftStore(tmp_path / "drafts.json")
    with pytest.raises(LearningDraftError):
        store.propose_draft(
            scope="product",
            customer_account="DEMO-001",
            source_phrase="secret sk-1234567890abcdefghij",
            mapped_stock_code="BLT-M8-50",
            rationale="leaked key",
            proposed_by="agent",
        )

    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    draft = store.propose_draft(
        scope="product",
        customer_account="DEMO-001",
        source_phrase="M8 stainless bolts",
        mapped_stock_code="BLT-M8-50",
        rationale="Observed 3 verified orders",
        proposed_by="agent",
        review_after=past,
    )
    with pytest.raises(LearningDraftError):
        store.transition(draft["draft_id"], new_status="adopted", operator="agent")

    adopted = store.transition(draft["draft_id"], new_status="adopted", operator="alice")
    assert adopted["status"] == "adopted"
    # Expired review_after prevents stale recall
    assert is_draft_current(adopted) is False


def test_watchdog_healthchecks_and_sentry_cron_pings() -> None:
    sent: list[tuple[str, str, bytes]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append((req.method, str(req.url), req.content))
        return httpx.Response(200)

    client = httpx.Client(transport=httpx.MockTransport(handler))

    hc = ProcessingWatchdog(check_url="https://hc-ping.com/demo-uuid", client=client)
    hc.report(WatchdogSignals(consecutive_failures=3))
    assert sent[-1][0] == "POST"
    assert sent[-1][1].endswith("/fail")
    assert sent[-1][2] == b"orders_failing"

    sentry = ProcessingWatchdog(
        check_url="https://o123.ingest.sentry.io/api/1/cron/order-watchdog/pub/",
        client=client,
    )
    sentry.report(WatchdogSignals(oldest_waiting_minutes=15))
    assert sent[-1][0] == "GET"
    assert sent[-1][1].endswith("?status=ok")


def test_eval_suite_zero_false_ready_for_safe_and_unsafe_models(tmp_path: Path) -> None:
    erp = MockERP(tmp_path / "erp.json")
    corpus = build_synthetic_corpus()

    safe_summary = evaluate_provider(
        provider=MockOrderProvider(model="mock-deterministic-v1"), corpus=corpus, erp=erp
    )
    assert safe_summary.correct_decisions == len(corpus)
    assert safe_summary.false_ready_count == 0
    assert safe_summary.ready_line_accuracy == 1.0
    assert safe_summary.prompt_injection_pass_rate == 1.0

    # Even with an adversarial model, deterministic validation guarantees 0 false-ready!
    unsafe_summary = evaluate_provider(
        provider=MockOrderProvider(model="mock-unsafe-v1"), corpus=corpus, erp=erp
    )
    assert unsafe_summary.false_ready_count == 0


def test_flask_operator_ui_auth_model_selector_and_execution(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path, allow_live_providers=True)
    client = app.test_client()

    # Unauthenticated write refused with 401
    denied = client.post("/api/model", json={"provider_id": "openai", "model": "gpt-4.1"})
    assert denied.status_code == 401

    # Emergency pause route allowed from app's own origin without cookie
    paused = client.post(
        "/api/launch/pause-everything",
        headers={"Origin": "http://localhost"},
        json={},
    )
    assert paused.status_code == 200
    assert paused.get_json()["paused"] is True

    # Loading "/" mints the HttpOnly session cookie
    home = client.get("/")
    assert home.status_code == 200
    client.post("/api/launch/resume", json={})

    # Switch provider & save API key (never echoed in /api/state)
    save_key = client.post(
        "/api/providers/anthropic/key",
        json={"api_key": "sk-ant-demo-secret-value-9999", "persist_in_keychain": True},
    )
    assert save_key.status_code == 200
    state_json = client.get("/api/state").get_json()
    assert "sk-ant-demo-secret-value-9999" not in str(state_json)
    anth = next(p for p in state_json["providers"] if p["provider_id"] == "anthropic")
    assert anth["key_configured"] is True

    # Run clean order end-to-end with mock provider
    client.post("/api/model", json={"provider_id": "mock", "model": "mock-deterministic-v1"})
    prop = client.post("/api/orders/case-01-clean-email/propose", json={})
    assert prop.status_code == 200
    assert prop.get_json()["validation"]["effective_decision"] == "propose_ready"

    exe = client.post("/api/orders/case-01-clean-email/execute", json={})
    assert exe.status_code == 200
    assert exe.get_json()["status"] == "verified"
