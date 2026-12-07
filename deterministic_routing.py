"""Conservative opt-in deterministic routing for the workbench reconciliation."""
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from customer_identity import same_customer
from matching import validate_allocation_group


def plausible_invoice_ids(db, bank, invoices):
    """Keep exact references decisive; broaden only when no exact reference exists."""
    candidates = [c for c in bank.get('reference_candidates', []) if c['invoice_record_id'] in invoices]
    strong = {c['invoice_record_id'] for c in candidates if c['match'] in ('exact', 'normalized')}
    if strong:
        return strong
    result = {c['invoice_record_id'] for c in candidates}
    party = bank['normalized'].get('counterparty') or bank['normalized'].get('payer_name')
    for rid, inv in invoices.items():
        if inv['normalized'].get('currency') == bank['normalized'].get('currency') and same_customer(db, inv['normalized'].get('counterparty'), party):
            result.add(rid)
    return result


def dependent_invoice_ids(db, bank, invoices, planned_totals):
    """Find evidence-backed or uniquely capacity-constrained dependencies.

    Same-customer identity supplies AI context, not an invoice relationship.
    A reference-free payment can still compete when only one invoice is open
    for that customer and proposed allocations leave insufficient capacity.
    """
    candidates = [c for c in bank.get('reference_candidates', []) if c['invoice_record_id'] in invoices]
    strong = {c['invoice_record_id'] for c in candidates if c['match'] in ('exact', 'normalized')}
    if strong:
        return strong
    weak = {c['invoice_record_id'] for c in candidates if c['match'] in ('fuzzy', 'inferred')}
    if weak:
        return weak
    plausible = plausible_invoice_ids(db, bank, invoices)
    if len(plausible) == 1:
        invoice_id = next(iter(plausible))
        balance = Decimal(invoices[invoice_id]['balance']['remaining'])
        available = Decimal(bank['balance']['remaining']) if bank.get('balance') else Decimal(0)
        if planned_totals.get(invoice_id, Fraction(0)) + Fraction(available) > Fraction(balance):
            return {invoice_id}
    return set()


def pending_review_conflict(db, context, entries):
    """Return the blocker for a transaction-level pending/rejected review."""
    pending = {d['bank_record_id'] for d in context['previous_decisions']
               if d['invoice_record_id'] is None and d['status'] in ('pending', 'rejected')}
    if not pending:
        return None
    if pending & {e['bank_id'] for e in entries}:
        return 'A transaction-level unresolved review prevents automatic allocation.'
    invoices = {r['record_id']: r for r in context['invoices']
                if r['accepted'] and r['balance'] and r['balance']['valid'] and Decimal(r['balance']['remaining']) > 0}
    banks = {r['record_id']: r for r in context['transactions']}
    totals = {}
    for entry in entries:
        try:
            value = Decimal(str(entry['amount']))
            if not value.is_finite() or value <= 0:
                raise ValueError()
        except (InvalidOperation, ValueError, TypeError):
            raise ValueError('Invalid allocation amount.')
        totals[entry['invoice_id']] = totals.get(entry['invoice_id'], Fraction(0)) + Fraction(value)
    for bank_id in pending:
        bank = banks.get(bank_id)
        if bank and bank['accepted'] and bank['balance'] and bank['balance']['valid'] and Decimal(bank['balance']['remaining']) > 0:
            if set(totals) & dependent_invoice_ids(db, bank, invoices, totals):
                return 'A dependent transaction has an unresolved review.'
    return None


def plan_routes(db, context, lookback, lookahead, scope_id, *, diagnostics=None):
    diagnostics = {} if diagnostics is None else diagnostics
    invoices = {r['record_id']: r for r in context['invoices'] if r['accepted'] and r['balance'] and r['balance']['valid'] and Decimal(r['balance']['remaining']) > 0}
    banks = [r for r in context['transactions'] if r['accepted'] and r['balance'] and r['balance']['valid'] and Decimal(r['balance']['remaining']) > 0]
    edges, eligible_bank_ids, fallback, held_banks = [], set(), set(), set()
    for bank in banks:
        strong = [c for c in bank.get('reference_candidates', []) if c['match'] in ('exact','normalized')]
        pending_unresolved = any(d['bank_record_id'] == bank['record_id'] and d['invoice_record_id'] is None
                                 and d['status'] in ('pending', 'rejected') for d in context['previous_decisions'])
        if pending_unresolved or not strong or any(c['collision'] for c in strong) or bank.get('unrecognized_references') or bank.get('evidence_consistency', {}).get('problems'):
            fallback.add(bank['record_id']); continue
        distribution = bank.get('explicit_distribution')
        if len(strong) > 1 and not distribution:
            diagnostics[bank['record_id']] = 'Multiple explicit claims without a complete consistent distribution'
            fallback.add(bank['record_id']); continue
        local = []
        for candidate in strong:
            inv = invoices.get(candidate['invoice_record_id'])
            if not inv:
                local = []; break
            if distribution:
                amount = distribution['amounts'].get(inv['record_id'])
                if amount is None:
                    local = []; break
            else:
                amounts = {Decimal(x['amount']) for x in bank.get('evidence_consistency', {}).get('instructions', [])
                           if x['invoice_record_id'] == inv['record_id'] and x['amount'] is not None}
                if len(amounts) > 1:
                    local = []; break
                amount = str(next(iter(amounts)) if amounts else Decimal(bank['balance']['remaining']))
            local.append({'invoice_id':inv['record_id'], 'bank_id':bank['record_id'], 'amount':str(amount),
                          'evidence': {'method':'deterministic_reference', 'reference': candidate, 'automatic':True}})
        if local:
            edges.extend(local); eligible_bank_ids.add(bank['record_id'])
        else:
            fallback.add(bank['record_id'])
    planned_totals = {}
    for edge in edges:
        planned_totals[edge['invoice_id']] = planned_totals.get(edge['invoice_id'], Fraction(0)) + Fraction(Decimal(edge['amount']))
    # Do not claim exclusive capacity if unresolved payments could plausibly
    # compete for an invoice. Preserve the whole case for contextual processing.
    fallback_invoices = set()
    for bank in banks:
        if bank['record_id'] in fallback:
            fallback_invoices.update(dependent_invoice_ids(db, bank, invoices, planned_totals))
    for bank in banks:
        if bank['record_id'] in fallback and dependent_invoice_ids(db, bank, invoices, planned_totals) & set(planned_totals):
            held_banks.add(bank['record_id'])
    # Evaluate connected components independently, so an unresolved customer
    # does not block unrelated customers; never split payments sharing an invoice.
    remaining = set(range(len(edges)))
    kept = []
    approved_components = []
    eligible_bank_ids = set()
    while remaining:
        component = {remaining.pop()}
        inv_ids = {edges[i]['invoice_id'] for i in component}
        bank_ids = {edges[i]['bank_id'] for i in component}
        changed = True
        while changed:
            changed = False
            for i in list(remaining):
                if edges[i]['invoice_id'] in inv_ids or edges[i]['bank_id'] in bank_ids:
                    remaining.remove(i); component.add(i)
                    inv_ids.add(edges[i]['invoice_id']); bank_ids.add(edges[i]['bank_id'])
                    changed = True
        component_edges = [edges[i] for i in sorted(component)]
        if inv_ids & fallback_invoices:
            diagnostics.update(dict.fromkeys(bank_ids, 'Unresolved competing payment shares an invoice'))
            fallback.update(bank_ids)
            held_banks.update(bank_ids)
            continue
        try:
            validate_allocation_group(db, component_edges, lookback, lookahead, scope_id, context=context)
        except ValueError as error:
            diagnostics.update(dict.fromkeys(bank_ids, str(error)))
            fallback.update(bank_ids)
            held_banks.update(bank_ids)
            continue
        approved_components.append((component_edges, inv_ids, bank_ids))
    # A component that failed preflight becomes an unresolved payment too.
    # Recompute evidence-backed and unique-capacity dependencies until stable.
    while True:
        potential = set()
        for bank in banks:
            if bank['record_id'] in fallback:
                potential.update(dependent_invoice_ids(db, bank, invoices, planned_totals))
        rejected = [component for component in approved_components if component[1] & potential]
        if not rejected:
            break
        for component in rejected:
            diagnostics.update(dict.fromkeys(component[2], 'Competing payment failed preflight'))
            fallback.update(component[2])
            held_banks.update(component[2])
            approved_components.remove(component)
    for component_edges, _, bank_ids in approved_components:
        kept.extend(component_edges)
        eligible_bank_ids.update(bank_ids)
    edges = kept
    # All potential invoice candidates for unresolved payments are retained,
    # including known same-customer invoices for contextual payment descriptions.
    fallback_invoice_ids = set()
    for bank in banks:
        if bank['record_id'] in fallback:
            fallback_invoice_ids.update(plausible_invoice_ids(db, bank, invoices))
    model_banks = {b['record_id'] for b in banks if b['record_id'] in fallback} if fallback_invoice_ids else set()
    filtered = dict(context)
    filtered['invoices'] = [r for r in context['invoices'] if r['record_id'] in fallback_invoice_ids]
    filtered['transactions'] = [r for r in context['transactions'] if r['record_id'] in model_banks]
    filtered['previous_decisions'] = [d for d in context['previous_decisions'] if d['bank_record_id'] in model_banks]
    return {'edges':edges, 'resolved_banks':eligible_bank_ids, 'fallback_banks':model_banks,
            'unmatched_banks':fallback - model_banks, 'held_banks':held_banks, 'model_context':filtered, 'processed':len(banks), 'total_transactions':len(context['transactions'])}
