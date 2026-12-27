"""Governed human-in-the-loop learning drafts isolated from live rule stores.

Invariants:
- Models may propose candidate mapping rules or notes as **drafts** only; they
  can never promote or approve a rule into active use.
- Secret patterns (API keys, JWTs, PATs) are rejected before persistence.
- Drafts carry an optional ``review_after`` expiry timestamp so stale notes
  stop being recalled automatically.
- Every creation, review, rejection, and adoption is appended to an audit log.
"""
from __future__ import annotations

import json
import re
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from verifiable_order_agent.security.state_seal import StateSealer
from verifiable_order_agent.storage.json_state import read_json_state, write_json_state

ALLOWED_SCOPES: frozenset[str] = frozenset({"customer", "product", "order", "general"})
ALLOWED_STATUSES: frozenset[str] = frozenset(
    {"draft", "reviewed", "adopted", "rejected", "disputed"}
)
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"xai-[A-Za-z0-9_-]{16,}"),
    re.compile(r"eyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
)


class LearningDraftError(ValueError):
    """Raised when a learning draft violates safety or workflow rules."""


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _contains_secret(text: str) -> bool:
    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)


def is_draft_current(item: dict[str, Any], *, now: datetime | None = None) -> bool:
    """Return True if a draft is reviewed/adopted and not past its expiry boundary."""
    if item.get("status") not in ("reviewed", "adopted"):
        return False
    expiry_raw = str(item.get("review_after") or "").strip()
    if not expiry_raw:
        return True
    try:
        expiry = datetime.fromisoformat(expiry_raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    current = _utc_now() if now is None else now
    return expiry.tzinfo is not None and expiry > current


class LearningDraftStore:
    """Stores reviewable learning drafts and an append-only JSONL audit log."""

    def __init__(self, store_path: Path, *, sealer: StateSealer | None = None) -> None:
        self.store_path = store_path
        self.audit_path = store_path.with_suffix(".audit.jsonl")
        self.sealer = sealer

    def _load(self) -> list[dict[str, Any]]:
        raw = read_json_state(self.store_path, label="learning drafts", sealer=self.sealer)
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise LearningDraftError("Learning drafts store must be a JSON array.")
        return [dict(item) for item in raw if isinstance(item, dict)]

    def _save(self, items: list[dict[str, Any]]) -> None:
        write_json_state(self.store_path, items, label="learning drafts", sealer=self.sealer)

    def _audit(self, event: str, draft_id: str, actor: str, detail: dict[str, Any]) -> None:
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "at": _utc_now().isoformat().replace("+00:00", "Z"),
            "event": event,
            "draft_id": draft_id,
            "actor": actor,
            "detail": detail,
        }
        with open(self.audit_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")

    def list_drafts(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        items = self._load()
        if active_only:
            return [item for item in items if is_draft_current(item)]
        return items

    def propose_draft(
        self,
        *,
        scope: str,
        customer_account: str,
        source_phrase: str,
        mapped_stock_code: str,
        rationale: str,
        proposed_by: str,
        review_after: str = "",
    ) -> dict[str, Any]:
        if scope not in ALLOWED_SCOPES:
            raise LearningDraftError(f"Unsupported scope '{scope}'.")
        combined = f"{source_phrase}\n{mapped_stock_code}\n{rationale}"
        if _contains_secret(combined):
            raise LearningDraftError(
                "Refusing to persist learning draft containing a secret/token pattern."
            )
        if not source_phrase.strip() or not mapped_stock_code.strip():
            raise LearningDraftError("Both source_phrase and mapped_stock_code are required.")

        draft = {
            "draft_id": f"ld-{secrets.token_hex(5)}",
            "scope": scope,
            "customer_account": customer_account.strip(),
            "source_phrase": source_phrase.strip(),
            "mapped_stock_code": mapped_stock_code.strip().upper(),
            "rationale": rationale.strip(),
            "status": "draft",
            "proposed_by": proposed_by.strip() or "agent",
            "review_after": review_after.strip(),
            "created_at": _utc_now().isoformat().replace("+00:00", "Z"),
        }
        items = self._load()
        items.append(draft)
        self._save(items)
        self._audit("propose_draft", draft["draft_id"], draft["proposed_by"], {"scope": scope})
        return draft

    def transition(self, draft_id: str, *, new_status: str, operator: str) -> dict[str, Any]:
        if new_status not in ALLOWED_STATUSES or new_status == "draft":
            raise LearningDraftError(f"Invalid review transition to '{new_status}'.")
        if operator.strip().lower() in ("", "agent", "model", "llm"):
            raise LearningDraftError("Only a human operator may review or adopt a learning draft.")

        items = self._load()
        for item in items:
            if item.get("draft_id") == draft_id:
                item["status"] = new_status
                item["reviewed_by"] = operator.strip()
                item["reviewed_at"] = _utc_now().isoformat().replace("+00:00", "Z")
                self._save(items)
                self._audit("transition", draft_id, operator.strip(), {"status": new_status})
                return item
        raise LearningDraftError(f"Learning draft '{draft_id}' not found.")
