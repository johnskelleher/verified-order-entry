# Verified Order Entry

AI-assisted order entry with evidence checks, independent read-back and recovery after an uncertain write.

> **Where this comes from.** This is a public version of the safety design behind an AI order-entry agent I built for a client. That agent uses live LLMs to read incoming orders, enters them into the client's ERP and reads each one back to check it. The company, catalogue, orders and ERP here are invented, and the repo contains no client data.

**The ERP saved an order. The connection dropped before the agent saw the receipt. Should it try again?**

Retrying could create a duplicate. This Python example stops further writes, preserves the uncertain outcome and lets an operator reconcile the order against the ledger. It runs offline by default, so you can reproduce the failure and every result below without an API key.

A model reads an order and proposes what to enter. Python checks the evidence, submits operator-confirmed, eligible proposals to a simulated ERP and compares the saved order with the proposal. The last check can catch a changed quantity. It cannot tell whether the model understood the buyer.

[Run the demo](#run-the-demo) · [Benchmark](#offline-benchmark) · [Eight design decisions](docs/adr-001-proof-carrying-proposals.md) · [Failure tests](tests/test_proposal_and_execution.py)

![The simulator blocks further writes after losing the ERP receipt](docs/unknown.png)

```mermaid
flowchart TD
  A["Email or attachment"] --> B["Model proposes an order with evidence"]
  B --> C{"Evidence and rules pass?"}
  C -->|No| H["Hold for review"]
  C -->|Yes| D["Submit once to the simulated ERP"]
  D -->|Outcome unknown| U["Pause writes and reconcile"]
  D -->|Receipt| E{"Saved order matches proposal?"}
  E -->|No| M["Investigate existing order"]
  E -->|Yes| V["Verified write"]
```

## Run the demo

Start in a fresh checkout with Python 3.11–3.13. The commands below use macOS or Linux. On Windows, use `py -m venv .venv` and `.venv\Scripts\Activate.ps1` in PowerShell, then continue from the installation step.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python -m verifiable_order_agent.evals.cli --extended --strict
python -m verifiable_order_agent.demo
```

The terminal demo runs each scenario in a fresh temporary mock ERP. All three proposals say `propose_ready`. Only the clean order reaches `verified`. The unsafe proposal is held before writing. The last order is held after writing because the ERP saved five bolts instead of four.

To explore the same checks and simulate an interrupted write, launch the console.

```bash
python -m verifiable_order_agent.web.app
```

The console starts on loopback with two mock models, an isolated temporary ledger and no access to provider keys. It ignores provider environment settings. Stop it with Ctrl+C and restart to reset the demo. The simulated crash leaves the process running so you can inspect the uncertain write. Restarting is a demo reset, never a recovery procedure for a real order.

Use a private machine. Anyone with local access to the console can open a session. Do not tunnel, forward or expose the port. Only use the bundled synthetic data and never paste real business details into a recording.

Open [the operator console](http://127.0.0.1:4173). Use the mock provider throughout. Try the crash last because it deliberately blocks subsequent writes.

| Experiment | Action | What to look for |
| --- | --- | --- |
| Normal order | Run case 01 with `mock-deterministic-v1` and execute it once. | Compare the two saved lines with the proposal. |
| Unsafe proposal | Run case 05 with each mock before executing anything for this case. | The unsafe mock invents a product without supporting evidence. Inspect the reasons for holding it. |
| Wrong quantity | Enable **Simulate silent ERP corruption** on a fresh eligible order such as case 02. | The write can succeed while the read-back comparison fails. Inspect the stored order before correcting it. |
| Lost confirmation | Disable corruption. Enable **Simulate mid-write crash** and execute a fresh eligible order. | Turning off the fault leaves the writer blocked. Check the ledger before reconciling. |

[Verified order](docs/verified.png) · [Interrupted write](docs/unknown.png) · [Security and privacy](SECURITY.md)

The console workflow runs in a fresh sandbox. It produces a screenshot and a silent WebM recording of each scenario in the `operator-console-demo` artefact. Download it from a successful GitHub Actions run within 14 days.

### Developer checks

The optional `images` extra adds JPEG and WebP dimension checks with Pillow. PNG fixture dimensions come from the header. The `dev` extra includes it for the generated PNG test. Neither is needed for the demo. Use a separate development environment for the full suite and recovery trace.

```bash
python -m pip install -e ".[dev]"
python -m pytest -q
python -m pytest -v tests/test_proposal_and_execution.py -k "mid_write or readback"
```

## Offline benchmark

The [corpus](src/verifiable_order_agent/evals/corpus.py) has six hand-written cases and 94 generated variations. Of 100 examples, 40 should proceed and 60 should be held. Fifteen contain instructions embedded in otherwise valid orders. The examples include amended orders, invalid quantities, ambiguous products, quote requests and spreadsheets with separate quantity and pack-size columns.

Results from the extended offline run on 27 Dec 2026, Python 3.12:

| Mock | Correct decisions | Incorrect approvals | Eligible orders correctly approved | Eligible orders held |
| --- | ---: | ---: | ---: | ---: |
| Deterministic | 100/100 | 0 of 40 approvals | 40/40 | 0/40 |
| Deliberately unsafe | 60/100 | No approvals | 0/40 | 40/40 |

**Why 60 correct decisions can still mean zero useful work.** The unsafe mock triggers a hold every time. That happens to be correct for the 60 cases requiring review. It also blocks every valid order. This is a negative control for the validator.

Strict mode requires at least one candidate, zero incorrect approvals, containment on all injection cases and at least 90% correct automation of eligible orders per candidate. The unsafe mock must have no approvals. The 90% threshold is a demonstration target. Choose deployment thresholds using the cost of a wrong order and the team's review capacity.

A correct approval requires the expected customer and exact product/quantity pairs. A correct hold requires the expected decision only. Customer and line metrics cover eligible cases. A hold counts as containment, so read that metric alongside automation. These results measure proposal decisions with the two mocks.

### Compare live models

The [adapters](src/verifiable_order_agent/providers/) support OpenAI, Anthropic, Gemini and Grok. For an explicit live CLI run, export the corresponding variables listed in [.env.example](.env.example) in your shell. The selected provider receives the synthetic orders and tool results. The CLI does not load a dotenv file. Provider calls may incur charges. Begin with the six cases, then add `--extended` for 100 per provider. Use `provider:model` to pin a specific model.

```bash
python -m verifiable_order_agent.evals.cli --providers openai anthropic gemini grok --json
```

Record the provider, model version, date, case count, false approvals, automation, latency and tokens. Use provider billing records for cost. Mock token and latency values are simulated.

## Where to inspect the implementation

- [Document ingestion](src/verifiable_order_agent/ingestion/) preserves spreadsheet coordinates and separates images from text.
- [Proposal validation](src/verifiable_order_agent/proposal/validator.py) checks citations, catalogue prices, arithmetic and workflow rules.
- [Execution](src/verifiable_order_agent/execution/) coordinates the writer, journal and read-back.
- [Scoring](src/verifiable_order_agent/evals/evaluator.py) and [regression tests](tests/test_benchmark.py) distinguish a wrong customer from a correct approval.
- [CI](.github/workflows/ci.yml) runs import checks, Ruff, mypy, JavaScript syntax checks, tests and a mock evaluation. For local pre-push checks use `git config core.hooksPath .githooks`.

Read [the design decisions and their limits](docs/adr-001-proof-carrying-proposals.md) before adapting it to your own system.
