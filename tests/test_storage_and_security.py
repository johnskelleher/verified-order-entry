"""Tests for fail-closed JSON storage and defense-in-depth security controls."""
from __future__ import annotations

import json
import secrets
from pathlib import Path

import pytest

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
from verifiable_order_agent.security.release_integrity import (
    ReleaseIntegrityGate,
    generate_signing_keypair,
    sign_release_manifest,
    verify_release_manifest,
)
from verifiable_order_agent.security.state_seal import StateSealer, TamperedStateError
from verifiable_order_agent.storage.json_state import (
    StoreReadError,
    TamperedStoreError,
    read_json_state,
    write_json_state,
)


def test_json_state_fail_closed_on_corrupt_file(tmp_path: Path) -> None:
    target = tmp_path / "ledger.json"
    assert read_json_state(target) is None

    target.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(StoreReadError):
        read_json_state(target, label="ledger")
    # File must be preserved untouched for inspection
    assert target.read_text(encoding="utf-8") == "{corrupt json"


def test_state_seal_aes_gcm_tamper_and_cross_file_swap(tmp_path: Path) -> None:
    root_key = secrets.token_bytes(32)
    sealer = StateSealer(mode="enforce", root_key=root_key)
    ledger_path = tmp_path / "ledger.json"
    cache_path = tmp_path / "cache.json"

    write_json_state(ledger_path, {"orders": [1, 2, 3]}, sealer=sealer)
    assert StateSealer.is_sealed(ledger_path.read_bytes())
    assert read_json_state(ledger_path, sealer=sealer) == {"orders": [1, 2, 3]}

    # 1. Cross-file swap attack: copying sealed ledger.json onto cache.json must fail AAD check
    cache_path.write_bytes(ledger_path.read_bytes())
    with pytest.raises(TamperedStoreError):
        read_json_state(cache_path, sealer=sealer)

    # 2. Single-byte ciphertext tamper must fail GCM tag check
    raw = bytearray(ledger_path.read_bytes())
    raw[-1] ^= 0x01
    ledger_path.write_bytes(bytes(raw))
    with pytest.raises(TamperedStoreError):
        read_json_state(ledger_path, sealer=sealer)

    # 3. Plaintext file refused under enforce mode
    plain_path = tmp_path / "plain.json"
    plain_path.write_text('{"ok": true}', encoding="utf-8")
    with pytest.raises(TamperedStateError):
        sealer.unseal_bytes(plain_path.read_bytes(), filename=plain_path.name)


def test_release_integrity_ed25519_and_planted_python_detection(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "config").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('hello')\n", encoding="utf-8")
    (tmp_path / "config" / "production-policy.json").write_text(
        '{"live_writes_approved": true}\n', encoding="utf-8"
    )

    key_id, priv_b64, pub_b64 = generate_signing_keypair()
    manifest = sign_release_manifest(
        tmp_path, version="0.1.0", key_id=key_id, private_key_b64=priv_b64
    )
    trusted = {key_id: pub_b64}

    ok_report = verify_release_manifest(
        tmp_path, manifest_data=manifest, expected_version="0.1.0", trusted_public_keys=trusted
    )
    assert ok_report.ok is True
    assert ok_report.checked_files == 2

    # Plant an unmanifested .py file (shadow-import hijacking attempt)
    planted = tmp_path / "src" / "json.py"
    planted.write_text("# hijacked\n", encoding="utf-8")
    planted_report = verify_release_manifest(
        tmp_path, manifest_data=manifest, expected_version="0.1.0", trusted_public_keys=trusted
    )
    assert planted_report.ok is False
    assert "src/json.py" in planted_report.planted_python
    planted.unlink()

    # Modify a tracked file
    (tmp_path / "src" / "main.py").write_text("print('tampered')\n", encoding="utf-8")
    tampered_report = verify_release_manifest(
        tmp_path, manifest_data=manifest, expected_version="0.1.0", trusted_public_keys=trusted
    )
    assert tampered_report.ok is False
    assert "src/main.py" in tampered_report.modified


def test_api_write_auth_bearer_cookie_origin_and_safe_routes() -> None:
    store = TokenStore(backend=InMemoryKeyring())
    auth = ApiWriteAuth(store)
    token = store.get_or_create()

    # Reads require a session
    assert not auth.authorize_request(
        method="GET", path="/api/state", headers={}, cookies={}, host="127.0.0.1:4173"
    )[0]

    # Unauthenticated write refused
    assert not auth.authorize_request(
        method="POST", path="/api/model", headers={}, cookies={}, host="127.0.0.1:4173"
    )[0]

    # Bearer token allowed
    assert auth.authorize_request(
        method="POST",
        path="/api/model",
        headers={"Authorization": f"Bearer {token}"},
        cookies={},
        host="127.0.0.1:4173",
    )[0]

    # One-time code redeems once and rejects replay
    code = auth.issue_one_time_code(now=100.0)
    cookie = auth.redeem_one_time_code(code, now=120.0)
    assert cookie is not None
    assert auth.redeem_one_time_code(code, now=121.0) is None

    # Same-origin cookie allowed; cross-origin cookie refused
    assert auth.authorize_request(
        method="POST",
        path="/api/model",
        headers={"Origin": "http://127.0.0.1:4173"},
        cookies={COOKIE_NAME: cookie},
        host="127.0.0.1:4173",
    )[0]
    assert not auth.authorize_request(
        method="POST",
        path="/api/model",
        headers={"Origin": "http://evil.example:9999"},
        cookies={COOKIE_NAME: cookie},
        host="127.0.0.1:4173",
    )[0]

    # Emergency pause route allowed from own origin without cookie
    assert auth.authorize_request(
        method="POST",
        path="/api/launch/pause-everything",
        headers={"Origin": "http://127.0.0.1:4173"},
        cookies={},
        host="127.0.0.1:4173",
    )[0]


def test_two_key_launch_activation_revokes_on_policy_edit(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "config").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    policy_path = tmp_path / "config" / "production-policy.json"
    policy_path.write_text(json.dumps({"live_writes_approved": True}), encoding="utf-8")

    key_id, priv_b64, pub_b64 = generate_signing_keypair()
    manifest = sign_release_manifest(
        tmp_path, version="0.1.0", key_id=key_id, private_key_b64=priv_b64
    )
    (tmp_path / "release-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    gate = ReleaseIntegrityGate(
        app_root=tmp_path,
        expected_version="0.1.0",
        trusted_public_keys={key_id: pub_b64},
        enforced=True,
    )
    store = LaunchActivationStore(
        activation_path=tmp_path / "activation.json",
        policy_path=policy_path,
        release_version="0.1.0",
        expected_company_name="DEMO SUPPLIER 00",
        integrity_gate=gate,
    )

    assert store.environment() == "sandbox"
    with pytest.raises(ActivationError):
        store.activate_live(typed_company="Wrong Company", operator="alice")

    activated = store.activate_live(typed_company="DEMO SUPPLIER 00", operator="alice")
    assert activated["environment"] == "live"
    assert store.environment() == "live"

    # Editing policy after activation immediately forces fail-closed sandbox
    policy_path.write_text(
        json.dumps({"live_writes_approved": True, "edited": True}), encoding="utf-8"
    )
    assert store.environment() == "sandbox"
