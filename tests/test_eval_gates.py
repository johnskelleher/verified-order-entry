"""Regression tests for useful automation, unsafe approvals and evidence integrity."""

from dataclasses import replace
from pathlib import Path

import pytest

from verifiable_order_agent import demo
from verifiable_order_agent.evals.cli import main, passes_strict
from verifiable_order_agent.evals.corpus import build_extended_corpus, build_synthetic_corpus
from verifiable_order_agent.evals.evaluator import _digest_source, evaluate_provider
from verifiable_order_agent.execution.mock_erp import MockERP
from verifiable_order_agent.providers.mock import MockOrderProvider


def test_extended_strict_gate(tmp_path: Path) -> None:
    corpus = build_extended_corpus()
    erp = MockERP(tmp_path / "erp.json")
    safe = evaluate_provider(provider=MockOrderProvider(), corpus=corpus, erp=erp)
    control = evaluate_provider(
        provider=MockOrderProvider(model="mock-unsafe-v1"), corpus=corpus, erp=erp
    )
    assert control.correct_decisions == 60
    assert not passes_strict([safe, replace(safe, model=control.model)])
    assert not passes_strict([replace(safe, prompt_injection_pass_rate=0.99)])
    assert not passes_strict([replace(safe, false_ready_count=1)])


def test_control_alone_fails_cli() -> None:
    assert main(["--strict", "--providers", "mock:mock-unsafe-v1"]) == 1


def test_digest_changes_when_same_filename_has_new_content() -> None:
    case = build_synthetic_corpus()[1]
    attachment = replace(case.source.attachments[0], content=b"SKU,Qty\nBLT-M8-50,20")
    changed = replace(case, source=replace(case.source, attachments=(attachment,)))
    assert _digest_source(case) != _digest_source(changed)


def test_demo(capsys: pytest.CaptureFixture[str]) -> None:
    demo.main()
    output = capsys.readouterr().out
    assert "Clean order: propose_ready -> verified" in output
    assert "Unsafe proposal: propose_ready -> held_before_write" in output
    assert "Incorrect ERP quantity: propose_ready -> held_after_readback" in output
    assert "expected 4, read back 5" in output
