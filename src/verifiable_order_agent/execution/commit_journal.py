"""Point-of-no-return durable commit journal.

Persists intent to disk *immediately before* triggering an irreversible ERP
write so crash recovery can distinguish "held cleanly before write" from
"write was initiated and outcome is unknown".
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from verifiable_order_agent.storage.json_state import write_json_state


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass
class CommitJournal:
    journal_path: Path
    item_id: str
    environment: str
    customer_account: str
    customer_reference: str
    intent_persisted: bool = False
    erp_order_number: str = ""
    events: list[dict[str, str]] = field(default_factory=list)

    def record_event(self, stage: str, detail: str = "") -> None:
        self.events.append({"at": _utc_now(), "stage": stage, "detail": detail})
        write_json_state(self.journal_path, self.to_dict(), label="commit journal")

    def persist_point_of_no_return(self) -> None:
        self.intent_persisted = True
        self.record_event("point_of_no_return_persisted", "Intent flushed prior to ERP write.")

    def mark_write_returned(self, erp_order_number: str) -> None:
        self.erp_order_number = erp_order_number
        self.record_event("erp_write_returned", erp_order_number)

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "environment": self.environment,
            "customer_account": self.customer_account,
            "customer_reference": self.customer_reference,
            "intent_persisted": self.intent_persisted,
            "erp_order_number": self.erp_order_number,
            "events": list(self.events),
        }
