"""Local synthetic operator demo. Live providers require explicit factory opt-in."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

from flask import Flask, Response, jsonify, make_response, render_template, request

from verifiable_order_agent import __version__
from verifiable_order_agent.cases.learning_drafts import (
    LearningDraftError,
    LearningDraftStore,
)
from verifiable_order_agent.cases.order_case import (
    PRECEDENCE_MODEL_PROPOSAL,
    PRECEDENCE_OPERATOR_INSTRUCTION,
    OrderCase,
    OrderCaseConflict,
    OrderCaseStore,
    case_id_for_source,
)
from verifiable_order_agent.evals.corpus import EvalCase, build_synthetic_corpus
from verifiable_order_agent.evals.evaluator import evaluate_provider
from verifiable_order_agent.execution.lease import (
    ExecutionLeaseCoordinator,
    ExecutionLeaseError,
)
from verifiable_order_agent.execution.mock_erp import MockERP, SimulatedERPCrash
from verifiable_order_agent.execution.pipeline import execute_verified_order
from verifiable_order_agent.ops.watchdog import WatchdogSignals, evaluate_health
from verifiable_order_agent.proposal.contract import DECISION_READY
from verifiable_order_agent.proposal.runner import ProposalRunResult, run_proposal_loop
from verifiable_order_agent.providers.base import ProviderConfigError, ProviderRequestError
from verifiable_order_agent.providers.registry import ProviderRegistry
from verifiable_order_agent.security.api_write_auth import (
    COOKIE_NAME,
    ApiWriteAuth,
    InMemoryKeyring,
    TokenStore,
)
from verifiable_order_agent.security.launch_activation import (
    ActivationError,
    LaunchActivationStore,
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def create_app(
    *,
    data_dir: Path | None = None,
    policy_path: Path | None = None,
    allow_live_providers: bool = False,
    provider_registry: ProviderRegistry | None = None,
    token_backend: Any | None = None,
) -> Flask:
    """Application factory creating a clean, testable Flask operator console."""
    root = _repo_root()
    runtime_dir = data_dir or (root / "runtime_data" / "synthetic-v2")
    runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    effective_policy = policy_path or (root / "config" / "production-policy.json")

    app = Flask(
        __name__,
        template_folder=str(Path(__file__).parent / "templates"),
        static_folder=str(Path(__file__).parent / "static"),
    )

    app.config.update(
        TRUSTED_HOSTS=["localhost", "127.0.0.1", "[::1]"],
        MAX_CONTENT_LENGTH=32 * 1024,
    )

    keyring_backend = token_backend if token_backend is not None else InMemoryKeyring()
    registry = provider_registry or ProviderRegistry(env={})
    token_store = TokenStore(backend=keyring_backend)
    write_auth = ApiWriteAuth(token_store)

    erp = MockERP(runtime_dir / "erp_ledger.json")
    lease_coordinator = ExecutionLeaseCoordinator(runtime_dir / "execution_lease.json")
    case_store = OrderCaseStore(runtime_dir / "order_cases.json")
    learning_store = LearningDraftStore(runtime_dir / "learning_drafts.json")
    activation_store = LaunchActivationStore(
        activation_path=runtime_dir / "launch_activation.json",
        policy_path=effective_policy,
        release_version=__version__,
        expected_company_name="DEMO SUPPLIER 00",
    )

    corpus: dict[str, EvalCase] = {c.case_id: c for c in build_synthetic_corpus()}
    last_proposals: dict[str, ProposalRunResult] = {}
    state: dict[str, Any] = {
        "provider_id": "mock",
        "model": "mock-deterministic-v1",
        "paused": False,
        "consecutive_failures": 0,
    }

    # Ensure every synthetic inbox case has a durable OrderCase projection
    for eval_case in corpus.values():
        cid = case_id_for_source(eval_case.source.channel, eval_case.source.source_id)
        if case_store.get(cid) is None:
            case_store.save(
                OrderCase(
                    case_id=cid,
                    source_id=eval_case.source.source_id,
                    channel=eval_case.source.channel,
                    status="queued",
                )
            )

    app.config["VOA_COMPONENTS"] = {
        "registry": registry,
        "write_auth": write_auth,
        "token_store": token_store,
        "erp": erp,
        "lease_coordinator": lease_coordinator,
        "case_store": case_store,
        "learning_store": learning_store,
        "activation_store": activation_store,
    }

    @app.after_request
    def protect_response(response: Response) -> Response:
        response.headers.update({
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": (
                "default-src 'self'; object-src 'none'; base-uri 'none'; "
                "frame-ancestors 'none'; form-action 'self'"
            ),
        })
        return response

    @app.before_request
    def enforce_local_session() -> Response | None:
        if request.remote_addr not in {"127.0.0.1", "::1"}:
            return make_response(jsonify(error="loopback_only"), 403)
        if request.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"} or (
            request.origin and request.origin != request.host_url.rstrip("/")
        ):
            return make_response(jsonify(error="origin_refused"), 403)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.content_length:
            if not isinstance(request.get_json(silent=True), dict):
                return make_response(jsonify(error="expected_json_object"), 400)
        if request.endpoint in {"index", "static", "redeem_session_code"}:
            return None
        allowed, reason = write_auth.authorize_request(
            method=request.method,
            path=request.path,
            headers=dict(request.headers),
            cookies=request.cookies,
            host=request.host,
        )
        if not allowed:
            return make_response(jsonify({"error": "unauthorized", "detail": reason}), 401)
        if not allow_live_providers:
            if request.endpoint in {"save_provider_key", "delete_provider_key", "activate_live"}:
                return make_response(jsonify(error="offline_demo"), 403)
            if request.endpoint in {"select_model", "propose_order", "run_eval"}:
                body = request.get_json(silent=True) or {}
                if body.get("provider_id", "mock") != "mock" or (
                    body.get("model") and body["model"] not in registry.get_spec("mock").models
                ):
                    return make_response(jsonify(error="offline_demo"), 403)
        return None

    @app.get("/")
    def index() -> Response:
        # Mint an HttpOnly SameSite=Strict operator session cookie on direct local load
        resp = make_response(render_template("index.html", version=__version__, live=allow_live_providers))
        resp.set_cookie(
            COOKIE_NAME,
            write_auth.derive_cookie_value(),
            httponly=True,
            samesite="Strict",
            path="/",
        )
        return resp

    @app.post("/api/operator-session/code")
    def issue_session_code() -> tuple[Response, int]:
        code = write_auth.issue_one_time_code()
        return jsonify({"code": code}), 200

    @app.post("/operator-session")
    def redeem_session_code() -> Response:
        code = str((request.get_json(silent=True) or {}).get("code", ""))
        cookie_val = write_auth.redeem_one_time_code(code)
        if cookie_val is None:
            return make_response(jsonify({"error": "invalid_or_expired_code"}), 403)
        resp = make_response(jsonify({"ok": True, "session_established": True}), 200)
        resp.set_cookie(
            COOKIE_NAME,
            cookie_val,
            httponly=True,
            samesite="Strict",
            path="/",
        )
        return resp

    @app.get("/api/state")
    def get_state() -> Response:
        lease_state = lease_coordinator.current_state()
        watchdog = evaluate_health(
            WatchdogSignals(
                paused_by_fault=bool(state["paused"]),
                consecutive_failures=int(state["consecutive_failures"]),
            )
        )
        inbox = []
        for eval_case in corpus.values():
            cid = case_id_for_source(eval_case.source.channel, eval_case.source.source_id)
            oc = case_store.get(cid)
            inbox.append(
                {
                    "case_id": eval_case.case_id,
                    "order_case_id": cid,
                    "title": eval_case.title,
                    "description": eval_case.description,
                    "sender": eval_case.source.sender,
                    "subject": eval_case.source.subject,
                    "expected_decision": eval_case.expected_decision,
                    "contains_prompt_injection": eval_case.contains_prompt_injection,
                    "status": oc.status if oc else "queued",
                    "revision": oc.revision if oc else 1,
                    "action_cards": [c.to_dict() for c in oc.action_cards] if oc else [],
                }
            )
        return jsonify(
            {
                "version": __version__,
                "selected_provider": state["provider_id"],
                "selected_model": state["model"],
                "providers": registry.list_providers() if allow_live_providers else [
                    registry.get_spec("mock").to_public_dict(key_configured=True)
                ],
                "paused": state["paused"],
                "activation": activation_store.status(),
                "lease": lease_state,
                "fault_injection": {
                    "mid_write_crash": erp.inject_mid_write_crash,
                    "readback_mismatch": erp.inject_readback_mismatch,
                },
                "watchdog": {
                    "healthy": watchdog.healthy,
                    "reason_code": watchdog.reason_code,
                    "detail": watchdog.detail,
                },
                "inbox": inbox,
                "erp_orders": erp.list_orders(),
                "learning_drafts": learning_store.list_drafts(),
            }
        )

    @app.post("/api/model")
    def select_model() -> tuple[Response, int]:
        body = request.get_json(silent=True) or {}
        provider_id = str(body.get("provider_id") or "").strip().lower()
        model = str(body.get("model") or "").strip()
        try:
            spec = registry.get_spec(provider_id)
        except ProviderConfigError as exc:
            return jsonify({"error": str(exc)}), 400
        last_proposals.clear()
        state["provider_id"] = spec.provider_id
        state["model"] = model or spec.default_model
        return jsonify(
            {
                "selected_provider": state["provider_id"],
                "selected_model": state["model"],
                "key_configured": registry.has_api_key(spec.provider_id),
            }
        ), 200

    @app.post("/api/providers/<provider_id>/key")
    def save_provider_key(provider_id: str) -> tuple[Response, int]:
        body = request.get_json(silent=True) or {}
        api_key = str(body.get("api_key") or "")
        try:
            registry.save_api_key(provider_id, api_key, persist_in_keychain=False)
        except ProviderConfigError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"provider_id": provider_id, "key_configured": True}), 200

    @app.delete("/api/providers/<provider_id>/key")
    def delete_provider_key(provider_id: str) -> tuple[Response, int]:
        try:
            registry.delete_api_key(provider_id)
        except ProviderConfigError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"provider_id": provider_id, "key_configured": False}), 200

    @app.post("/api/orders/<case_id>/propose")
    def propose_order(case_id: str) -> tuple[Response, int]:
        eval_case = corpus.get(case_id)
        if eval_case is None:
            return jsonify({"error": f"Unknown order case '{case_id}'."}), 404
        last_proposals.pop(case_id, None)
        body = request.get_json(silent=True) or {}
        provider_id = str(body.get("provider_id") or state["provider_id"])
        model = str(body.get("model") or state["model"])

        try:
            provider = registry.create_provider(provider_id, model=model)
            result = run_proposal_loop(source=eval_case.source, provider=provider, erp=erp)
        except (ProviderConfigError, ProviderRequestError) as exc:
            return jsonify({"error": str(exc)}), 400

        last_proposals[case_id] = result

        cid = case_id_for_source(eval_case.source.channel, eval_case.source.source_id)
        oc = case_store.get(cid)
        if oc is not None:
            rev = oc.revision
            if result.proposal.customer_account:
                oc.set_field(
                    "customer_account",
                    result.proposal.customer_account,
                    authority=PRECEDENCE_MODEL_PROPOSAL,
                    actor=f"{provider.provider_id}:{provider.model}",
                )
            if result.proposal.customer_reference:
                oc.set_field(
                    "customer_reference",
                    result.proposal.customer_reference,
                    authority=PRECEDENCE_MODEL_PROPOSAL,
                    actor=f"{provider.provider_id}:{provider.model}",
                )
            oc.status = (
                "ready_for_confirmation"
                if result.validation.effective_decision == DECISION_READY
                else "held"
            )
            if result.validation.effective_decision == DECISION_READY:
                oc.add_action_card(
                    action_type="execute_order",
                    title=f"Place order {result.proposal.customer_reference}",
                    summary=(
                        f"{result.proposal.customer_account} — {len(result.proposal.lines)} line(s) "
                        "passed deterministic validation."
                    ),
                    payload={"case_id": case_id},
                )
            case_store.save(oc, expected_revision=rev)

        return jsonify(result.to_dict()), 200

    @app.post("/api/orders/<case_id>/execute")
    def execute_order(case_id: str) -> tuple[Response, int]:
        if state["paused"]:
            return jsonify({"error": "Processing is paused. Resume before executing orders."}), 409
        eval_case = corpus.get(case_id)
        if eval_case is None:
            return jsonify({"error": f"Unknown order case '{case_id}'."}), 404

        proposal_result = last_proposals.pop(case_id, None)
        if proposal_result is None:
            return jsonify({"error": "Run proposal & validation first before executing."}), 400

        env = activation_store.environment()
        try:
            outcome = execute_verified_order(
                item_id=eval_case.source.source_id,
                proposal=proposal_result.proposal,
                validation=proposal_result.validation,
                erp=erp,
                lease_coordinator=lease_coordinator,
                journal_dir=runtime_dir / "journals",
                environment=env,
            )
            state["consecutive_failures"] = 0
        except SimulatedERPCrash as exc:
            state["consecutive_failures"] = int(state["consecutive_failures"]) + 1
            state["paused"] = True
            return (
                jsonify(
                    {
                        "status": "unknown",
                        "error": str(exc),
                        "detail": (
                            "Execution lease is now locked in sticky 'unknown' status. "
                            "Inspect ERP ledger and reconcile explicitly before proceeding."
                        ),
                    }
                ),
                500,
            )
        except ExecutionLeaseError as exc:
            return jsonify({"error": "lease_blocked", "detail": str(exc)}), 409

        cid = case_id_for_source(eval_case.source.channel, eval_case.source.source_id)
        oc = case_store.get(cid)
        if oc is not None:
            rev = oc.revision
            oc.status = outcome.status
            oc.execution_history.append(outcome.to_dict())
            case_store.save(oc, expected_revision=rev)

        return jsonify(outcome.to_dict()), 200

    @app.post("/api/orders/<case_id>/override")
    def override_case_field(case_id: str) -> tuple[Response, int]:
        eval_case = corpus.get(case_id)
        if eval_case is None:
            return jsonify({"error": f"Unknown order case '{case_id}'."}), 404
        body = request.get_json(silent=True) or {}
        field_name = str(body.get("field") or "").strip()
        value = body.get("value")
        expected_rev = body.get("expected_revision")
        if not field_name:
            return jsonify({"error": "field is required."}), 400
        cid = case_id_for_source(eval_case.source.channel, eval_case.source.source_id)
        oc = case_store.get(cid)
        if oc is None:
            return jsonify({"error": "OrderCase not found."}), 404
        oc.set_field(
            field_name,
            value,
            authority=PRECEDENCE_OPERATOR_INSTRUCTION,
            actor=str(body.get("operator") or "operator"),
        )
        try:
            saved = case_store.save(
                oc,
                expected_revision=int(expected_rev) if expected_rev is not None else None,
            )
        except OrderCaseConflict as exc:
            return jsonify({"error": "revision_conflict", "detail": str(exc)}), 409
        return jsonify(saved.to_dict()), 200

    @app.post("/api/lease/reconcile")
    def reconcile_lease() -> tuple[Response, int]:
        body = request.get_json(silent=True) or {}
        resolution = str(body.get("resolution") or "")
        prior = lease_coordinator.current_state()
        if not prior or prior.get("status") != "unknown":
            return jsonify(error="no_uncertain_write"), 409
        operator = str(body.get("operator") or "operator")
        notes = str(body.get("notes") or "")
        try:
            updated = lease_coordinator.reconcile(
                resolution=resolution, operator=operator, notes=notes
            )
            state["paused"] = False
            state["consecutive_failures"] = 0
        except (ValueError, ExecutionLeaseError) as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(updated), 200

    @app.post("/api/faults")
    def configure_faults() -> tuple[Response, int]:
        body = request.get_json(silent=True) or {}
        if "mid_write_crash" in body:
            erp.inject_mid_write_crash = bool(body["mid_write_crash"])
        if "readback_mismatch" in body:
            erp.inject_readback_mismatch = bool(body["readback_mismatch"])
        return (
            jsonify(
                {
                    "mid_write_crash": erp.inject_mid_write_crash,
                    "readback_mismatch": erp.inject_readback_mismatch,
                }
            ),
            200,
        )

    @app.post("/api/launch/pause-everything")
    def pause_everything() -> tuple[Response, int]:
        state["paused"] = True
        return jsonify({"paused": True}), 200

    @app.post("/api/launch/resume")
    def resume_processing() -> tuple[Response, int]:
        state["paused"] = False
        return jsonify({"paused": False}), 200

    @app.post("/api/launch/return-to-sandbox")
    def return_to_sandbox() -> tuple[Response, int]:
        return jsonify(activation_store.return_to_sandbox(operator="operator")), 200

    @app.post("/api/launch/activate-live")
    def activate_live() -> tuple[Response, int]:
        body = request.get_json(silent=True) or {}
        try:
            status = activation_store.activate_live(
                typed_company=str(body.get("typed_company") or ""),
                operator=str(body.get("operator") or "operator"),
            )
        except ActivationError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(status), 200

    @app.post("/api/learning/drafts")
    def create_learning_draft() -> tuple[Response, int]:
        body = request.get_json(silent=True) or {}
        try:
            draft = learning_store.propose_draft(
                scope=str(body.get("scope") or "product"),
                customer_account=str(body.get("customer_account") or ""),
                source_phrase=str(body.get("source_phrase") or ""),
                mapped_stock_code=str(body.get("mapped_stock_code") or ""),
                rationale=str(body.get("rationale") or ""),
                proposed_by=str(body.get("proposed_by") or "operator"),
                review_after=str(body.get("review_after") or ""),
            )
        except LearningDraftError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(draft), 201

    @app.post("/api/evals/run")
    def run_eval() -> tuple[Response, int]:
        body = request.get_json(silent=True) or {}
        provider_id = str(body.get("provider_id") or state["provider_id"])
        model = str(body.get("model") or state["model"])
        try:
            provider = registry.create_provider(provider_id, model=model)
            # A previously executed demo order must not become a benchmark duplicate.
            with tempfile.TemporaryDirectory(prefix="order-eval-") as tmp:
                summary = evaluate_provider(
                    provider=provider, corpus=list(corpus.values()), erp=MockERP(Path(tmp) / "erp.json")
                )
        except (ProviderConfigError, ProviderRequestError) as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(summary.to_dict()), 200

    return app


def main() -> None:
    port = int(os.environ.get("PORT", "4173"))
    with tempfile.TemporaryDirectory(prefix="order-demo-") as tmp:
        app = create_app(data_dir=Path(tmp))
        app.run(host="127.0.0.1", port=port, debug=False, load_dotenv=False, threaded=False)


if __name__ == "__main__":
    main()
