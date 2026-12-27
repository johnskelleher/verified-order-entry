"""Fail-closed cross-process single-writer execution lease.

Design invariants:
1. Only one writer at a time may enter the ERP execution surface (enforced by a
   non-blocking OS file lock + value-free durable state file).
2. A persisted ``unknown`` outcome (for example, a process crash or network
   timeout after the point-of-no-return commit) is **sticky**: exception
   handlers and later acquisitions never clear it silently.
3. Subsequent execution attempts fail closed with ``StaleExecutionState`` until
   an explicit higher-level ``reconcile(...)`` action records whether the prior
   order is ``verified_present`` or ``verified_absent``.
"""
from __future__ import annotations

import os
import re
import secrets
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from verifiable_order_agent.security.state_seal import StateSealer
from verifiable_order_agent.storage.json_state import (
    StoreReadError,
    read_json_state,
    write_json_state,
)

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,119}$")
SAFE_TERMINAL_OUTCOMES: frozenset[str] = frozenset(
    {"verified", "held_before_write", "held_after_readback"}
)
RECONCILIATION_STATES: frozenset[str] = frozenset(
    {"verified_present", "verified_absent", "retained_hold"}
)


class ExecutionLeaseError(RuntimeError):
    """Base exception for an unavailable or unsafe execution lease."""


class ExecutionBusy(ExecutionLeaseError):
    """Another process currently holds the OS execution lock."""


class StaleExecutionState(ExecutionLeaseError):
    """A previous execution left an unreconciled ``unknown`` or ``active`` state."""


class ExecutionStateInvalid(ExecutionLeaseError):
    """The durable lease state file is corrupt or unreadable."""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _validate_safe_id(value: str, label: str) -> str:
    clean = value.strip()
    if not _SAFE_ID.fullmatch(clean):
        raise ValueError(f"{label} must be a compact identifier without customer data.")
    return clean


def _try_lock_file(handle: IO[bytes]) -> bool:
    if sys.platform == "win32":  # pragma: no cover - Windows only
        import msvcrt

        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _unlock_file(handle: IO[bytes]) -> None:
    if sys.platform == "win32":  # pragma: no cover - Windows only
        import msvcrt

        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    import fcntl

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


@dataclass
class ActiveLease:
    """Handle yielded while the single-writer execution lease is held."""

    lease_id: str
    item_id: str
    _coordinator: ExecutionLeaseCoordinator
    _terminal_outcome: str | None = None

    def mark_safe_terminal(self, outcome: str) -> None:
        if outcome not in SAFE_TERMINAL_OUTCOMES:
            raise ValueError(f"Outcome '{outcome}' is not a safe terminal state.")
        self._terminal_outcome = outcome

    def mark_unknown(self) -> None:
        self._terminal_outcome = "unknown"


class ExecutionLeaseCoordinator:
    """Coordinates exclusive ERP write access with sticky unknown-outcome protection."""

    def __init__(self, state_path: Path, *, sealer: StateSealer | None = None) -> None:
        self.state_path = state_path
        self.lock_path = state_path.with_suffix(".lock")
        self.sealer = sealer

    def current_state(self) -> dict[str, Any] | None:
        try:
            raw = read_json_state(self.state_path, label="execution lease", sealer=self.sealer)
        except StoreReadError as exc:
            raise ExecutionStateInvalid(str(exc)) from exc
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise ExecutionStateInvalid("Execution lease state must be a JSON object.")
        return raw

    @contextmanager
    def acquire(self, *, item_id: str, environment: str = "sandbox") -> Iterator[ActiveLease]:
        safe_item = _validate_safe_id(item_id, "item_id")
        safe_env = _validate_safe_id(environment, "environment")
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)

        with open(self.lock_path, "a+b") as lock_handle:
            if not _try_lock_file(lock_handle):
                raise ExecutionBusy("Another process currently owns the execution lease.")
            try:
                prior = self.current_state()
                if prior is not None and prior.get("status") in ("active", "unknown"):
                    raise StaleExecutionState(
                        f"Execution blocked: prior run '{prior.get('lease_id')}' for item "
                        f"'{prior.get('item_id')}' ended in status '{prior.get('status')}'. "
                        "Explicit reconciliation is required before any further writes."
                    )

                lease_id = f"lease-{secrets.token_hex(6)}"
                active_record = {
                    "schema_version": 1,
                    "lease_id": lease_id,
                    "item_id": safe_item,
                    "environment": safe_env,
                    "status": "active",
                    "pid": os.getpid(),
                    "started_at": _utc_now(),
                    "updated_at": _utc_now(),
                }
                write_json_state(
                    self.state_path, active_record, label="execution lease", sealer=self.sealer
                )
                lease = ActiveLease(lease_id=lease_id, item_id=safe_item, _coordinator=self)

                try:
                    yield lease
                except BaseException:
                    # Never silently clear an interrupted run: persist sticky unknown.
                    outcome = (
                        lease._terminal_outcome
                        if lease._terminal_outcome in SAFE_TERMINAL_OUTCOMES
                        else "unknown"
                    )
                    self._persist_final(active_record, outcome)
                    raise
                else:
                    outcome = (
                        lease._terminal_outcome
                        if lease._terminal_outcome in SAFE_TERMINAL_OUTCOMES
                        else "unknown"
                    )
                    self._persist_final(active_record, outcome)
            finally:
                _unlock_file(lock_handle)

    def _persist_final(self, record: dict[str, Any], outcome: str) -> None:
        updated = {
            **record,
            "status": outcome,
            "updated_at": _utc_now(),
        }
        write_json_state(self.state_path, updated, label="execution lease", sealer=self.sealer)

    def reconcile(
        self, *, resolution: str, operator: str, notes: str = ""
    ) -> dict[str, Any]:
        """Explicitly reconcile a sticky ``unknown`` or ``active`` lease state."""
        if resolution not in RECONCILIATION_STATES:
            raise ValueError(f"Unsupported reconciliation state '{resolution}'.")
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a+b") as lock_handle:
            if not _try_lock_file(lock_handle):
                raise ExecutionBusy("Cannot reconcile while another process holds the lease.")
            try:
                prior = self.current_state()
                if prior is None:
                    raise ExecutionStateInvalid("No execution lease state exists to reconcile.")
                if resolution == "retained_hold":
                    new_status = "unknown"
                elif resolution == "verified_present":
                    new_status = "verified"
                else:
                    new_status = "held_before_write"
                updated = {
                    **prior,
                    "status": new_status,
                    "reconciled_at": _utc_now(),
                    "reconciled_by": operator.strip() or "operator",
                    "reconciliation_resolution": resolution,
                    "reconciliation_notes": notes.strip(),
                    "updated_at": _utc_now(),
                }
                write_json_state(
                    self.state_path, updated, label="execution lease", sealer=self.sealer
                )
                return updated
            finally:
                _unlock_file(lock_handle)
