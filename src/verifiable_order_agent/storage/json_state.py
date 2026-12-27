"""Fail-closed reads and crash-safe atomic writes for JSON state stores.

Design invariants:
1. Only ``FileNotFoundError`` from the read itself represents an absent store.
   ``Path.exists()`` is deliberately never consulted because permission or
   sharing-violation faults can make an existing file appear absent, causing a
   read-modify-write cycle to overwrite a real ledger with an empty default.
2. Transient OS lock/sharing errors are retried with bounded backoff. If they
   persist, ``StoreReadError`` is raised and nothing is overwritten.
3. Corrupt or unparseable files raise ``StoreReadError`` immediately and are
   left untouched on disk for operator inspection.
4. Writes stream to a sibling temporary file, flush + ``fsync``, and atomically
   ``os.replace`` the target so a crash mid-write cannot leave a torn file.
5. Optional AES-256-GCM sealing via ``StateSealer`` detects out-of-band edits
   and cross-file swaps, failing closed with ``TamperedStoreError``.
"""
from __future__ import annotations

import errno
import json
import os
import secrets
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from verifiable_order_agent.security.state_seal import StateSealer

DEFAULT_READ_RETRY_DELAYS: tuple[float, ...] = (0.05, 0.1, 0.2, 0.4)
DEFAULT_REPLACE_RETRY_DELAYS: tuple[float, ...] = (0.05, 0.1, 0.2)
TRANSIENT_ERRNOS: frozenset[int] = frozenset({errno.EACCES, errno.EAGAIN, errno.EBUSY})
TRANSIENT_WINERRORS: frozenset[int] = frozenset({5, 32, 33})


class StoreReadError(RuntimeError):
    """A state file exists or could not be safely read; it was not overwritten."""


class TamperedStoreError(StoreReadError):
    """A sealed state file failed authentication or was plain under enforce mode."""


def _is_transient_os_error(exc: OSError) -> bool:
    winerr = getattr(exc, "winerror", None)
    if isinstance(winerr, int) and winerr in TRANSIENT_WINERRORS:
        return True
    return exc.errno in TRANSIENT_ERRNOS


def _read_bytes_with_retries(
    path: Path,
    *,
    label: str,
    retry_delays: Sequence[float],
) -> bytes | None:
    attempts = len(retry_delays) + 1
    for attempt in range(attempts):
        try:
            with open(path, "rb") as handle:
                return handle.read()
        except FileNotFoundError:
            return None
        except OSError as exc:
            if _is_transient_os_error(exc) and attempt < len(retry_delays):
                time.sleep(retry_delays[attempt])
                continue
            raise StoreReadError(
                f"Failed to read {label} at {path}: {exc}. Store was left untouched."
            ) from exc
    return None  # pragma: no cover


def read_json_state(
    path: Path,
    *,
    label: str = "state store",
    sealer: StateSealer | None = None,
    retry_delays: Sequence[float] = DEFAULT_READ_RETRY_DELAYS,
) -> Any | None:
    """Read and parse a JSON state file, returning ``None`` only if absent."""
    raw = _read_bytes_with_retries(path, label=label, retry_delays=retry_delays)
    if raw is None:
        return None

    if sealer is not None:
        from verifiable_order_agent.security.state_seal import TamperedStateError

        try:
            raw = sealer.unseal_bytes(raw, filename=path.name)
        except TamperedStateError as exc:
            raise TamperedStoreError(
                f"{label} at {path} failed integrity check: {exc}"
            ) from exc

    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StoreReadError(
            f"{label} at {path} is corrupt or unparseable JSON: {exc}. "
            "Refusing to overwrite with an empty default."
        ) from exc


def write_json_state(
    path: Path,
    payload: Any,
    *,
    label: str = "state store",
    sealer: StateSealer | None = None,
    retry_delays: Sequence[float] = DEFAULT_REPLACE_RETRY_DELAYS,
) -> None:
    """Atomically write a JSON state file via an fsynced sibling temporary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    ).encode("utf-8")

    data_to_write = sealer.seal_bytes(encoded, filename=path.name) if sealer is not None else encoded
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")

    try:
        with os.fdopen(os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
            handle.write(data_to_write)
            handle.flush()
            os.fsync(handle.fileno())

        attempts = len(retry_delays) + 1
        for attempt in range(attempts):
            try:
                os.replace(tmp_path, path)
                return
            except OSError as exc:
                if _is_transient_os_error(exc) and attempt < len(retry_delays):
                    time.sleep(retry_delays[attempt])
                    continue
                raise StoreReadError(
                    f"Failed to atomically replace {label} at {path}: {exc}"
                ) from exc
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
