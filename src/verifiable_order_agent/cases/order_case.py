"""Split-authority OrderCase projection with optimistic concurrency and inert action cards.

Authority boundaries:
- ``OrderCase`` owns the durable operator-facing view of an order, its field
  precedence, revision history, inert action cards, and execution history.
- It is NEVER a second validator and can never authorize a write on its own.
- Precedence hierarchy:
  ``operator_instruction > deterministic_fact > model_proposal > source_extraction > unknown``
  Confirmed operator instructions outrank subsequent model proposals so re-running
  an LLM never silently clobbers a human correction.
"""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from verifiable_order_agent.security.state_seal import StateSealer
from verifiable_order_agent.storage.json_state import read_json_state, write_json_state

PRECEDENCE_OPERATOR_INSTRUCTION = "operator_instruction"
PRECEDENCE_DETERMINISTIC_FACT = "deterministic_fact"
PRECEDENCE_MODEL_PROPOSAL = "model_proposal"
PRECEDENCE_SOURCE_EXTRACTION = "source_extraction"
PRECEDENCE_UNKNOWN = "unknown"

PRECEDENCE_RANK: dict[str, int] = {
    PRECEDENCE_UNKNOWN: 0,
    PRECEDENCE_SOURCE_EXTRACTION: 1,
    PRECEDENCE_MODEL_PROPOSAL: 2,
    PRECEDENCE_DETERMINISTIC_FACT: 3,
    PRECEDENCE_OPERATOR_INSTRUCTION: 4,
}


class OrderCaseError(ValueError):
    """Base error for invalid OrderCase operations."""


class OrderCaseConflict(OrderCaseError):
    """Raised on optimistic-concurrency revision mismatch."""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def case_id_for_source(channel: str, source_id: str) -> str:
    digest = hashlib.sha256(f"{channel.strip().lower()}:{source_id.strip()}".encode()).hexdigest()[:12]
    return f"oc-{digest}"


@dataclass(frozen=True)
class FieldValue:
    value: Any
    authority: str = PRECEDENCE_UNKNOWN
    updated_at: str = field(default_factory=_utc_now)
    updated_by: str = "system"

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "authority": self.authority,
            "updated_at": self.updated_at,
            "updated_by": self.updated_by,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FieldValue:
        return cls(
            value=data.get("value"),
            authority=str(data.get("authority") or PRECEDENCE_UNKNOWN),
            updated_at=str(data.get("updated_at") or _utc_now()),
            updated_by=str(data.get("updated_by") or "system"),
        )


@dataclass(frozen=True)
class InertActionCard:
    """An inert operator-confirmation card proposed by the agent or assistant."""

    card_id: str
    action_type: str
    title: str
    summary: str
    payload: dict[str, Any]
    status: str = "pending"  # pending | confirmed | dismissed
    created_at: str = field(default_factory=_utc_now)
    resolved_at: str = ""
    resolved_by: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "card_id": self.card_id,
            "action_type": self.action_type,
            "title": self.title,
            "summary": self.summary,
            "payload": self.payload,
            "status": self.status,
            "created_at": self.created_at,
            "resolved_at": self.resolved_at,
            "resolved_by": self.resolved_by,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InertActionCard:
        return cls(
            card_id=str(data.get("card_id") or ""),
            action_type=str(data.get("action_type") or ""),
            title=str(data.get("title") or ""),
            summary=str(data.get("summary") or ""),
            payload=dict(data.get("payload") or {}),
            status=str(data.get("status") or "pending"),
            created_at=str(data.get("created_at") or _utc_now()),
            resolved_at=str(data.get("resolved_at") or ""),
            resolved_by=str(data.get("resolved_by") or ""),
        )


@dataclass
class OrderCase:
    case_id: str
    source_id: str
    channel: str
    revision: int = 1
    status: str = "queued"
    fields: dict[str, FieldValue] = field(default_factory=dict)
    action_cards: list[InertActionCard] = field(default_factory=list)
    execution_history: list[dict[str, Any]] = field(default_factory=list)
    updated_at: str = field(default_factory=_utc_now)

    def set_field(
        self,
        name: str,
        value: Any,
        *,
        authority: str,
        actor: str = "system",
    ) -> bool:
        """Apply a field update only if its authority >= the current field's authority."""
        if authority not in PRECEDENCE_RANK:
            raise OrderCaseError(f"Unknown authority '{authority}'.")
        current = self.fields.get(name)
        if current is not None and PRECEDENCE_RANK[authority] < PRECEDENCE_RANK.get(
            current.authority, 0
        ):
            return False
        self.fields[name] = FieldValue(
            value=value, authority=authority, updated_at=_utc_now(), updated_by=actor
        )
        self.updated_at = _utc_now()
        return True

    def add_action_card(
        self, *, action_type: str, title: str, summary: str, payload: dict[str, Any]
    ) -> InertActionCard:
        card = InertActionCard(
            card_id=f"card-{secrets.token_hex(4)}",
            action_type=action_type,
            title=title,
            summary=summary,
            payload=payload,
        )
        self.action_cards.append(card)
        self.updated_at = _utc_now()
        return card

    def resolve_card(self, card_id: str, *, status: str, operator: str) -> InertActionCard:
        if status not in ("confirmed", "dismissed"):
            raise OrderCaseError("Card resolution must be 'confirmed' or 'dismissed'.")
        for idx, card in enumerate(self.action_cards):
            if card.card_id == card_id:
                updated = InertActionCard(
                    card_id=card.card_id,
                    action_type=card.action_type,
                    title=card.title,
                    summary=card.summary,
                    payload=card.payload,
                    status=status,
                    created_at=card.created_at,
                    resolved_at=_utc_now(),
                    resolved_by=operator,
                )
                self.action_cards[idx] = updated
                self.updated_at = _utc_now()
                return updated
        raise OrderCaseError(f"Action card '{card_id}' not found.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "source_id": self.source_id,
            "channel": self.channel,
            "revision": self.revision,
            "status": self.status,
            "fields": {k: v.to_dict() for k, v in self.fields.items()},
            "action_cards": [c.to_dict() for c in self.action_cards],
            "execution_history": list(self.execution_history),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OrderCase:
        raw_fields = data.get("fields") or {}
        fields = {
            str(k): FieldValue.from_dict(v)
            for k, v in raw_fields.items()
            if isinstance(v, dict)
        }
        cards = [
            InertActionCard.from_dict(c)
            for c in (data.get("action_cards") or [])
            if isinstance(c, dict)
        ]
        return cls(
            case_id=str(data.get("case_id") or ""),
            source_id=str(data.get("source_id") or ""),
            channel=str(data.get("channel") or ""),
            revision=int(data.get("revision") or 1),
            status=str(data.get("status") or "queued"),
            fields=fields,
            action_cards=cards,
            execution_history=list(data.get("execution_history") or []),
            updated_at=str(data.get("updated_at") or _utc_now()),
        )


class OrderCaseStore:
    """Durable store enforcing optimistic concurrency on OrderCase updates."""

    def __init__(self, store_path: Path, *, sealer: StateSealer | None = None) -> None:
        self.store_path = store_path
        self.sealer = sealer

    def _load_all(self) -> dict[str, dict[str, Any]]:
        raw = read_json_state(self.store_path, label="order cases", sealer=self.sealer)
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            raise OrderCaseError("Order case store root must be a JSON object.")
        return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}

    def get(self, case_id: str) -> OrderCase | None:
        raw = self._load_all().get(case_id)
        return OrderCase.from_dict(raw) if raw is not None else None

    def list_cases(self) -> list[OrderCase]:
        return [OrderCase.from_dict(v) for v in self._load_all().values()]

    def save(self, case: OrderCase, *, expected_revision: int | None = None) -> OrderCase:
        all_cases = self._load_all()
        existing = all_cases.get(case.case_id)
        if existing is not None:
            stored_rev = int(existing.get("revision") or 1)
            if expected_revision is not None and stored_rev != expected_revision:
                raise OrderCaseConflict(
                    f"OrderCase '{case.case_id}' revision conflict: expected {expected_revision}, "
                    f"stored {stored_rev}."
                )
            case.revision = stored_rev + 1
        all_cases[case.case_id] = case.to_dict()
        write_json_state(self.store_path, all_cases, label="order cases", sealer=self.sealer)
        return case
