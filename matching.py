"""Deterministic, conservative one-to-one reconciliation of imported records."""
from record_schema import bank_status_allows_allocation
from bank_relationships import bank_relationship_state
import json
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from reconciliation import difference


def text(value):
    return re.sub(r'[^\w]+', '', str(value or '').casefold(), flags=re.UNICODE)


def contains_identifier(identifier, value):
    """Match whole identifiers while allowing punctuation within them."""
    parts = re.findall(r'[^\W_]+', str(identifier or '').casefold())
    if not parts or len(''.join(parts)) < 4:
        return False
    pattern = r'(?<!\w)' + r'[\W_]*'.join(map(re.escape, parts)) + r'(?!\w)'
    return bool(re.search(pattern, str(value or '').casefold()))


def records(db, batch, kind):
    if not db.execute("SELECT 1 FROM batch WHERE id=? AND kind=? AND workspace_id='local'", (batch, kind)).fetchone():
        raise ValueError('Select an imported dataset of the correct type.')
    return [dict(row) for row in db.execute('SELECT * FROM record WHERE batch_id=? ORDER BY row_number', (batch,))]


def payment_context(invoice, bank, amount):
    """Assess reported observations at their cutoff without changing the basis."""
    values = {field: invoice.get(field) for field in ('reported_paid', 'reported_outstanding')}
    if all(value is None for value in values.values()):
        return None, 'No reported payment observations'
    codes = {item.get('code') for item in invoice.get('diagnostics', [])}
    if codes.intersection({'reconciliation_mismatch', 'reconciliation_exceeds_basis'}):
        return 'Reported payment observations conflict with the basis', None
    try:
        paid = Decimal(str(values['reported_paid'])) if values['reported_paid'] is not None else None
        outstanding = Decimal(str(values['reported_outstanding'])) if values['reported_outstanding'] is not None else None
        if any(not v.is_finite() or v < 0 for v in (paid, outstanding) if v is not None):
            raise ValueError()
        cutoff = date.fromisoformat(invoice['balance_as_of_date'])
        booking = date.fromisoformat(bank['transaction_date'])
        value_date = date.fromisoformat(bank['value_date']) if bank.get('value_date') else booking
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return 'Payment observations require a valid cutoff and values', None
    tolerance = Decimal('0.01')
    if any(difference(amount, value) > tolerance for value in (paid, outstanding) if value is not None):
        return 'Reported payment observations exceed the basis', None
    if paid is not None and outstanding is not None and difference(amount, paid, outstanding).copy_abs() > tolerance:
        return 'Reported payment observations conflict with the basis', None
    if (booking <= cutoff) != (value_date <= cutoff):
        return 'Bank dates straddle the balance cutoff', None
    if booking <= cutoff:
        if paid is None or difference(amount, paid) < -tolerance:
            return 'Reported paid does not establish coverage at cutoff', None
    elif outstanding is None or difference(amount, outstanding) < -tolerance:
        return 'Reported outstanding does not establish coverage at cutoff', None
    return None, f'Reported observations consistent with cutoff {cutoff.isoformat()}'


def inspect(db, invoice_batch, bank_batch, lookback=30, lookahead=180):
    if not isinstance(lookback, int) or not isinstance(lookahead, int) or lookback < 0 or lookahead < 0:
        raise ValueError('Date windows must be non-negative whole days.')
    from allocation_balances import balances
    invoices = records(db, invoice_batch, 'invoice')
    banks = records(db, bank_batch, 'bank')
    invoice_balances = {item['id']: item for item in balances(db, invoice_batch)}
    bank_balances = {item['id']: item for item in balances(db, bank_batch)}
    active_pairs = {(row[0], row[1]) for row in db.execute(
        "SELECT invoice_record_id, bank_record_id FROM allocation WHERE state IN ('proposed','confirmed')")}
    ineligible = []
    eligible = {'invoice': [], 'bank': []}
    for kind, rows, bal_map in [('invoice', invoices, invoice_balances), ('bank', banks, bank_balances)]:
        for row in rows:
            n = json.loads(row['normalized'])
            reasons = []
            if not row['accepted']:
                reasons.append('Import validation failed')
            bal = bal_map.get(row['id'])
            if bal is not None:
                if not bal['valid']:
                    reasons.append('Balance is invalid')
                elif bal['remaining'] <= 0:
                    reasons.append('Already allocated')
            if not n.get('currency'):
                reasons.append('Currency missing')
            if kind == 'invoice':
                basis = n.get('reconciliation_basis') or {}
                value = basis.get('value') if basis.get('state') == 'selected' else None
                if n.get('direction') not in ('receivable', 'payable'):
                    reasons.append('Invoice direction missing')
                if not (n.get('invoice_number') or n.get('reference') or n.get('counterparty') or n.get('external_id')):
                    reasons.append('Identifying information missing')
                date_value = n.get('invoice_date')
                if not date_value:
                    reasons.append('Invoice date missing')
            else:
                if not bank_status_allows_allocation(n):
                    reasons.append('Source transaction status prevents allocation or requires review')
                reasons.extend(bank_relationship_state(db, row['id'])['blockers'])
                value = n.get('signed_amount')
                date_value = n.get('transaction_date')
                if not date_value:
                    reasons.append('Transaction date missing')
            try:
                amount = Decimal(str(value))
                if not amount.is_finite() or amount == 0 or (kind == 'invoice' and amount < 0):
                    raise ValueError()
            except (InvalidOperation, ValueError):
                amount = None
                reasons.append('Amount missing or invalid')
            if kind == 'bank' and n.get('value_date'):
                try:
                    date.fromisoformat(n['value_date'])
                except (ValueError, TypeError):
                    reasons.append('Value date invalid')
            if date_value:
                try:
                    date.fromisoformat(date_value)
                except (ValueError, TypeError):
                    reasons.append('Date invalid')
            item = {'id': row['id'], 'row': row['row_number'], 'data': n, 'amount': amount,
                    'remaining': bal['remaining'] if bal is not None else amount,
                    'allocated': bal['allocated'] if bal is not None else Decimal(0),
                    'settlement_status': bal['settlement_status'] if bal is not None else 'unsettled'}
            if bal is not None and bal['valid'] and bal['remaining'] > 0 and amount is not None:
                item['amount'] = -bal['remaining'] if amount < 0 else bal['remaining']
            if reasons:
                ineligible.append({'type': kind, 'id': row['id'], 'row': row['row_number'], 'reasons': reasons})
            else:
                eligible[kind].append(item)
    candidates = []
    conflicts = []
    for invoice in eligible['invoice']:
        i = invoice['data']
        for bank in eligible['bank']:
            if (invoice['id'], bank['id']) in active_pairs:
                continue
            b = bank['data']
            if invoice['amount'] != bank['amount'].copy_abs() or i['currency'] != b['currency']:
                continue
            if (i['direction'] == 'receivable') != (bank['amount'] > 0):
                continue
            anchor = date.fromisoformat(i['invoice_date'])
            dates = {field: date.fromisoformat(b[field]) for field in ('transaction_date', 'value_date') if b.get(field)}
            qualifying = [field for field, value in dates.items()
                          if anchor - timedelta(days=lookback) <= value <= anchor + timedelta(days=lookahead)]
            if not qualifying:
                continue
            refs = [i.get('invoice_number'), i.get('reference'), i.get('external_id')]
            narration = b.get('narration', b.get('description'))
            bank_text = [b.get('reference'), narration, b.get('transaction_id')]
            reference_match = any(contains_identifier(ref, field) for ref in refs for field in bank_text)
            party = i.get('counterparty')
            party_match = any(contains_identifier(party, field) for field in [b.get('counterparty'), *bank_text])
            if not reference_match and not party_match:
                continue
            evidence = []
            if reference_match:
                evidence.append('Invoice reference found in bank details')
            if party_match:
                evidence.append('Counterparty found in bank details')
            problem = None
            if party and b.get('counterparty') and text(party) != text(b['counterparty']):
                problem = 'Structured counterparties differ'
            labelled = re.findall(r'\b(?:invoice|inv)\s*(?:number|no\.?|#)\s*[:#-]?\s*([\w-]+)',
                                  str(narration or ''), flags=re.IGNORECASE)
            if labelled and i.get('invoice_number') and not any(
                    text(reference) == text(i['invoice_number']) for reference in labelled):
                problem = 'Bank description specifies a different invoice number'
            payment_problem, payment_evidence = payment_context(i, b, invoice['amount'])
            problem = problem or payment_problem
            evidence.extend(['Exact amount', 'Currency and direction agree',
                             f"Date window {lookback} days before / {lookahead} days after; qualifying: {', '.join(qualifying)}",
                             payment_evidence or payment_problem])
            candidate = {'invoice': invoice, 'bank': bank, 'evidence': evidence,
                         'policy': {'version': 2, 'lookback_days': lookback, 'lookahead_days': lookahead,
                                    'invoice_date': i.get('invoice_date'), 'due_date': i.get('due_date'),
                                    'transaction_date': b.get('transaction_date'), 'value_date': b.get('value_date'),
                                    'reported_paid': i.get('reported_paid'), 'reported_outstanding': i.get('reported_outstanding'),
                                    'balance_as_of_date': i.get('balance_as_of_date'),
                                    'invoice_identity': {field: i.get(field) for field in ('invoice_number', 'reference', 'external_id', 'counterparty')},
                                    'bank_identity': {**{field: b.get(field) for field in ('transaction_id', 'reference', 'description', 'counterparty')}, 'narration': narration},
                                    'invoice_source': i.get('source'), 'bank_source': b.get('source')}}
            if problem:
                candidate['reason'] = problem
                conflicts.append(candidate)
            else:
                candidates.append(candidate)
    competing = candidates + conflicts
    counts_i = {item['id']: sum(c['invoice']['id'] == item['id'] for c in competing) for item in eligible['invoice']}
    counts_b = {item['id']: sum(c['bank']['id'] == item['id'] for c in competing) for item in eligible['bank']}
    matches = [c for c in candidates if counts_i[c['invoice']['id']] == counts_b[c['bank']['id']] == 1]
    ambiguous = [c for c in candidates if c not in matches]
    matched_i = {c['invoice']['id'] for c in matches}
    matched_b = {c['bank']['id'] for c in matches}
    return {'eligible': eligible, 'ineligible': ineligible, 'matches': matches, 'ambiguous': ambiguous, 'conflicts': conflicts,
            'unmatched_invoices': [i for i in eligible['invoice'] if i['id'] not in matched_i],
            'unmatched_banks': [b for b in eligible['bank'] if b['id'] not in matched_b]}


def allocations(db, invoice_batch, bank_batch):
    return [dict(row) for row in db.execute('''SELECT a.*, e.evidence, i.row_number AS invoice_row,
        b.row_number AS bank_row FROM allocation a
        JOIN record i ON i.id=a.invoice_record_id JOIN record b ON b.id=a.bank_record_id
        LEFT JOIN allocation_evidence e ON e.allocation_id=a.id
        WHERE i.batch_id=? AND b.batch_id=? AND a.state='confirmed' ORDER BY i.row_number''',
        (invoice_batch, bank_batch))]


def reverse_allocation_in_transaction(db, allocation_id, record_id, now, reason=None):
    """Reverse an active allocation inside the caller's transaction with audit evidence."""
    row = db.execute('''SELECT a.*, i.batch_id AS invoice_batch, b.batch_id AS bank_batch,
                        e.evidence FROM allocation a
                        JOIN record i ON i.id=a.invoice_record_id
                        JOIN record b ON b.id=a.bank_record_id
                        LEFT JOIN allocation_evidence e ON e.allocation_id=a.id
                        WHERE a.id=? AND a.workspace_id='local'
                          AND a.state IN ('proposed','confirmed')
                          AND (a.invoice_record_id=? OR a.bank_record_id=?)''',
                     (allocation_id, record_id, record_id)).fetchone()
    if not row:
        raise ValueError('This allocation is no longer active for the selected record. Refresh and try again.')
    db.execute("UPDATE allocation SET state='reversed' WHERE id=?", (allocation_id,))
    event = {'event': 'Allocation deallocated', 'allocation_id': row['id'],
             'previous_state': row['state'], 'invoice_record_id': row['invoice_record_id'],
             'bank_record_id': row['bank_record_id'], 'amount_decimal': row['amount_decimal'],
             'currency': row['currency'], 'evidence': row['evidence']}
    if reason:
        event['reason'] = reason
    for batch in {row['invoice_batch'], row['bank_batch']}:
        db.execute('INSERT INTO audit VALUES (?,?,?,?)', (str(uuid.uuid4()), batch, now, json.dumps(event)))


def deallocate(db, allocation_id, record_id):
    """Reverse one active allocation, retaining its evidence and audit history."""
    if db.in_transaction:
        raise ValueError('Finish the current transaction before deallocating.')
    try:
        db.execute('BEGIN IMMEDIATE')
        reverse_allocation_in_transaction(db, allocation_id, record_id, datetime.now(timezone.utc).isoformat())
        db.commit()
    except BaseException:
        db.rollback()
        raise


def manual_deallocate(db, allocation_id, record_id):
    """Authorize and audit a reviewer-initiated reversal atomically."""
    from review_authorization import require_reviewer
    actor = require_reviewer()
    if db.in_transaction:
        raise ValueError('Finish the current transaction before deallocating.')
    try:
        db.execute('BEGIN IMMEDIATE')
        now = datetime.now(timezone.utc).isoformat()
        reverse_allocation_in_transaction(db, allocation_id, record_id, now)
        rows = db.execute('''SELECT i.batch_id AS invoice_batch, b.batch_id AS bank_batch FROM allocation a
                             JOIN record i ON i.id=a.invoice_record_id JOIN record b ON b.id=a.bank_record_id
                             WHERE a.id=?''', (allocation_id,)).fetchone()
        event = json.dumps({'event':'Reviewer reversed allocation','allocation_id':allocation_id,'actor':actor})
        for batch in {rows['invoice_batch'], rows['bank_batch']}:
            db.execute('INSERT INTO audit VALUES (?,?,?,?)', (str(uuid.uuid4()), batch, now, event))
        db.commit()
    except BaseException:
        db.rollback()
        raise


def manual_confirm_allocation(db, invoice_id, bank_id, amount, lookback=30, lookahead=180):
    """Authorize an explicit reviewer-selected allocation."""
    from review_authorization import require_reviewer
    actor = require_reviewer()
    return confirm_allocation(db, invoice_id, bank_id, amount, lookback, lookahead,
                              evidence_override={'method':'reviewer_manual', 'actor':actor})


def evidence_only_review(reasons):
    """Recognize reviews caused solely by the superseded evidence verifier."""
    try:
        items = json.loads(reasons)
        blockers = [item for item in items if isinstance(item, str) and not item.startswith(('AI explanation:', 'AI evidence:'))]
        return (isinstance(items, list) and len(items) == sum(isinstance(item, str) for item in items)
                and 'AI evidence could not be verified in the source records' in blockers
                and all(item in ('AI evidence could not be verified in the source records',
                                 'Previously flagged proposal requires a review decision') for item in blockers))
    except (ValueError, TypeError):
        return False


def confirm_allocation(db, invoice_id, bank_id, amount, lookback=30, lookahead=180, *, allow_outside_window=False, evidence_override=None, review_id=None, supersede_evidence_reviews=False, decision_scope='legacy', _group_transaction=False):
    """Confirm one user-selected allocation, validating it again under a write lock."""
    reviewer = None
    if review_id:
        from review_authorization import require_reviewer
        reviewer = require_reviewer()
        evidence_override = {**(evidence_override or {}), 'actor': reviewer}
    if db.in_transaction != _group_transaction:
        raise ValueError('Finish the current transaction before allocating.')
    if type(lookback) is not int or type(lookahead) is not int or min(lookback, lookahead) < 0:
        raise ValueError('Date windows must be non-negative whole days.')
    try:
        value = Decimal(str(amount))
        if not value.is_finite() or value <= 0:
            raise ValueError()
    except (ValueError, InvalidOperation):
        raise ValueError('Enter a positive finite allocation amount.')
    try:
        if not _group_transaction:
            db.execute('BEGIN IMMEDIATE')
        if review_id and not db.execute('''SELECT 1 FROM allocation_review ar LEFT JOIN ai_review_scope s ON s.review_id=ar.id
            WHERE ar.id=? AND ar.status='pending' AND ar.invoice_record_id=? AND ar.bank_record_id=?
            AND COALESCE(s.scope_id,'legacy')=COALESCE((SELECT sc.scope_id FROM ai_run_scope sc
                JOIN ai_allocation_run run ON run.id=sc.run_id WHERE run.invoice_batch=ar.invoice_batch
                AND run.bank_batch=ar.bank_batch AND run.proposals_json IS NOT NULL ORDER BY sc.rowid DESC LIMIT 1),'legacy')''',
            (review_id, invoice_id, bank_id)).fetchone():
            raise ValueError('Review is no longer pending.')
        superseded = []
        if supersede_evidence_reviews:
            unresolved = db.execute("""SELECT 1 FROM allocation_review ar LEFT JOIN ai_review_scope s ON s.review_id=ar.id
                WHERE ar.bank_record_id=? AND ar.invoice_record_id IS NULL AND ar.status IN ('pending','rejected')
                  AND COALESCE(s.scope_id,'legacy')=? LIMIT 1""", (bank_id, decision_scope)).fetchone()
            if unresolved:
                raise ValueError('A transaction-level unresolved review prevents automatic allocation.')
            if not _group_transaction:
                from ai_allocation import build_context
                from deterministic_routing import pending_review_conflict
                batch_rows = [db.execute('SELECT batch_id FROM record WHERE id=?', (rid,)).fetchone()
                              for rid in (invoice_id, bank_id)]
                if all(batch_rows):
                    has_unresolved = db.execute('''SELECT 1 FROM allocation_review ar LEFT JOIN ai_review_scope s ON s.review_id=ar.id
                        WHERE ar.invoice_batch=? AND ar.bank_batch=? AND ar.invoice_record_id IS NULL
                          AND ar.status IN ('pending','rejected') AND COALESCE(s.scope_id,'legacy')=? LIMIT 1''',
                        (batch_rows[0]['batch_id'], batch_rows[1]['batch_id'], decision_scope)).fetchone()
                    if has_unresolved:
                        context = build_context(db, batch_rows[0]['batch_id'], batch_rows[1]['batch_id'], lookback, lookahead, decision_scope)
                        blocker = pending_review_conflict(db, context, [{'invoice_id':invoice_id, 'bank_id':bank_id, 'amount':value}])
                        if blocker:
                            raise ValueError(blocker)
            reviews = db.execute("SELECT ar.id,ar.status,ar.reasons FROM allocation_review ar LEFT JOIN ai_review_scope s ON s.review_id=ar.id WHERE ar.invoice_record_id=? AND ar.bank_record_id=? AND ar.status IN ('pending','rejected') AND COALESCE(s.scope_id,'legacy')=?", (invoice_id, bank_id, decision_scope)).fetchall()
            if any(r['status'] == 'rejected' or not evidence_only_review(r['reasons']) for r in reviews):
                raise ValueError('A user decision or unresolved review prevents automatic allocation.')
            superseded = [r['id'] for r in reviews]
        rows = []
        for record_id, kind in ((invoice_id, 'invoice'), (bank_id, 'bank')):
            row = db.execute('''SELECT r.*, b.kind FROM record r JOIN batch b ON b.id=r.batch_id
                                WHERE r.id=? AND b.kind=? AND b.workspace_id='local' ''', (record_id, kind)).fetchone()
            if not row or not row['accepted']:
                raise ValueError('Both records must be eligible imported records.')
            rows.append(row)
        invoice, bank = (json.loads(row['normalized']) for row in rows)
        if not bank_status_allows_allocation(bank):
            raise ValueError('Source transaction status prevents allocation or requires review.')
        if bank_relationship_state(db, bank_id)['blockers']:
            raise ValueError('Bank transaction relationship prevents allocation or requires review.')
        try:
            anchor = date.fromisoformat(invoice['invoice_date'])
            dates = [date.fromisoformat(bank[field]) for field in ('transaction_date', 'value_date') if bank.get(field)]
            if not bank.get('transaction_date') or (not allow_outside_window and not any(anchor - timedelta(days=lookback) <= d <= anchor + timedelta(days=lookahead) for d in dates)):
                raise ValueError()
        except (ValueError, TypeError, KeyError, OverflowError):
            raise ValueError('The payment must have a valid date within the invoice window.')
        if db.execute("SELECT 1 FROM allocation WHERE invoice_record_id=? AND bank_record_id=? AND state IN ('proposed','confirmed')", (invoice_id, bank_id)).fetchone():
            raise ValueError('These records already have an active allocation; reverse it before replacing it.')
        allocation_id = str(uuid.uuid4())
        currency = invoice.get('currency')
        try:
            db.execute('INSERT INTO allocation VALUES (?,?,?,?,?,?,?)',
                       (allocation_id, 'local', invoice_id, bank_id, str(value), currency, 'confirmed'))
        except Exception as error:
            import sqlite3
            if isinstance(error, sqlite3.IntegrityError):
                raise ValueError('Allocation exceeds available balance or has invalid financial details.') from error
            raise
        evidence = {'version': 3, 'method': 'user_confirmed', 'lookback_days': lookback,
                    'lookahead_days': lookahead, 'invoice_date': invoice['invoice_date'],
                    'transaction_date': bank['transaction_date'], 'value_date': bank.get('value_date')}
        if evidence_override:
            evidence['review'] = evidence_override
        db.execute('INSERT INTO allocation_evidence VALUES (?,?)', (allocation_id, json.dumps(evidence)))
        event = json.dumps({'event': 'Allocation confirmed', 'allocation_id': allocation_id,
                            'invoice_record_id': invoice_id, 'bank_record_id': bank_id,
                            'amount_decimal': str(value), 'currency': currency, 'evidence': evidence})
        now = datetime.now(timezone.utc).isoformat()
        for batch in {row['batch_id'] for row in rows}:
            db.execute('INSERT INTO audit VALUES (?,?,?,?)', (str(uuid.uuid4()), batch, now, event))
        for superseded_id in superseded:
            db.execute("UPDATE allocation_review SET status='superseded' WHERE id=? AND status='pending'", (superseded_id,))
            event = json.dumps({'event': 'Evidence review superseded after verification', 'review_id': superseded_id, 'allocation_id': allocation_id})
            for batch in {row['batch_id'] for row in rows}:
                db.execute('INSERT INTO audit VALUES (?,?,?,?)', (str(uuid.uuid4()), batch, now, event))
        if review_id:
            db.execute("UPDATE allocation_review SET status='approved' WHERE id=?", (review_id,))
            event = json.dumps({'event': 'Allocation review approved', 'review_id': review_id, 'allocation_id': allocation_id, 'amount': str(value), 'actor': reviewer})
            for batch in {row['batch_id'] for row in rows}:
                db.execute('INSERT INTO audit VALUES (?,?,?,?)', (str(uuid.uuid4()), batch, now, event))
        if not _group_transaction:
            db.commit()
        return allocation_id
    except BaseException:
        if not _group_transaction:
            db.rollback()
        raise


def validate_allocation_group(db, entries, lookback, lookahead, decision_scope, *, context=None):
    """Check all edges and cumulative balances under the caller's write lock."""
    from ai_allocation import build_context
    from allocation_eligibility import assess_edge, plan_financial_group, assess_distribution_evidence
    first = entries[0]
    batch_ids = []
    for record_id in (first['invoice_id'], first['bank_id']):
        row = db.execute('SELECT batch_id FROM record WHERE id=?', (record_id,)).fetchone()
        if not row:
            raise ValueError('Allocation record does not exist.')
        batch_ids.append(row['batch_id'])
    if context is None:
        context = build_context(db, *batch_ids, lookback, lookahead, decision_scope)
    invoices = {r['record_id']: r for r in context['invoices']}
    banks = {r['record_id']: r for r in context['transactions']}
    bank_invoices = {}
    from deterministic_routing import pending_review_conflict
    blocker = pending_review_conflict(db, context, entries)
    if blocker:
        raise ValueError(blocker)
    for entry in entries:
        inv = invoices.get(entry['invoice_id'])
        bank = banks.get(entry['bank_id'])
        if not inv or not bank:
            raise ValueError('Allocation record is missing or belongs to another import.')
        if not inv['accepted'] or not inv['balance'] or not inv['balance']['valid']:
            raise ValueError('Invoice is missing or ineligible.')
        if not bank['accepted'] or not bank['balance'] or not bank['balance']['valid']:
            raise ValueError('Payment is not eligible.')
        try:
            amount = Decimal(str(entry['amount']))
            if not amount.is_finite() or amount <= 0:
                raise ValueError()
        except (InvalidOperation, ValueError, TypeError):
            raise ValueError('Invalid allocation amount.')
        match = next((c for c in bank['reference_candidates'] if c['invoice_record_id'] == entry['invoice_id']), None)
        if not match or match['match'] not in ('exact', 'normalized') or match['collision']:
            raise ValueError('Invoice reference is ambiguous or unsupported.')
        edge_reasons, fatal = assess_edge(db, inv, bank, amount, banks, lookback, lookahead)
        if fatal or edge_reasons:
            raise ValueError(fatal or '; '.join(edge_reasons))
        if any(a['invoice_record_id'] == entry['invoice_id'] and a['bank_record_id'] == entry['bank_id'] and a['state'] in ('proposed', 'confirmed') for a in bank['allocation_history']):
            raise ValueError('Allocation already exists.')
        if any(d['invoice_record_id'] == entry['invoice_id'] and d['bank_record_id'] == entry['bank_id']
               and (d['status'] == 'rejected' or (d['status'] == 'pending' and not evidence_only_review(d['reasons'])))
               for d in context['previous_decisions']):
            raise ValueError('Prior review decision prevents automatic allocation.')
        bank_invoices.setdefault(entry['bank_id'], {})[entry['invoice_id']] = amount
    for bank_id, amounts in bank_invoices.items():
        bank = banks[bank_id]
        evidence_reasons = assess_distribution_evidence(bank, amounts)
        if evidence_reasons:
            raise ValueError('; '.join(evidence_reasons))
    planned, errors = plan_financial_group([{'invoice_record_id': e['invoice_id'], 'bank_record_id': e['bank_id'],
                                               'amount': e['amount']} for e in entries], invoices, banks)
    if errors:
        raise ValueError(next(iter(errors.values())))
    return planned


def confirm_allocation_group(db, entries, lookback=30, lookahead=180, *, decision_scope='legacy'):
    """Confirm a distribution as one atomic write, using the ordinary allocation checks."""
    if db.in_transaction:
        raise ValueError('Finish the current transaction before allocating.')
    if not entries:
        raise ValueError('An allocation group must contain at least one entry.')
    pairs = [(entry['invoice_id'], entry['bank_id']) for entry in entries]
    if len(set(pairs)) != len(pairs):
        raise ValueError('An allocation group cannot repeat an invoice and payment pair.')
    try:
        db.execute('BEGIN IMMEDIATE')
        planned = validate_allocation_group(db, entries, lookback, lookahead, decision_scope)
        result = [confirm_allocation(db, entry['invoice_id'], entry['bank_id'], amount,
                    lookback, lookahead, evidence_override=entry.get('evidence'),
                    supersede_evidence_reviews=True, decision_scope=decision_scope, _group_transaction=True)
                  for entry, amount in zip(entries, planned)]
        db.commit()
        return result
    except BaseException:
        db.rollback()
        raise


def execute(db, invoice_batch, bank_batch, lookback=30, lookahead=180):
    if db.in_transaction:
        raise ValueError('Finish the current transaction before reconciling.')
    try:
        db.execute('BEGIN IMMEDIATE')
        result = inspect(db, invoice_batch, bank_batch, lookback, lookahead)
        for match in result['matches']:
            invoice, bank = match['invoice'], match['bank']
            allocation_id = str(uuid.uuid4())
            db.execute("INSERT INTO allocation VALUES (?,?,?,?,?,?,?)", (allocation_id, 'local', invoice['id'], bank['id'], str(invoice['amount']), invoice['data']['currency'], 'confirmed'))
            db.execute('INSERT INTO allocation_evidence VALUES (?,?)', (allocation_id, json.dumps({'version': 2, 'rules': match['evidence'], 'policy': match['policy']})))
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise
