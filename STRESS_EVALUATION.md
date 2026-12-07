# LedgerLens 500-invoice dataset evaluation

The current deterministic evaluation produced 264 of 730 expected allocation pairs. All 264 pairs and amounts agreed with the supplied ground truth: 100% precision on proposed pairs and 36.16% recall. The remaining 466 expected pairs were not proposed. This fixture has been used during routing development and does not establish generalization to new imports.

| Transaction route | Count |
|---|---:|
| Deterministic | 240 |
| Targeted AI | 25 |
| Joint consideration | 414 |
| Human review | 1 |
| Blocked by source status | 20 |

The correct proposals include 111 many-to-one pairs, 41 one-to-many pairs, 26 many-to-many pairs, 39 sequential partial-payment pairs, and 22 advance/final-payment pairs. The report records no false-positive pairs or wrong amounts. Scenario categories can overlap. All source currency values are INR; separate tests cover other currency behavior. All expected pairs remained discoverable and co-located.

The evaluation used an in-memory ledger, checked unchanged input hashes, and reported zero orchestration writes. A separate controlled-commit test imports the complete fixture, commits three independent eligible ground-truth pairs, retries each commit, and checks all 1,200 record balances and the allocation evidence. It does not verify commits, balances, or human-review audit events for the other fixture cases. Ambiguous and blocked cases, overlapping scenarios, and sequential decisions cannot safely be treated as independent commits. Live provider accuracy and latency are unmeasured; no provider call was made in this run.

Run `python stress_evaluation.py` to regenerate the transaction-level `stress_evaluation.json`. The fixture contains 500 invoices, 700 bank transactions and 730 expected allocation edges.
