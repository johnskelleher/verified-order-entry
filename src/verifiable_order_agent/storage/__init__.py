"""Fail-closed atomic persistence primitives."""
from __future__ import annotations

from verifiable_order_agent.storage.json_state import (
    StoreReadError,
    TamperedStoreError,
    read_json_state,
    write_json_state,
)

__all__ = [
    "StoreReadError",
    "TamperedStoreError",
    "read_json_state",
    "write_json_state",
]
