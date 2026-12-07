# Canonical deterministic reconciliation benchmark

`canonical_benchmark.py` is the authoritative baseline for the **staged deterministic proposal** path, version `ledgerlens-staged-deterministic-v1`. It imports the supplied 500-invoice/700-transaction fixture into a new in-memory ledger, builds the existing graph and shadow partitions, and runs `staged_orchestration.orchestrate` with no provider. It scores outcomes marked `deterministic`; it does not accept or commit them. The fixed input mappings are those in `benchmark_shadow._import`. The date window is 30 days before through 180 days after the invoice date, and the request-size limit is 100,000 characters. The application matching and partition rules are unchanged.

The invoice, transaction and ground-truth CSVs are pinned by SHA-256 in the runner; a mismatch aborts the run. Ground truth is read only after reconciliation. Reports include the Git HEAD, hashes of local non-test Python source files (including dirty and untracked files), Python and relevant dependency versions. Git HEAD alone does not identify the working tree. Compare the source hashes and environment before comparing runs. This fixture was used during development, so results are not a held-out generalization estimate.

```powershell
python canonical_benchmark.py --output canonical_run.json
python canonical_benchmark.py --output canonical_repeat.json
python -m pytest -q test_canonical_benchmark.py
```

Output paths must be new; the runner will not overwrite an existing report. It makes no network or inference calls. The JSON includes the exact predicted pairs and amounts, every missed expected relationship, and every incorrect prediction. A pair is correct only if both identifiers and the amount match. Duplicate predictions count as false positives. A wrong amount counts as both a false positive and a missed expected relationship. Precision is exact predictions divided by all predictions; recall is exact predictions divided by all expected relationships. Zero predictions yield undefined precision. The command exits nonzero if precision is not 100%, including when undefined; this is a benchmark gate, not authority to automatically commit proposals.

The current baseline is **264 / 264 correct proposed pairs**, precision **100%**, recall **264 / 730 = 36.1644%**, with 466 missed relationships. No allocation is accepted or committed by this benchmark. `canonical_v1_baseline.json` contains the detailed results and provenance.

## Why the historical counts differ

The 264 result in `stress_evaluation.json` scores staged orchestration outcomes labeled `deterministic`, without ledger writes. Its saved input hashes match the current three pinned CSVs. Its script supplies an empty-response capture provider; the canonical run uses no provider. With the current code both yield 264 exact proposals.

The 356 result in `compact_live_benchmark_results.json` is from the separate `benchmark_live.py` legacy hybrid path: `ai_allocation.run(..., deterministic=True)` confirms allocations in an in-memory ledger, then scores confirmed rows. That path first uses `deterministic_routing.plan_routes` and commits its qualifying groups. Staged orchestration also calls this planner, but applies shadow partitions, dependency closure and additional corroboration/itemized-advice checks before emitting its own outcomes. Consequently these paths have different outputs and measure different stages. For example, the saved staged report holds TXN-0012 for a dependency reaching an unavailable or independently resolved record; the current legacy offline comparison confirms its ground-truth pair.

The historical live report recorded one timed-out shadow call and one timed-out hybrid call; it reports no successful model proposals. The historical reports do not record source hashes or Git revisions, and the 356 report does not record fixture hashes. Therefore identical historical code and inputs, and the exact contribution of any intervening code changes, cannot be established from the artifacts. The old scripts share the same fixture directory by name, but that is not proof of identical historical bytes. These observations do not establish a regression or historical nondeterminism.

For a no-network comparison using current code:

```powershell
python canonical_benchmark.py --path legacy --output legacy_comparison.json
```

This uses the legacy hybrid entry point with empty offline provider stubs, in a fresh in-memory ledger. It reproduced **356 correct confirmed allocations / 730 expected**, zero false positives, recall **48.7671%**. Compared to the current canonical staged result, 197 exact relationships overlap, 67 are staged-only and 159 are legacy-only. The legacy comparison is diagnostic, not the canonical benchmark, and the offline stub is not a reproduction of a provider timeout or a live AI evaluation.
