"""Read-only summaries of financial claims sharing invoice capacity."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation


def assess_claims(context):
    """Group payments by shared exact invoice claims and assess explicit totals.

    The assessment describes evidence only. It does not authorize allocation.
    """
    invoices = {r['record_id']: r for r in context['invoices']}
    claims = {}
    by_invoice = defaultdict(set)
    for bank in context['transactions']:
        references = {c['invoice_record_id'] for c in bank.get('reference_candidates', [])
                      if c['match'] in ('exact', 'normalized')}
        if not references:
            continue
        claims[bank['record_id']] = (bank, references)
        for invoice_id in references:
            by_invoice[invoice_id].add(bank['record_id'])
    remaining = set(claims)
    groups = []
    while remaining:
        pending = [remaining.pop()]
        bank_ids, invoice_ids = set(), set()
        while pending:
            bank_id = pending.pop()
            if bank_id in bank_ids:
                continue
            bank_ids.add(bank_id)
            for invoice_id in claims[bank_id][1]:
                invoice_ids.add(invoice_id)
                for other in by_invoice[invoice_id] & remaining:
                    remaining.remove(other)
                    pending.append(other)
        totals = defaultdict(Decimal)
        reasons = []
        for bank_id in sorted(bank_ids):
            bank, references = claims[bank_id]
            distribution = bank.get('explicit_distribution')
            if not distribution or set(distribution['amounts']) != references:
                reasons.append({'record_id': bank_id, 'reason': 'Complete explicit distribution is unavailable'})
                continue
            for invoice_id, raw in distribution['amounts'].items():
                try:
                    amount = Decimal(str(raw))
                    if not amount.is_finite() or amount <= 0:
                        raise ValueError()
                    totals[invoice_id] += amount
                except (InvalidOperation, TypeError, ValueError):
                    reasons.append({'record_id': bank_id, 'reason': 'Invalid distribution amount'})
        for invoice_id, total in totals.items():
            invoice = invoices.get(invoice_id)
            try:
                capacity = Decimal(invoice['balance']['remaining'])
                if not capacity.is_finite() or total > capacity:
                    reasons.append({'record_id': invoice_id, 'reason': 'Aggregate claims exceed remaining capacity'})
            except (TypeError, KeyError, InvalidOperation):
                reasons.append({'record_id': invoice_id, 'reason': 'Invoice capacity is unavailable'})
        groups.append({'bank_record_ids': sorted(bank_ids), 'invoice_record_ids': sorted(invoice_ids),
                       'explicit_totals': {key: str(value) for key, value in sorted(totals.items())},
                       'review_reasons': reasons})
    return sorted(groups, key=lambda group: group['bank_record_ids'])
