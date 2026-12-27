"""Privacy-safe cross-provider evaluation suite and synthetic order corpus."""
from __future__ import annotations

from verifiable_order_agent.evals.corpus import EvalCase, build_synthetic_corpus
from verifiable_order_agent.evals.evaluator import (
    CaseScore,
    ProviderEvalSummary,
    evaluate_provider,
)

__all__ = [
    "CaseScore",
    "EvalCase",
    "ProviderEvalSummary",
    "build_synthetic_corpus",
    "evaluate_provider",
]
