# Order entry decision records

The example uses synthetic orders and a local ERP simulator. These decisions describe the design and the trade-offs a deployment team would need to revisit.

## ADR 001 · Evidence for each proposed order

The model returns a structured proposal with references to read-only tool calls. The [validator](../src/verifiable_order_agent/proposal/validator.py) checks customer and stock claims against the recorded responses, checks line arithmetic and looks for duplicate checks. A missing citation can block a perfectly good order. That is preferable to accepting an invented stock code.

A citation proves what the catalogue returned. It cannot prove which item a customer meant when two products share a description.

## ADR 002 · Keep writes outside the model

The [proposal loop](../src/verifiable_order_agent/proposal/runner.py) exposes lookups. Application code decides whether to invoke the writer. This narrows the effect of instructions hidden inside an order. The model can still misunderstand a document, and its own claim that it ignored an instruction is weak evidence. Evaluate the proposed action independently.

## ADR 003 · Stop after an uncertain write

If the connection fails after submission, both a committed order and a lost request are plausible. An automatic retry could create a second order. Preserve the unknown state and stop the writer. An operator should check the destination ledger against the account, reference and lines before recording a resolution. If the evidence is inconclusive, leave the hold in place.

This decision trades throughput for a smaller risk of duplicate orders. A remote ERP supporting idempotency keys and durable status queries would allow a different recovery design.

## ADR 004 · Read the order back

A successful submission can still store the wrong quantity. Compare the saved record with the intended write and flag differences. This costs another read. A mismatch is discovered after an order may already exist, so it calls for investigation and potentially a correction. A hold does not roll the transaction back.

## ADR 005 · Use a shared proposal contract

Adapters translate each provider’s tool calls and responses. This makes the same labelled examples reusable. Different image handling, context limits and tool behaviour mean that every model version needs its own evaluation. Passing a mock run says nothing about live provider performance.

## ADR 006 · Serialise execution

A single writer makes ambiguous outcomes easier to investigate. One interrupted write can delay unrelated orders. The local file lease assumes workers share the same state and compatible locking semantics. A multi-host deployment needs coordination appropriate to its storage and transaction boundaries.

## ADR 007 · Give an operator the unresolved decisions

A quote request, ambiguous product or duplicate reference should reach a person before submission. Compare the original document with the proposed order and the customer record. Clarify missing details with the buyer. Keep those decisions separate from model-generated suggestions.

## ADR 008 · Separate a faithful write from a correct interpretation

A spreadsheet says **Qty 2, Pack Size 100**. The model might order 100 boxes, cite a genuine product and calculate a perfectly consistent total. If the ERP saves 100 boxes, read-back succeeds.

[Case 02](../src/verifiable_order_agent/evals/corpus.py) checks for two boxes against an independent label. The [regression test](../tests/test_benchmark.py) changes that reference quantity to demonstrate a disagreement. The live writer has no answer key. Where pack sizes are consequential, compare extracted quantities against structured source cells and seek confirmation for ambiguous units before allowing a write.

