"""Regression checks for the synthetic, loopback-only presentation."""

from pathlib import Path

import httpx
import pytest

from verifiable_order_agent.evals.corpus import build_extended_corpus
from verifiable_order_agent.execution.mock_erp import SEEDED_EXISTING_ORDERS, SYNTHETIC_CUSTOMERS
from verifiable_order_agent.providers.base import Message, ProviderRequestError
from verifiable_order_agent.providers.registry import ProviderRegistry
from verifiable_order_agent.web.app import create_app


def test_demo_identity_boundaries() -> None:
    for case in build_extended_corpus():
        assert case.source.sender.endswith(".example")
        assert case.expected_customer.startswith("DEMO-")
    for customer in SYNTHETIC_CUSTOMERS:
        assert customer["name"].startswith("Demo Customer ")
        assert customer["default_address"].startswith("DEMO-LOCATION-")
        assert all(email.endswith(".example") for email in customer["emails"])
    for order in SEEDED_EXISTING_ORDERS:
        assert order["delivery_address"].startswith("DEMO-LOCATION-")


def test_offline_console(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORDER_AGENT_PROVIDER", "openai")
    monkeypatch.setenv("ORDER_AGENT_MODEL", "external-model")
    monkeypatch.setenv("OPENAI_API_KEY", "unused-test-marker")
    app = create_app(data_dir=tmp_path)
    client = app.test_client()
    assert client.get("/api/state").status_code == 401
    assert client.get("/", base_url="http://outside.example").status_code == 400
    assert client.get("/", environ_overrides={"REMOTE_ADDR": "192.0.2.1"}).status_code == 403
    page = client.get("/")
    assert b"api-key-input" not in page.data
    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
    response = client.get("/api/state")
    assert response.headers["Cache-Control"] == "no-store"
    assert [p["provider_id"] for p in response.json["providers"]] == ["mock"]
    assert response.json["selected_model"] == "mock-deterministic-v1"
    assert b"unused-test-marker" not in response.data
    assert client.get("/api/state", headers={"Origin": "http://localhost:9999"}).status_code == 403
    for endpoint in (
        "model",
        "providers/openai/key",
        "evals/run",
        "orders/case-01-clean-email/propose",
        "launch/activate-live",
    ):
        assert client.post("/api/" + endpoint, json={"provider_id": "openai"}).status_code == 403
    assert client.post("/api/model", json=["wrong"]).status_code == 400
    assert client.post("/api/model", json={"model": "x" * 40000}).status_code == 413


def test_session_codes_never_travel_in_links(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path)
    client = app.test_client()
    client.get("/")
    result = client.post("/api/operator-session/code", json={}).json
    assert set(result) == {"code"}
    second = app.test_client()
    assert second.post("/operator-session", json=result).status_code == 200
    assert second.get("/api/state").status_code == 200
    assert second.post("/operator-session", json=result).status_code == 403


def test_execution_cannot_change_benchmark_or_reuse_confirmation(tmp_path: Path) -> None:
    client = create_app(data_dir=tmp_path).test_client()
    client.get("/")
    order = "/api/orders/case-01-clean-email"
    assert client.post(order + "/propose", json={}).status_code == 200
    assert client.post(order + "/execute", json={}).json["status"] == "verified"
    assert client.post(order + "/execute", json={}).status_code == 400
    assert client.post("/api/evals/run", json={}).json["correct_decisions"] == 6
    assert client.post("/api/lease/reconcile", json={}).status_code == 409


@pytest.mark.parametrize("target", ["openai", "grok", "gemini", "anthropic"])
def test_provider_error_excludes_response_body(target: str) -> None:
    def rejected(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="private-provider-message")

    with httpx.Client(transport=httpx.MockTransport(rejected)) as client:
        provider = ProviderRegistry(http_client=client, env={}).create_provider(
            target, api_key="placeholder-for-local-test"
        )
        with pytest.raises(ProviderRequestError, match="403") as error:
            provider.complete(
                system_prompt="demo", messages=[Message(role="user", text="test")], tools=[]
            )
        assert "private-provider-message" not in str(error.value)
