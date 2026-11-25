# Allocation decision policy and legacy pathways

The workbench's AI reconciliation first validates the response and financial
amounts. For a connected group containing a multi-invoice payment, the AI
workflow evaluates the complete distribution, grounded model evidence, confidence
and applicable decisions. A complete explicit distribution can be confirmed
only through `matching.confirm_allocation_group`, which rebuilds the financial
and evidence context and checks all decisions under a write lock before committing
all edges together. Incomplete, conflicting or cross-customer distributions remain
in review. Fresh and Continue use the same checks with different decision scopes.

`allocation_eligibility.plan_financial_group` describes financial capacity;
`assess_edge` and `assess_distribution_evidence` check supporting evidence;
`automatic_approval` records the separate financial, evidence and approval result.
AI-specific confidence and citation checks remain required. The database enforces
amount limits and uniqueness for every allocation write.

The following older entry points remain separate and should not be used to enable
new deterministic automatic reconciliation:

* `allocation_intelligence.run` is a legacy deterministic reconciliation service
  with its own review and matching policy. It is not called by the workbench's AI
  reconciliation buttons. Deprecate or migrate it in a separate change after
  mapping its historical decisions to scoped reviews; this iteration preserves it.
* `matching.execute` is a legacy deterministic one-to-one execution API, not
  exposed by the workbench reconciliation buttons. Deprecate or migrate separately
  after preserving its candidate policy and audit contract.
* `matching.confirm_allocation` and `allocation_intelligence.decide` also serve
  explicit manual confirmation and review approval. Their override behavior is
  intentionally isolated: a user may resolve an evidence or identity exception.
  Database financial constraints and duplicate protection still apply.
* `matching.deallocate` reverses an existing allocation and is not an approval path.

The workbench enables an experimental deterministic routing switch by default for local development; users can switch it off.
It uses the existing atomic group validation and retains unresolved cases for AI or
review; it is not production-ready. Automatic multi-invoice approval in the AI
workflow is limited to complete explicit
remittance distributions and is committed atomically. Other AI proposals continue
through their existing individual review flow. Legacy services do not yet share the
full approval policy, and parity has only been demonstrated for tested entry points.

Bank source status is a hard allocation constraint: pending, reversed, cancelled and unsupported explicit statuses block allocation. Missing, null and blank statuses remain eligible subject to other checks, including on historical records; their source status is not changed. Reversing an allocation does not change source transaction status.

Explicit duplicate and reversal source links are resolved against records in the same workspace and compatible account and currency context. Duplicate and reversal entries and original transactions referenced by a compatible reversal are blocked by the shared eligibility checks and database guard. Missing, conflicting, self-referential, chained or multiply referenced links are held for review. Confirmed bank reversals reverse active allocations with audit history; uncertain relationships leave existing allocations unchanged and create an audit review event.
