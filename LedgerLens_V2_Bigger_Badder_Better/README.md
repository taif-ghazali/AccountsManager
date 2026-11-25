# LedgerLens V2: Bigger, Badder, Better
Synthetic stress benchmark. Preserve Baby V1 as the quick regression fixture.

- Invoices: 500
- Bank transactions: 700
- Customers: 80
- Allocation relationships: 730
- Scenarios: 520 (includes 40 overlay diagnostics)

Files: invoices.csv, bank_transactions.csv, customers.csv, ground_truth_allocations.csv, ground_truth_invoices.csv, ground_truth_transactions.csv, scenario_catalog.csv, adversarial_cases.xlsx, validate_ground_truth.py, benchmark_manifest.json.

Coverage: one-to-one, many-to-one, one-to-many, many-to-many, full and open partial sequences, advance-before-invoice, overpayment with unapplied excess, unmatched items, conflicting payer/reference, actual duplicate UTR candidates, linked debit reversals, net-credit anomalies, cross-customer confirmation, amount/date collisions and repeated-import idempotency.

Rules: no FIFO; amount/date coincidence is insufficient; cross-customer payments require explicit confirmation; allocations are capped at outstanding/available balances; reversals restore balances. Ground truth is evaluation-only and must stay out of blind model inputs.

Run `python validate_ground_truth.py`. All records are synthetic.
