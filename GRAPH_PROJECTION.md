# Read-only graph and shadow planner

`knowledge_graph.project_graph(db, invoice_batch, bank_batch, lookback=30,
lookahead=180, scope_id=None)` projects selected local imports in a SQLite read
snapshot. Nodes point to ledger records; edges describe reference candidates,
party context, bank relationships, allocations and reviews. The output also
contains blockers and existing batch and alias audit events. A candidate or a
normalized name is not an established financial relationship. An explicit
scope selects which pending and rejected reviews are current blockers; history
from other scopes remains visible. The default uses the existing current scope.

`shadow_partition.plan_shadow(db, invoice_batch, bank_batch, model='shadow',
max_content_chars=500000, estimated_token_budget=None, ...)` returns the graph
and proposed connected groups with dependencies, blockers, and size estimates.
Each edge has a `strong` or `conditional` category. Strong reference candidates
are corroborated by identity, currency, source status and consistent explicit
evidence; this is not financial approval. A separate dependency decision records
`INCLUDE`, `EXCLUDE` or `HOLD` and the reason. Incidental fuzzy/numeric matches
can be excluded when one corroborated explicit reference has precedence and no
independent conflict exists. HOLD does not mean confirmed or automatically
connected: explicit unverified or competing claims, active reviews, unresolved
bank relationships and repeated transaction IDs connect records for joint
review. Fuzzy or inferred references and identity-only possible capacity are
held without connecting components. They remain dependencies, not permissions
to allocate. Every decision has a `connects` flag and an `edge_index` into the
returned graph's `edges`; `boundary_dependencies` lists HOLDs crossing a group
boundary or reaching outside the selected records. Both affected groups include
the boundary decision and are held. Downstream orchestration must resolve or
jointly consider these dependencies before treating groups as independent. It
never invokes a model, creates a run, writes graph state, or applies a decision.
This diagnostic API is not connected to the reconciliation UI or execution path.

Size diagnostics include exact serialized user-content characters and full
request UTF-8 bytes for the current payload builder. The deliberately coarse
token estimate is the request byte count plus the configured output reservation;
it is not a provider tokenizer, a proven upper bound, or a guarantee that a
request fits. Groups exceeding a supplied budget are held intact. A group with
no visible blockers is only a candidate: separation never proves independence.
The projection does not comprehensively discover relationships outside the two
selected imports, and unresolved or undiscovered dependencies can cross groups.
Do not use this output to send requests or commit allocations.

Run `python benchmark_shadow.py LedgerLens_V2_Bigger_Badder_Better` to compare
the preceding policy (union INCLUDE and HOLD) with this policy on the same
complete-mapping import. Ground truth is loaded after planning and is used only
to report candidate discovery and group co-location; this is not an AI or
allocation-accuracy benchmark. IDs in this particular fixture are unique; a
different fixture with repeated IDs needs a more expressive truth key.

On the complete synthetic fixture the preceding policy joins all 1,200 records.
Its 8,609 HOLDs include 6,694 fuzzy narration matches, 290 numeric inferred
matches, 25 unverified exact references, 1,579 possible shared-capacity edges,
and 21 unresolved bank links. For example TXN-0001's narration INV-0001 also
fuzzily matches INV-0002 and INV-0003; TXN-0291's identifier numerically
suggests INV-0291; and TXN-0001 has a same-customer possibility for INV-0072.
These observations do not establish allocation, but remain inspectable. The
revised policy yields 441 components, largest 6 records, while preserving all
730 fixture truth pairs. All 441 components remain held because of unresolved
boundaries or other blockers: this is a substantial reduction in mandatory
connectivity, not evidence that independent allocation can safely proceed.

Outputs include source references, audit information and potentially sensitive
financial evidence. Callers should handle them like the underlying ledger.
