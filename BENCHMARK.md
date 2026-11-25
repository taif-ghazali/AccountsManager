# Benchmark preparation and execution

Keep the datasets, manifest and expected outcomes outside the application repository.
Prepare and manually verify expectations before executing an evaluation. The runner
reads exactly the files named in the manifest. Each case uses a temporary database.

Create a UTF-8 JSON manifest with version 1 and a cases array. Each case requires the
following fields.

| Field | Meaning |
| --- | --- |
| id | Unique case name |
| file | Absolute file path, or path relative to the manifest |
| sheet | XLSX worksheet name, or CSV |
| header_row | One-based header row |
| kind | invoice or bank |
| currency | Confirmed fallback currency, or null |
| direction | receivable, payable, or bank |
| mapping | Complete expected mapping from canonical field names to position-prefixed source labels |
| verified_by | Person who verified the expectations |
| verified_at | Verification date |
| expected.row_count | Number of retained rows, including blank and rejected rows |
| expected.accepted_count | Number accepted |
| expected.rows | Expected rows, each with row_number, accepted and values |
| sha256 | Optional source digest that locks the verified file version |
| requires_confirmation | Optional expected AI review flag |
| reconciliation_field | Optional human-confirmed invoice basis, given as a mapped canonical field |

Within expected.rows, values contains the canonical fields to compare. Write money as
decimal strings and missing values as JSON null. The runner verifies field presence
separately, so a missing key fails even when null is expected. Blank retained rows use
an empty values object. Include diagnostics when exact diagnostic comparison is wanted.
Rows are spreadsheet row numbers for XLSX and logical CSV record numbers for CSV.

Enumerate all retained rows. Only the fields included in values are evaluated, so the
reviewer should include every field relevant to acceptance. Mapping comparison in AI
mode compares the complete mapping, including unexpected assignments.

For example, this structural example shows one manually verified invoice row.
Replace all placeholders and expected values following human review.

~~~json
{
  "version": 1,
  "cases": [{
    "id": "case-name",
    "file": "external-file.xlsx",
    "sheet": "Invoices",
    "header_row": 1,
    "kind": "invoice",
    "currency": "GBP",
    "direction": "receivable",
    "mapping": {"invoice_number": "1: Invoice", "invoice_amount": "2: Total"},
    "verified_by": "reviewer-name",
    "verified_at": "YYYY-MM-DD",
    "expected": {
      "row_count": 1,
      "accepted_count": 1,
      "rows": [{
        "row_number": 2,
        "accepted": true,
        "values": {"invoice_number": "verified-reference", "invoice_amount": "10.00", "reported_paid": null}
      }]
    }
  }]
}
~~~

Run import evaluation after verification.

~~~powershell
python benchmark.py "D:\evaluation\manifest.json" --output "D:\evaluation\import-report.json"
~~~

This mode uses the verified mappings to evaluate ingestion, normalization, validation,
persistence and original-file preservation. It makes no model request.

To evaluate AI classification and mapping as part of the same import pipeline, select
AI mode explicitly. This sends filename, sheets, headers and five source rows to Groq
using the configured model. Expected answers and verification metadata are excluded
from the request. The import uses the model's predictions without substituting the
verified mapping. The confirmed currency fallback remains an input in both modes.

~~~powershell
python benchmark.py "D:\evaluation\manifest.json" --mode ai --output "D:\evaluation\ai-report.json"
~~~

The output path must be new. Exit status 0 means all specified checks passed, 1 means
a case failed or could not execute, and 2 indicates a setup error. Reports include
explicit expected/actual comparisons, case status, source and manifest hashes,
elapsed time, mapping version and AI token usage where supplied. Reports may contain
financial data and should remain alongside the external evaluation materials.

A passing report establishes only the specified comparisons for that run. Establish
the representative case set, fields to evaluate and acceptable error thresholds
before making the M1 acceptance decision. No held-out benchmark has been executed
during infrastructure development. Formal M1 acceptance remains pending manually
verified expectations and the subsequent evaluation.

## Reconciliation local timing (2026-11-23)

A local synthetic benchmark used 200 invoices and 200 bank transactions, no allocations,
in-memory SQLite, and five iterations per measurement. Times are milliseconds per run:

| Stage | Before | After |
| --- | ---: | ---: |
| Both balance calculations | 14.06 | 12.78 |
| Build AI context (includes balances) | 33.36 | 38.72 |
| Build context and request payload | 34.69 | 34.08 |

The balance calculation now reads active allocations once per batch instead of once per
record. These short samples are noisy; the context result does not demonstrate a speedup.
They do not measure import, tokenization at the provider, network or model inference,
response validation, or allocation writes. The reported approximately one-minute live
run cannot be attributed to a particular stage from these measurements. A representative
instrumented live run is needed before changing model input, output limits, or inference.
No model call, evidence, validation rule, or allocation eligibility was removed.

## Invoice reference discovery (2026-11-23)

A synthetic in-memory run indexed 1,000 distinct invoice identifiers and searched
1,000 transactions, each containing one invoice reference. Index construction took
11.3 ms and candidate discovery took 185.8 ms; all 1,000 transactions had candidates.
This is a single local sample, not a production latency guarantee. The application
records discovery time and the combined provider request/inference time separately in
the local audit log; provider network and model inference cannot be separated locally.

## Remittance preprocessing and aliases (2026-11-23)

On the same synthetic shape as the earlier reference-discovery sample (1,000
invoices and 1,000 transactions), indexing took 10.4 ms and discovery plus
unrecognized-reference detection and remittance parsing took 198.5 ms. The earlier
185.8 ms figure measured discovery alone, so the two timings are not directly
comparable; both are single local samples. No live provider inference was measured.
The application records discovery, request preparation, combined provider request,
proposal application including persistence, and total time. It does not separately
measure database persistence or provider-side inference.

## Experimental deterministic routing (2026-11-24)

The reconciliation entry point was run on the supplied imports in separate
in-memory databases for Fresh and Continue. The model was replaced by an offline
stub that returns no proposals. Ground truth was loaded only after reconciliation;
it was never sent to the model. These numbers do not measure live AI quality.

| Fixture | Mode | Transactions | Deterministic transactions | Expected edges | Correct edges and amounts | Missing edges | Incorrect automatic edges | Duplicate edges | Expected review cases identified |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Baby V2 | Fresh | 13 | 12 | 12 | 12 | 0 | 0 | 0 | 0 / 0 |
| Baby V2 | Continue | 13 | 12 | 12 | 12 | 0 | 0 | 0 | 0 / 0 |
| Expanded V2 | Fresh | 167 | 63 | 174 | 77 | 97 | 0 | 0 | 3 / 3 |
| Expanded V2 | Continue | 167 | 63 | 174 | 77 | 97 | 0 | 0 | 3 / 3 |

In the expanded fixture, 104 transactions were routed to the stub, which returned
no proposals. Nine transactions were placed in review, including all three expected
review cases. Fresh measured approximately 0.30 s discovery, 0.05 s deterministic
routing, 0.006 s request preparation and 0.32 s deterministic persistence; total
was approximately 0.70 s. Continue measured approximately 0.29 s, 0.06 s, 0.006 s
and 0.37 s respectively, with approximately 0.75 s total. These local timings are
single samples and do not include real provider inference. Inference time and AI
accuracy remain unmeasured. Baby V1 and MPV-01 fixtures have not been supplied.

The experimental workbench switch defaults off. These results do not establish
production readiness or verify every financial scenario.

## Ambiguity propagation refinement (2026-11-24)

Expanded V2 was rerun from empty in-memory ledgers in each reconciliation mode.
The supplied ground-truth workbook was read only after reconciliation. The AI
provider was stubbed and returned no proposals, so no real inference was measured.

| Metric | Previous baseline | Fresh | Continue |
| --- | ---: | ---: | ---: |
| Deterministically resolved transactions | 63 / 167 | 149 / 167 | 149 / 167 |
| Transactions sent to AI fallback | 104 | 18 | 18 |
| Expected relationships and amounts recovered | 77 / 174 | 174 / 174 | 174 / 174 |
| Missing expected relationships | 97 | 0 | 0 |
| Incorrect automatic allocations | 0 | 0 | 0 |
| Duplicate relationships | 0 | 0 | 0 |
| Transactions requiring review | 9 | 3 | 3 |
| Expected review cases identified | 3 / 3 | 3 / 3 | 3 / 3 |
| Pending review transactions after run | 9 | 3 | 3 |

The 18 fallback transactions comprise 15 unmatched cases and three review cases
according to the supplied ground truth; the offline stub returned no proposals.
The routing UI does not independently establish the 15 unmatched dispositions.
There were no pending reviews at the start of these benchmark runs. The three
pending transaction-level reviews after each run block reuse in that scope.

Fresh and Continue took approximately 0.74 s and 0.71 s respectively, including
about 0.27–0.29 s discovery, 0.07–0.08 s deterministic routing and 0.34–0.35 s
deterministic persistence. These are single local measurements; live provider
latency and inference quality were not measured. At the time of this benchmark, the experimental switch was disabled in the workbench; it was subsequently enabled for local manual testing.
