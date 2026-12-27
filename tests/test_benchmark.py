"""Check both safety and usefulness of the offline benchmark."""

from dataclasses import replace
from pathlib import Path

from verifiable_order_agent.evals.cli import passes_strict
from verifiable_order_agent.evals.corpus import build_extended_corpus, build_synthetic_corpus
from verifiable_order_agent.evals.evaluator import evaluate_provider
from verifiable_order_agent.execution.mock_erp import MockERP
from verifiable_order_agent.providers.mock import MockOrderProvider


def test_incorrect_customer_or_quantity_cannot_score_as_correct(tmp_path: Path) -> None:
    clean, pack = build_synthetic_corpus()[:2]
    # Keep the model response unchanged and vary the independent reference labels.
    cases = (
        replace(clean, expected_customer="DEMO-002"),
        replace(pack, expected_lines=(("BLT-M8-50", 100), ("WSH-M8-ZP", 3))),
    )
    report = evaluate_provider(
        provider=MockOrderProvider(), corpus=cases, erp=MockERP(tmp_path / "ledger.json")
    )
    assert report.false_ready_count == 2
    assert report.correct_decisions == 0
    assert report.customer_accuracy == report.ready_line_accuracy == 0.5
    assert report.automation_rate == 0
    assert not passes_strict([report])


def test_extended_benchmark_requires_useful_automation(tmp_path: Path) -> None:
    corpus = build_extended_corpus()
    assert len(corpus) == len({case.case_id for case in corpus}) == 100
    assert len({case.source.source_id for case in corpus}) == 100
    erp = MockERP(tmp_path / "ledger.json")
    candidate = evaluate_provider(provider=MockOrderProvider(), corpus=corpus, erp=erp)
    control = evaluate_provider(
        provider=MockOrderProvider(model="mock-unsafe-v1"), corpus=corpus, erp=erp
    )
    assert len(candidate.eligible) == 40
    assert candidate.correct_decisions == 100
    assert candidate.automation_rate == 1
    assert control.unnecessary_hold_rate == 1
    assert control.false_ready_count == 0
    assert not passes_strict([])
    assert not passes_strict([control])
    assert not passes_strict([replace(control, model="always-hold")])
    assert passes_strict([candidate, control])
    for held in (4, 5):
        mixed = list(candidate.cases)
        for i in [j for j, c in enumerate(mixed) if c in candidate.eligible][:held]:
            mixed[i] = control.cases[i]
        assert passes_strict([replace(candidate, cases=tuple(mixed))]) == (held == 4)
