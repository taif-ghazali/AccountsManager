"""Conservative reference-based allocation proposals and exception review.

Source text is untrusted. Only references resolved against imported invoice IDs
can cause allocations; all financial writes go through matching.confirm_allocation.
"""
import json
import re
import uuid
from datetime import date, timedelta, datetime, timezone
from decimal import Decimal, InvalidOperation

from allocation_balances import balances
from matching import confirm_allocation, contains_identifier, payment_context, records, text


def _audit(db, batches, event):
    now = datetime.now(timezone.utc).isoformat()
    for batch in set(batches):
        db.execute('INSERT INTO audit VALUES (?,?,?,?)', (str(uuid.uuid4()), batch, now, json.dumps(event)))


def run(db, invoice_batch, bank_batch, lookback=30, lookahead=180):
    """Resolve explicit references and execute safe proposals; persist exceptions."""
    if type(lookback) is not int or type(lookahead) is not int or min(lookback, lookahead) < 0:
        raise ValueError('Date windows must be non-negative whole days.')
    invoices, banks = records(db, invoice_batch, 'invoice'), records(db, bank_batch, 'bank')
    ivals = {r['id']: json.loads(r['normalized']) for r in invoices}
    bvals = {r['id']: json.loads(r['normalized']) for r in banks}
    ibal = {r['id']: r for r in balances(db, invoice_batch)}
    bbal = {r['id']: r for r in balances(db, bank_batch)}
    result = {'executed': [], 'review': [], 'rejected': []}
    for bank in banks:
        b = bvals[bank['id']]
        narrative = b.get('narration') or b.get('description') or ''
        matches = [r for r in invoices if ivals[r['id']].get('invoice_number') and
                   contains_identifier(ivals[r['id']]['invoice_number'], narrative)]
        # Capture conventional unresolved invoice IDs without guessing a relationship.
        found = set(re.findall(r'(?i)(?<!\w)INV[-_/ ]?\d+[\w-]*(?!\w)', narrative))
        unresolved = [ref for ref in found if not any(text(ivals[r['id']].get('invoice_number')) == text(ref) for r in matches)]
        if not matches and not unresolved:
            continue
        if bank['id'] not in bbal or not bbal[bank['id']]['valid'] or not bank['accepted']:
            result['rejected'].append({'bank': bank['id'], 'reason': 'Invalid or unavailable payment amount'})
            continue
        payment = bbal[bank['id']]['remaining']
        initial_payment = payment
        if payment <= 0:
            continue
        duplicate_refs = {text(ivals[r['id']]['invoice_number']) for r in matches
                          if sum(text(ivals[x['id']]['invoice_number']) == text(ivals[r['id']]['invoice_number']) for x in matches) > 1}
        split_total = sum((ibal[r['id']]['remaining'] for r in matches if r['id'] in ibal), Decimal(0))
        split_parties = {text(ivals[r['id']].get('counterparty')) for r in matches}
        for invoice in [*matches, *([None] if unresolved else [])]:
            i = ivals[invoice['id']] if invoice else {}
            ref = i.get('invoice_number') if invoice else ', '.join(sorted(unresolved))
            if invoice and db.execute("SELECT 1 FROM allocation WHERE invoice_record_id=? AND bank_record_id=?", (invoice['id'], bank['id'])).fetchone():
                continue
            previous = db.execute('SELECT status FROM allocation_review WHERE invoice_batch=? AND bank_record_id=? AND reference=?', (invoice_batch, bank['id'], ref)).fetchone()
            if previous and previous['status'] in ('rejected', 'approved'):
                continue
            reasons = []
            if not invoice:
                reasons.append('Unresolved invoice reference')
            elif text(ref) in duplicate_refs:
                reasons.append('Invoice reference matches multiple records')
            elif invoice['id'] not in ibal or not ibal[invoice['id']]['valid'] or not invoice['accepted']:
                reasons.append('Invoice is not eligible or has no valid balance')
            if unresolved and invoice:
                reasons.append('Payment also contains an unresolved invoice reference')
            if len(matches) > 1 and split_total != initial_payment:
                reasons.append('Payment distribution across invoices is ambiguous')
            if len(matches) > 1 and (len(split_parties) != 1 or '' in split_parties):
                reasons.append('Payment references invoices with different or missing counterparties')
            if invoice:
                party = b.get('counterparty') or b.get('payer_name')
                if not party or not i.get('counterparty'):
                    reasons.append('Counterparty is missing')
                elif text(party) != text(i['counterparty']):
                    reasons.append('Counterparty mismatch')
                if b.get('currency') != i.get('currency'):
                    reasons.append('Currency mismatch')
                try:
                    signed = Decimal(str(b.get('signed_amount')))
                    if not signed.is_finite() or not signed or (i.get('direction') == 'receivable') != (signed > 0) or i.get('direction') not in ('receivable', 'payable'):
                        raise ValueError()
                except (InvalidOperation, ValueError):
                    result['rejected'].append({'bank': bank['id'], 'invoice': invoice['id'], 'reason': 'Invalid payment direction or amount'})
                    continue
                try:
                    anchor = date.fromisoformat(i['invoice_date'])
                    dates = [date.fromisoformat(b[f]) for f in ('transaction_date', 'value_date') if b.get(f)]
                    if not b.get('transaction_date') or not any(anchor - timedelta(days=lookback) <= d <= anchor + timedelta(days=lookahead) for d in dates):
                        reasons.append('Outside configured date window')
                except (ValueError, TypeError, KeyError, OverflowError):
                    reasons.append('Invalid or missing invoice or payment date')
                if invoice['id'] in ibal:
                    problem, _ = payment_context(i, b, ibal[invoice['id']]['original'])
                    if problem:
                        reasons.append(problem)
            amount = min(payment, ibal[invoice['id']]['remaining']) if invoice and invoice['id'] in ibal else None
            if amount is not None and amount <= 0:
                continue
            if previous and not reasons:
                reasons.append('Previously flagged proposal requires a review decision')
            if not reasons:
                try:
                    allocation = confirm_allocation(db, invoice['id'], bank['id'], amount, lookback, lookahead,
                                                    evidence_override={'method': 'explicit invoice reference', 'reference': ref, 'automatic': True})
                except ValueError as error:
                    reasons.append('Financial validation failed: ' + str(error))
                else:
                    result['executed'].append(allocation)
                    payment -= amount
                    ibal[invoice['id']]['remaining'] -= amount
                    continue
            review_id = str(uuid.uuid4())
            db.execute('''INSERT INTO allocation_review VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(invoice_batch, bank_record_id, reference) DO UPDATE SET
                amount_decimal=excluded.amount_decimal, reasons=excluded.reasons
                WHERE allocation_review.status='pending' ''',
                (review_id, invoice_batch, bank_batch, invoice['id'] if invoice and text(ref) not in duplicate_refs else None, bank['id'], ref,
                 str(amount) if amount is not None else None, json.dumps(reasons), 'pending'))
            _audit(db, (invoice_batch, bank_batch), {'event': 'Allocation requires review', 'reference': ref, 'reasons': reasons})
            db.commit()
            result['review'].append(ref)
    return result


def decide(db, review_id, decision, amount=None, lookback=30, lookahead=180):
    from review_authorization import require_reviewer
    actor = require_reviewer()
    row = db.execute("SELECT * FROM allocation_review WHERE id=? AND status='pending'", (review_id,)).fetchone()
    if not row or decision not in ('approved', 'rejected'):
        raise ValueError('Review is no longer pending or the decision is invalid.')
    if decision == 'approved':
        if not row['invoice_record_id']:
            raise ValueError('An unresolved reference cannot be allocated; use manual allocation after resolving it.')
        confirm_allocation(db, row['invoice_record_id'], row['bank_record_id'], amount or row['amount_decimal'],
                           lookback, lookahead, allow_outside_window=True,
                           evidence_override={'review_id': review_id, 'reasons': json.loads(row['reasons'])}, review_id=review_id)
        return
    try:
        db.execute('BEGIN IMMEDIATE')
        cursor = db.execute('''UPDATE allocation_review SET status='rejected' WHERE id=? AND status='pending'
            AND COALESCE((SELECT s.scope_id FROM ai_review_scope s WHERE s.review_id=allocation_review.id),'legacy')=
                COALESCE((SELECT sc.scope_id FROM ai_run_scope sc JOIN ai_allocation_run run ON run.id=sc.run_id
                    WHERE run.invoice_batch=allocation_review.invoice_batch AND run.bank_batch=allocation_review.bank_batch
                    AND run.proposals_json IS NOT NULL ORDER BY sc.rowid DESC LIMIT 1),'legacy')''', (review_id,))
        if cursor.rowcount != 1:
            raise ValueError('Review is no longer pending.')
        _audit(db, (row['invoice_batch'], row['bank_batch']), {'event': 'Allocation review rejected', 'review_id': review_id, 'actor': actor})
        db.commit()
    except BaseException:
        db.rollback()
        raise


def withdraw_rejection(db, review_id):
    """Withdraw a user's rejection for this pair, preserving all decisions in audit."""
    from review_authorization import require_reviewer
    actor = require_reviewer()
    if db.in_transaction:
        raise ValueError('Finish the current transaction before withdrawing a rejection.')
    try:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('''SELECT ar.* FROM allocation_review ar
            JOIN batch ib ON ib.id=ar.invoice_batch JOIN batch bb ON bb.id=ar.bank_batch
            WHERE ar.id=? AND ar.status='rejected' AND ib.workspace_id='local' AND bb.workspace_id='local' ''', (review_id,)).fetchone()
        if not row:
            raise ValueError('This rejection is no longer available. Refresh and try again.')
        scope_row = db.execute('SELECT scope_id FROM ai_review_scope WHERE review_id=?', (review_id,)).fetchone()
        scope_id = scope_row['scope_id'] if scope_row else 'legacy'
        if row['invoice_record_id'] is None:
            reviews = db.execute('''SELECT ar.id FROM allocation_review ar LEFT JOIN ai_review_scope s ON s.review_id=ar.id
                WHERE ar.invoice_batch=? AND ar.bank_batch=? AND COALESCE(s.scope_id,'legacy')=?
                AND ar.invoice_record_id IS NULL AND ar.bank_record_id=? AND ar.reference=? AND ar.status='rejected' ''',
                (row['invoice_batch'], row['bank_batch'], scope_id, row['bank_record_id'], row['reference'])).fetchall()
        else:
            reviews = db.execute('''SELECT ar.id FROM allocation_review ar LEFT JOIN ai_review_scope s ON s.review_id=ar.id
                WHERE ar.invoice_batch=? AND ar.bank_batch=? AND COALESCE(s.scope_id,'legacy')=?
                AND ar.invoice_record_id=? AND ar.bank_record_id=? AND ar.status='rejected' ''',
                (row['invoice_batch'], row['bank_batch'], scope_id, row['invoice_record_id'], row['bank_record_id'])).fetchall()
        ids = [review['id'] for review in reviews]
        for item in ids:
            db.execute("UPDATE allocation_review SET status='withdrawn' WHERE id=? AND status='rejected'", (item,))
        _audit(db, (row['invoice_batch'], row['bank_batch']),
               {'event': 'Allocation rejection withdrawn', 'review_ids': ids,
                'actor': actor,
                'invoice_record_id': row['invoice_record_id'], 'bank_record_id': row['bank_record_id'],
                'reference': row['reference']})
        db.commit()
        return len(ids)
    except BaseException:
        db.rollback()
        raise
