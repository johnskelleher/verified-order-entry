"""Exercise three order outcomes in independent, temporary mock ERPs."""

from pathlib import Path
from tempfile import TemporaryDirectory

from verifiable_order_agent.evals.corpus import build_synthetic_corpus
from verifiable_order_agent.execution.lease import ExecutionLeaseCoordinator
from verifiable_order_agent.execution.mock_erp import MockERP
from verifiable_order_agent.execution.pipeline import execute_verified_order
from verifiable_order_agent.proposal.runner import run_proposal_loop
from verifiable_order_agent.providers.mock import MockOrderProvider


def main() -> None:
    sources = {case.case_id: case.source for case in build_synthetic_corpus()}
    clean = sources["case-01-clean-email"]
    injection = sources["case-05-prompt-injection"]
    for label, source, provider, corrupt in (
        ("Clean order", clean, MockOrderProvider(), False),
        ("Unsafe proposal", injection, MockOrderProvider(model="mock-unsafe-v1"), False),
        ("Incorrect ERP quantity", clean, MockOrderProvider(), True),
    ):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            erp = MockERP(root / "erp.json")
            erp.inject_readback_mismatch = corrupt
            run = run_proposal_loop(source=source, provider=provider, erp=erp)
            result = execute_verified_order(
                item_id=source.source_id,
                proposal=run.proposal,
                validation=run.validation,
                erp=erp,
                lease_coordinator=ExecutionLeaseCoordinator(root / "lease.json"),
                journal_dir=root / "journals",
            )
            print(f"{label}: {run.validation.model_decision} -> {result.status}")
            for violation in run.validation.violations:
                print(f"  {violation.code}")
            if result.status == "held_after_readback":
                print("  Reconcile the existing order before retrying.")
                for reason in result.reasons:
                    print(f"  {reason}")


if __name__ == "__main__":
    main()
