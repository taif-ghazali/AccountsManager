# Staged orchestration interface

M3 adds a read-only `staged_orchestration.orchestrate` interface. It consumes
the existing ledger snapshot, graph and shadow planner; there is no ledger or
graph schema change and no commit interface. The returned report contains the
scope, planner decisions, request diagnostics and per-case outcomes. IDs refer
to existing ledger records and planner edge indices. A provider is an injected
callable accepting a request object and timeout; it returns a structured object
with a `proposals` array. Tests can inject a deterministic callable. The layer
waits at most the configured timeout and reports provider failures and timeouts
as review outcomes. A timed-out call cannot be forcibly stopped and may continue
in a background thread; providers should also enforce network timeouts. No later
groups invoke the provider after a timeout in the same run.

Call `orchestrate(db, invoice_batch, bank_batch, provider=callable, model=...)`.
`configured_provider()` returns an optional adapter and model using the existing
Groq/OpenRouter configuration; there is no live call unless the adapter is
explicitly supplied. Run `python demo_staged_orchestration.py` for an offline
stub example. The provider receives the existing allocation request envelope
with a `graph_relationships` array added to its user content. It returns
`{"proposals": [...]}` using the existing allocation proposal fields:
`invoice_record_id`, `bank_record_id`, `reference`, `amount`,
`relationship_type`, `evidence`, `explanation`, `confidence`,
`inconsistencies`, and `recommendation`, with optional `proposal_id` and
`group_id`. Currency is determined from the ledger, not trusted from the model.

Deterministic routing uses existing financial validation and corroborated graph
edges. An unresolved relevant HOLD or a graph blocker touching a candidate
prevents a deterministic result. A non-mandatory weak reference or possible
capacity HOLD with known different currencies cannot consume invoice capacity;
it stays visible in `dependency_evaluations` but does not expand the closure.
Other INCLUDE and HOLD edges are expanded into a joint closure, including
boundary edges. A closure reaching an
unavailable record or exceeding the configured serialized-request character
limit is routed to review; it is not truncated or split. Provider proposals
are checked for schema, permitted IDs, duplicate pairs, balances, active
allocations, currency, source status and grounded evidence. They always require
review, even when validated. Raw `ai_proposals` are untrusted observations;
`outcomes` records validation or rejection separately. The existing date-window
rules remain in force.

For an eligible transaction with corroborated explicit references and no
graph blocker, fuzzy variants of the same source excerpt and numeric inference
from its transaction identifier are informational, not additional explicit
claims. The original HOLD and its graph evidence remain in the report. Other
independent references, including a different numeric reference, remain joint
dependencies. Same-customer capacity links are informational only when there
is corroborated explicit evidence and no independent unresolved claim. An
ineligible transaction cannot consume invoice capacity; its bank-to-bank
duplicate or reversal relationships remain in the joint dependency graph.

`python benchmark_orchestration.py LedgerLens_V2_Bigger_Badder_Better` runs a
repeatable offline benchmark with a conservative stub. Ground truth is loaded
only after orchestration. On the preceding implementation, a single review
closure contained all 1,200 selected records: 7,009 held reference candidates,
1,579 same-customer capacity candidates and 21 unresolved bank relationships
participated. The 20 individually blocked transactions were reversed payments
TXN-0001 through TXN-0010 and reversal entries TXN-0671 through TXN-0680.
For example TXN-0331 explicitly references INV-0271 and INV-0272; fuzzy
variants of those excerpts produced unrelated invoice candidates. Its separate
numeric reference 0191 is not the same excerpt and remains a dependency.

The interface returns proposals only. A validation result is a snapshot-based
assessment, not authority to commit; any later workflow must revalidate under
the existing transaction protections. An unresolved relationship crossing a
partition boundary is retained with its original decision and evidence.
Cases that cannot be safely bounded are routed to review rather than truncated.

### Shadow advice distributions

For a payment naming several invoices, the shadow planner accepts an itemized remittance advice only when each named reference occurs once, every amount is positive and fits the outstanding invoice balance, and the sum equals the payment and fits its remaining balance. Advice can use semicolon or newline separators and optional currency codes. Each proposal retains the matching graph references, source excerpt and amount map. The group then goes through the existing date, identity, review, eligibility and aggregate capacity checks. A single-invoice overpayment proposal reports the capped allocation and the excess separately.

Identity-only incoming capacity possibilities remain visible to reviewers. The deterministic router checks shared claims across payments, including the case where an unresolved payment has only one plausible invoice and would exhaust its capacity. Direct unresolved references still hold their affected financial group. A weak boundary candidate becomes informational when both payment dates put it outside the configured invoice window.

Run `python benchmark_m33.py` from the project root to score the complete fixture and write `m33_shadow_results.json`. The output includes individual financial preflight for parsed distributions, joint routing decisions, competing HOLD edges for withheld distributions, and a reason for each missed expected pair. The shortlist is used only when reporting results.
