"""Two-key live environment activation gate with fail-closed fallback.

Promoting the agent from ``sandbox`` to ``live`` requires two independent keys:
1. **Release key**: a policy file whose SHA-256 digest matches the active
   release and approves live writes (and passes ``ReleaseIntegrityGate`` if
   enforced).
2. **Operator key**: a machine-local activation record written after the
   operator explicitly types the target company name.

Any version upgrade, policy edit, integrity failure, or corrupt activation
file immediately revokes live status and falls back to ``sandbox``.
"""
from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from verifiable_order_agent.security.release_integrity import (
    ReleaseIntegrityGate,
    sha256_file,
)
from verifiable_order_agent.security.state_seal import StateSealer
from verifiable_order_agent.storage.json_state import (
    StoreReadError,
    read_json_state,
    write_json_state,
)

EnvironmentMode = Literal["sandbox", "live"]


class ActivationError(ValueError):
    """Raised when a live activation request is refused."""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


class LaunchActivationStore:
    """Durable, audited two-key activation controller."""

    def __init__(
        self,
        *,
        activation_path: Path,
        policy_path: Path,
        release_version: str,
        expected_company_name: str,
        integrity_gate: ReleaseIntegrityGate | None = None,
        sealer: StateSealer | None = None,
    ) -> None:
        self.activation_path = activation_path
        self.audit_path = activation_path.with_suffix(".audit.jsonl")
        self.policy_path = policy_path
        self.release_version = release_version
        self.expected_company_name = expected_company_name
        self.integrity_gate = integrity_gate
        self.sealer = sealer
        self._lock = threading.Lock()

    def _current_policy(self) -> tuple[dict[str, Any], str]:
        if not self.policy_path.is_file():
            return {"live_writes_approved": False}, ""
        digest = sha256_file(self.policy_path)
        try:
            data = json.loads(self.policy_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"live_writes_approved": False}, ""
        return (data if isinstance(data, dict) else {"live_writes_approved": False}), digest

    def live_release_problem(self) -> str | None:
        if self.integrity_gate is not None:
            lock_reason = self.integrity_gate.live_lock_reason()
            if lock_reason:
                return lock_reason
        policy, digest = self._current_policy()
        if not digest:
            return "Production policy file is missing or unreadable."
        if policy.get("live_writes_approved") is not True:
            return "Production policy does not approve live writes."
        return None

    def status(self) -> dict[str, Any]:
        release_problem = self.live_release_problem()
        _, current_digest = self._current_policy()

        try:
            record = read_json_state(
                self.activation_path, label="launch activation", sealer=self.sealer
            )
        except StoreReadError as exc:
            return {
                "environment": "sandbox",
                "active": False,
                "reason": f"Activation record unreadable (fail-closed to sandbox): {exc}",
                "release_version": self.release_version,
                "policy_digest": current_digest,
            }

        if release_problem is not None:
            return {
                "environment": "sandbox",
                "active": False,
                "reason": release_problem,
                "release_version": self.release_version,
                "policy_digest": current_digest,
            }

        if not isinstance(record, dict) or record.get("environment") != "live":
            return {
                "environment": "sandbox",
                "active": False,
                "reason": "Operator has not activated live mode for this release.",
                "release_version": self.release_version,
                "policy_digest": current_digest,
            }

        if record.get("release_version") != self.release_version:
            return {
                "environment": "sandbox",
                "active": False,
                "reason": "Activation belongs to a different release version.",
                "release_version": self.release_version,
                "policy_digest": current_digest,
            }

        if record.get("policy_digest") != current_digest:
            return {
                "environment": "sandbox",
                "active": False,
                "reason": "Production policy changed after activation; re-activation required.",
                "release_version": self.release_version,
                "policy_digest": current_digest,
            }

        return {
            "environment": "live",
            "active": True,
            "reason": "",
            "activated_at": record.get("activated_at", ""),
            "operator": record.get("operator", ""),
            "release_version": self.release_version,
            "policy_digest": current_digest,
        }

    def environment(self) -> EnvironmentMode:
        return "live" if self.status()["environment"] == "live" else "sandbox"

    def activate_live(self, *, typed_company: str, operator: str) -> dict[str, Any]:
        with self._lock:
            problem = self.live_release_problem()
            if problem is not None:
                raise ActivationError(f"Cannot activate live mode: {problem}")
            if typed_company.strip().casefold() != self.expected_company_name.strip().casefold():
                raise ActivationError(
                    f"Typed confirmation must match '{self.expected_company_name}'."
                )
            _, digest = self._current_policy()
            record = {
                "schema": 1,
                "environment": "live",
                "release_version": self.release_version,
                "policy_digest": digest,
                "operator": operator.strip() or "operator",
                "typed_company": typed_company.strip(),
                "activated_at": _utc_now(),
            }
            write_json_state(
                self.activation_path, record, label="launch activation", sealer=self.sealer
            )
            self._append_audit({"event": "activate_live", **record})
            return self.status()

    def return_to_sandbox(self, *, operator: str, reason: str = "operator_requested") -> dict[str, Any]:
        with self._lock:
            record = {
                "schema": 1,
                "environment": "sandbox",
                "release_version": self.release_version,
                "operator": operator.strip() or "operator",
                "revoked_at": _utc_now(),
                "reason": reason,
            }
            write_json_state(
                self.activation_path, record, label="launch activation", sealer=self.sealer
            )
            self._append_audit({"event": "return_to_sandbox", **record})
            return self.status()

    def _append_audit(self, entry: dict[str, Any]) -> None:
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.audit_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
