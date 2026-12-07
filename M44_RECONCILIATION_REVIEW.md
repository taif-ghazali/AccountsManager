# M4.4 reconciliation review

The complete source-level inventory for the 15 conflicting transactions is in `conflicting_reference_audit.json`. It records the bank row, each discovered reference, its match type and dependency decision, the full candidate invoice row, fixture disposition, and every affected legacy-only pair. It is produced offline by `python audit_conflicting_references.py`; the output file must not already exist.

All 15 source transactions are posted, each has one exact reference marked HOLD, and their fixture disposition is manual review with no ground-truth allocation. Their payer conflicts with the exact-reference invoice. They also generate 330 fuzzy HOLD candidate edges. Those facts identify the exact reference as a strong textual lead but do not establish the correct allocation or prove that every fuzzy alternative is unrelated. Examples include similarly named invoice identifiers and parties. The conservative dependency gate remains in place; a blanket release of the 159 legacy-only matches would not establish the required correctness guarantee.

| Source transaction | Exact-reference invoice | Affected legacy-only pair occurrences |
|---|---|---:|
| TXN-0641 | INV-0127 | 40 |
| TXN-0642 | INV-0150 | 7 |
| TXN-0643 | INV-0028 | 15 |
| TXN-0644 | INV-0076 | 8 |
| TXN-0645 | INV-0105 | 12 |
| TXN-0646 | INV-0151 | 7 |
| TXN-0647 | INV-0396 | 20 |
| TXN-0648 | INV-0045 | 24 |
| TXN-0649 | INV-0186 | 18 |
| TXN-0650 | INV-0157 | 10 |
| TXN-0651 | INV-0016 | 12 |
| TXN-0652 | INV-0348 | 12 |
| TXN-0653 | INV-0248 | 4 |
| TXN-0654 | INV-0056 | 17 |
| TXN-0655 | INV-0392 | 10 |

The 216 occurrences are not unique: multiple conflicting transactions can hold the same legacy-only relationship. The detailed audit includes original amounts, invoice and payment dates, payer and invoice customer, narration, remittance reference and other source context. A human or stronger independently verified evidence is needed to decide each conflicting source transaction.

## Implemented AI review behavior

The normal and compact provider prompts ask models to compare reference strength, competing evidence, dates, amounts and parties. When an invoice reference is absent from a payment, staged orchestration can retain a model's suggestion as `needs_review` if the model explicitly requests review, names the selected invoice correctly, and supplies grounded citations from both selected records. Financial, currency, eligibility, duplicate and evidence checks remain active. An automatic recommendation without a transaction reference is still rejected. This is a suggestion in staged review warnings; it is neither a validated automatic proposal nor an allocation. In the existing synthetic review UI, warnings are displayed on the reconciliation run; they are not durable standalone review decisions. The legacy partitioned fallback does not persist these suggestion details as a separate review item.

## Measurements and limits

The canonical no-provider run before and after these changes produced 264 correct staged proposals of 730 expected, 0 false positives, 100% proposal precision and 36.1644% recall. No deterministic relationship was recovered by this change. `canonical_m44_after.json` contains the current result. Those are proposals, not committed allocations.

The AI change was exercised with a simulated provider, including a review suggestion without a transaction reference and rejection of automatic, uncited and invented-reference variants. This is a functional test, not an AI accuracy benchmark. No provider was called; AI-assisted precision, recall, recovery and correctly withheld counts remain unmeasured. The fixture's 15 `manual_review` dispositions are expected labels, not a measurement of correctly completed human reviews. The prior legacy 356/730 comparison is a different confirmed-allocation path and is not an AI-assisted score.
