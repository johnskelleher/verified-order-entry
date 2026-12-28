# Contributing

Use Python 3.11–3.13 and Node.js 26. Set up the development environment described in the [README](README.md#developer-checks). From the repository root, run these checks before opening a pull request.

```sh
python scripts/clean_tree_smoke.py
ruff check .
mypy
node --input-type=commonjs --check < src/verifiable_order_agent/web/static/app.js
python -m pytest -q
python -m verifiable_order_agent.evals.cli --extended --strict
```

Keep tests offline. Use invented customer names, reserved `.example` email domains and synthetic identifiers. Use mock transports for provider tests. Do not submit real orders, credentials or operational logs, even with details obscured.

For a change to order handling, include a regression test that demonstrates the expected decision and any effect on the simulated ledger. Explain any changed benchmark labels or results. Follow the [security guidance](SECURITY.md) for sensitive reports.
