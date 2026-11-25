"""Calculate allocation capacity without changing imported financial records."""
import json
from decimal import Decimal, InvalidOperation, localcontext


def balances(db, batch_id):
    """Return balances for usable records, including allocations in other batches.

    Proposed allocations reserve capacity, consistent with the current matching
    and correction rules. Reversed allocations do not consume capacity.
    """
    rows = db.execute('''SELECT r.id, r.row_number, r.normalized, b.kind
                         FROM record r JOIN batch b ON b.id=r.batch_id
                         WHERE r.batch_id=? AND r.accepted=1
                           AND b.workspace_id='local' ''', (batch_id,)).fetchall()
    active_by_record = {}
    for allocation in db.execute("""SELECT r.id AS record_id, a.amount_decimal, a.currency
        FROM record r JOIN batch b ON b.id=r.batch_id JOIN allocation a
          ON (b.kind='invoice' AND a.invoice_record_id=r.id)
          OR (b.kind='bank' AND a.bank_record_id=r.id)
        WHERE r.batch_id=? AND r.accepted=1 AND b.workspace_id='local'
          AND a.state IN ('proposed','confirmed')""", (batch_id,)):
        active_by_record.setdefault(allocation['record_id'], []).append(allocation)
    result = []
    for row in rows:
        data = json.loads(row['normalized'])
        basis = data.get('reconciliation_basis') or {}
        raw = (basis.get('value') if basis.get('state') == 'selected' else None) if row['kind'] == 'invoice' else data.get('signed_amount')
        try:
            original = Decimal(str(raw))
            if not original.is_finite() or original == 0 or (row['kind'] == 'invoice' and original < 0):
                continue
        except (InvalidOperation, ValueError, TypeError):
            continue
        original = original.copy_abs()
        active = active_by_record.get(row['id'], [])
        amounts = []
        valid = bool(data.get('currency'))
        for allocation in active:
            try:
                amount = Decimal(allocation['amount_decimal'])
                if not amount.is_finite() or amount <= 0 or allocation['currency'] != data.get('currency'):
                    valid = False
                else:
                    amounts.append(amount)
            except (InvalidOperation, ValueError, TypeError):
                valid = False
        # Decimal's default context can round large values or long fractional parts.
        values = [original, *amounts]
        precision = max(v.adjusted() for v in values) - min(v.as_tuple().exponent for v in values) + len(str(len(values))) + 3
        with localcontext() as context:
            context.prec = max(precision, 28)
            allocated = sum(amounts, Decimal(0))
            remaining = original - allocated
        if remaining < 0:
            valid = False
        result.append({'id': row['id'], 'row': row['row_number'], 'kind': row['kind'],
                       'identifier': data.get('invoice_number') or data.get('transaction_id') or data.get('reference'),
                       'counterparty': data.get('counterparty'),
                       'currency': data.get('currency'), 'original': original,
                       'allocated': allocated, 'remaining': remaining, 'valid': valid,
                       'settlement_status': ('needs investigation' if not valid else 'settled' if remaining == 0
                                             else 'partially settled' if allocated > 0 else 'unsettled')})
    return result
