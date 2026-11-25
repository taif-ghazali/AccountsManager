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
It also links repeated transaction IDs and groups shared party context. It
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

Outputs include source references, audit information and potentially sensitive
financial evidence. Callers should handle them like the underlying ledger.
