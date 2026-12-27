#!/usr/bin/env python3
"""Verify that the committed/current tree syntax-checks and imports cleanly."""
from __future__ import annotations

import importlib
import py_compile
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

CORE_MODULES = (
    "verifiable_order_agent",
    "verifiable_order_agent.storage.json_state",
    "verifiable_order_agent.security.state_seal",
    "verifiable_order_agent.security.release_integrity",
    "verifiable_order_agent.security.api_write_auth",
    "verifiable_order_agent.security.launch_activation",
    "verifiable_order_agent.ingestion.document_gather",
    "verifiable_order_agent.providers.registry",
    "verifiable_order_agent.proposal.contract",
    "verifiable_order_agent.proposal.validator",
    "verifiable_order_agent.proposal.runner",
    "verifiable_order_agent.execution.lease",
    "verifiable_order_agent.execution.commit_journal",
    "verifiable_order_agent.execution.mock_erp",
    "verifiable_order_agent.execution.pipeline",
    "verifiable_order_agent.cases.order_case",
    "verifiable_order_agent.cases.learning_drafts",
    "verifiable_order_agent.ops.watchdog",
    "verifiable_order_agent.evals.evaluator",
    "verifiable_order_agent.web.app",
)


def main() -> int:
    py_files = sorted(
        p
        for folder in (SRC, ROOT / "tests", ROOT / "scripts")
        if folder.exists()
        for p in folder.rglob("*.py")
    )
    for path in py_files:
        py_compile.compile(str(path), doraise=True)

    for module_name in CORE_MODULES:
        importlib.import_module(module_name)

    print(f"clean_tree_smoke: compiled {len(py_files)} files, imported {len(CORE_MODULES)} core modules.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
