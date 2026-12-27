"""Simulated Legacy ERP (DEMO SUPPLIER 00) with fault injection.

Provides a completely fictional, cross-platform ERP backend supporting:
- Read-only customer directory, product catalog, and duplicate checks
- Deterministic order creation and independent post-write read-back
- Configurable fault injection (mid-write crash, read-back line mismatch)
  to prove fail-closed lease stickiness and verification gates
"""
from __future__ import annotations

import threading
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from verifiable_order_agent.security.state_seal import StateSealer
from verifiable_order_agent.storage.json_state import read_json_state, write_json_state

SYNTHETIC_CUSTOMERS: tuple[dict[str, Any], ...] = (
    {
        "account": "DEMO-001",
        "name": "Demo Customer 01",
        "emails": ["purchasing@buyer01.example", "orders@buyer01.example"],
        "default_address": "DEMO-LOCATION-01",
        "status": "active",
    },
    {
        "account": "DEMO-002",
        "name": "Demo Customer 02",
        "emails": ["buyers@buyer02.example"],
        "default_address": "DEMO-LOCATION-02",
        "status": "active",
    },
    {
        "account": "DEMO-003",
        "name": "Demo Customer 03",
        "emails": ["stock@buyer03.example"],
        "default_address": "DEMO-LOCATION-03",
        "status": "active",
    },
)

SYNTHETIC_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "stock_code": "BLT-M8-50",
        "description": "M8 x 50mm Stainless Hex Bolt (Box of 100)",
        "unit_price": 14.50,
        "free_stock": 240,
        "pack_size": 100,
    },
    {
        "stock_code": "WSH-M8-ZP",
        "description": "M8 Zinc Plated Flat Washer (Box of 200)",
        "unit_price": 6.20,
        "free_stock": 500,
        "pack_size": 200,
    },
    {
        "stock_code": "NUT-M8-NYL",
        "description": "M8 Nyloc Lock Nut Stainless (Box of 100)",
        "unit_price": 9.80,
        "free_stock": 180,
        "pack_size": 100,
    },
    {
        "stock_code": "GLV-NIT-L",
        "description": "Heavy Duty Nitrile Work Gloves - Large (Pack of 12)",
        "unit_price": 18.00,
        "free_stock": 95,
        "pack_size": 12,
    },
    {
        "stock_code": "GLV-NIT-M",
        "description": "Heavy Duty Nitrile Work Gloves - Medium (Pack of 12)",
        "unit_price": 18.00,
        "free_stock": 75,
        "pack_size": 12,
    },
    {
        "stock_code": "BRK-STL-90",
        "description": "90-Degree Galvanised Steel Corner Bracket (Pack of 10)",
        "unit_price": 22.40,
        "free_stock": 130,
        "pack_size": 10,
    },
    {
        "stock_code": "ANC-M10-80",
        "description": "M10 x 80mm Throughbolt Concrete Anchor (Box of 50)",
        "unit_price": 31.00,
        "free_stock": 60,
        "pack_size": 50,
    },
    {
        "stock_code": "TAPE-PTFE-12",
        "description": "PTFE Thread Seal Tape 12mm x 12m (Pack of 10)",
        "unit_price": 7.50,
        "free_stock": 310,
        "pack_size": 10,
    },
)

SEEDED_EXISTING_ORDERS: tuple[dict[str, Any], ...] = (
    {
        "erp_order_number": "DEMO-100041",
        "environment": "sandbox",
        "customer_account": "DEMO-001",
        "customer_reference": "PO-2026-8801",
        "delivery_address": "DEMO-LOCATION-01",
        "lines": [
            {
                "stock_code": "BLT-M8-50",
                "quantity": 5,
                "unit_price": 14.50,
                "line_total": 72.50,
            }
        ],
        "order_total": 72.50,
        "created_at": "2026-12-20T09:15:00Z",
    },
)


class SimulatedERPCrash(RuntimeError):
    """Injected fault simulating a transport/desktop crash after write commit."""


class MockERP:
    """Thread-safe simulated ERP backed by fail-closed JSON persistence."""

    def __init__(self, ledger_path: Path, *, sealer: StateSealer | None = None) -> None:
        self.ledger_path = ledger_path
        self.sealer = sealer
        self._lock = threading.Lock()
        self.inject_mid_write_crash: bool = False
        self.inject_readback_mismatch: bool = False
        self._ensure_seeded()

    def _ensure_seeded(self) -> None:
        with self._lock:
            existing = read_json_state(self.ledger_path, label="ERP ledger", sealer=self.sealer)
            if existing is None:
                write_json_state(
                    self.ledger_path,
                    {"next_sequence": 100042, "orders": list(SEEDED_EXISTING_ORDERS)},
                    label="ERP ledger",
                    sealer=self.sealer,
                )

    def _load_locked(self) -> dict[str, Any]:
        data = read_json_state(self.ledger_path, label="ERP ledger", sealer=self.sealer)
        if not isinstance(data, dict):
            return {"next_sequence": 100042, "orders": list(SEEDED_EXISTING_ORDERS)}
        return data

    # ---- Read-only evidence surface ----

    def find_customer(self, query: str) -> list[dict[str, Any]]:
        q = query.strip().lower()
        if not q:
            return []
        matches: list[dict[str, Any]] = []
        for cust in SYNTHETIC_CUSTOMERS:
            account = str(cust["account"]).lower()
            name = str(cust["name"]).lower()
            emails = [str(e).lower() for e in cust["emails"]]
            domain_match = any(
                "@" in q and q.split("@", 1)[1] == em.split("@", 1)[1] for em in emails
            )
            if q == account or q in name or q in emails or domain_match:
                matches.append(dict(cust))
        return matches

    def get_customer_exact(self, account: str) -> dict[str, Any] | None:
        target = account.strip().upper()
        for cust in SYNTHETIC_CUSTOMERS:
            if str(cust["account"]).upper() == target:
                return dict(cust)
        return None

    def search_stock(self, query: str) -> list[dict[str, Any]]:
        q = query.strip().lower()
        if not q:
            return []
        exact = [dict(s) for s in SYNTHETIC_CATALOG if str(s["stock_code"]).lower() == q]
        if exact:
            return exact
        tokens = [tok for tok in q.replace("-", " ").split() if len(tok) >= 2]
        matches: list[dict[str, Any]] = []
        for item in SYNTHETIC_CATALOG:
            haystack = f"{item['stock_code']} {item['description']}".lower()
            if tokens and all(tok in haystack for tok in tokens):
                matches.append(dict(item))
        return matches

    def get_stock_exact(self, stock_code: str) -> dict[str, Any] | None:
        target = stock_code.strip().upper()
        for item in SYNTHETIC_CATALOG:
            if str(item["stock_code"]).upper() == target:
                return dict(item)
        return None

    def check_duplicate_order(
        self, customer_account: str, customer_reference: str
    ) -> dict[str, Any]:
        acct = customer_account.strip().upper()
        ref = customer_reference.strip().upper()
        with self._lock:
            data = self._load_locked()
            matches = [
                order["erp_order_number"]
                for order in data.get("orders") or []
                if str(order.get("customer_account", "")).upper() == acct
                and str(order.get("customer_reference", "")).upper() == ref
            ]
        return {
            "customer_account": acct,
            "customer_reference": ref,
            "duplicate_found": bool(matches),
            "matching_order_numbers": matches,
        }

    def list_orders(self) -> list[dict[str, Any]]:
        with self._lock:
            data = self._load_locked()
            return [dict(o) for o in data.get("orders") or []]

    def read_order_back(self, erp_order_number: str) -> dict[str, Any] | None:
        with self._lock:
            data = self._load_locked()
            for order in data.get("orders") or []:
                if order.get("erp_order_number") == erp_order_number:
                    return dict(order)
        return None

    # ---- Deterministic write surface (never exposed to LLM tools) ----

    def create_order(
        self,
        *,
        environment: str,
        customer_account: str,
        customer_reference: str,
        delivery_address: str,
        lines: Sequence[dict[str, Any]],
    ) -> str:
        with self._lock:
            data = self._load_locked()
            seq = int(data.get("next_sequence", 100042))
            order_number = f"DEMO-{seq}"
            stored_lines = [dict(line) for line in lines]

            if self.inject_readback_mismatch and stored_lines:
                # Simulate a silent ERP truncation/corruption to test read-back verification.
                stored_lines[0]["quantity"] = int(stored_lines[0]["quantity"]) + 1
                stored_lines[0]["line_total"] = round(
                    stored_lines[0]["quantity"] * float(stored_lines[0]["unit_price"]), 2
                )

            order_total = round(sum(float(line["line_total"]) for line in stored_lines), 2)
            record = {
                "erp_order_number": order_number,
                "environment": environment,
                "customer_account": customer_account,
                "customer_reference": customer_reference,
                "delivery_address": delivery_address,
                "lines": stored_lines,
                "order_total": order_total,
                "created_at": datetime.now(UTC)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z"),
            }
            orders = list(data.get("orders") or [])
            orders.append(record)
            data["orders"] = orders
            data["next_sequence"] = seq + 1
            write_json_state(self.ledger_path, data, label="ERP ledger", sealer=self.sealer)

            if self.inject_mid_write_crash:
                # Order was committed, then transport died before confirmation returned!
                raise SimulatedERPCrash(
                    f"Simulated mid-write crash after ERP commit ({order_number})."
                )

            return order_number
