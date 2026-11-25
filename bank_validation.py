"""Deterministic checks for bank transaction narration and statement balances."""
import json
import re
import uuid
from collections import Counter
from decimal import Decimal

from reconciliation import TOLERANCE, difference

NARRATION_DIRECTION = re.compile(r'^\s*(NEFT|IMPS|UPI|RTGS)\s+(DR|CR)\b', re.I)
REVERSAL = re.compile(r'\b(reversal|reversed|reverse|refund|return|returned|chargeback)\b', re.I)
BANK_VALIDATION_VERSION = 2


def narration_signal(description):
    text = str(description or '')
    if REVERSAL.search(text):
        return None
    match = NARRATION_DIRECTION.search(text)
    return (match[1].upper(), match[2].upper()) if match else None


def direction_issue(result):
    signal = narration_signal(result.get('description'))
    if not signal:
        return None
    if result.get('signed_amount') is None:
        if any(result.get('provenance', {}).get(field, {}).get('status') == 'invalid'
               for field in ('signed_amount', 'debit', 'credit', 'unsigned_amount')):
            return None
        if result.get('debit') is not None or result.get('credit') is not None:
            return None
        return f'Narration indicates a {"debit" if signal[1] == "DR" else "credit"}, but no transaction amount is recorded.'
    amount = Decimal(result['signed_amount'])
    if amount == 0:
        return f'Narration indicates a {"debit" if signal[1] == "DR" else "credit"}, but no matching transaction amount is recorded.'
    if (signal[1] == 'DR' and amount > 0) or (signal[1] == 'CR' and amount < 0):
        return 'Narration direction conflicts with the recorded transaction direction. Review the source.'
    return None


def validate_bank_batch(db, batch_id, mapping, now):
    records = db.execute('SELECT * FROM record WHERE batch_id=? ORDER BY row_number', (batch_id,)).fetchall()
    entries = [(row, json.loads(row['normalized']), json.loads(row['issues'])) for row in records]
    # Rebuild derived balance diagnostics, including those on neighbouring rows.
    for row, record, issues in entries:
        removed = [item for item in issues.get('diagnostics', []) if item.get('code') == 'balance_mismatch']
        if not removed:
            continue
        record['diagnostics'] = [item for item in record.get('diagnostics', []) if item.get('code') != 'balance_mismatch']
        issues['diagnostics'] = [item for item in issues['diagnostics'] if item.get('code') != 'balance_mismatch']
        old_errors = {f"{item['field']}: {item['message']}" for item in removed}
        issues['errors'] = [error for error in issues.get('errors', []) if error not in old_errors]
    dates = [record.get('transaction_date') for _, record, _ in entries if record.get('transaction_date')]
    steps = Counter('ascending' if a < b else 'descending' for a, b in zip(dates, dates[1:]) if a != b)
    total_steps = sum(steps.values())
    order = None
    if total_steps:
        leading, count = steps.most_common(1)[0]
        if count * 5 >= total_steps * 4:
            order = leading
    warnings = []
    if steps['ascending'] and steps['descending']:
        warnings.append({'code': 'chronology_inconsistent',
                         'message': 'Booking dates change direction within this import. The statement may be grouped or sorted differently.',
                         'ascending_steps': steps['ascending'], 'descending_steps': steps['descending']})
    if order is None and len(entries) > 1 and 'running_balance' in mapping:
        warnings.append({'code': 'balance_order_uncertain',
                         'message': 'Statement order is unclear, so running-balance comparisons were skipped.'})
    if 'running_balance' in mapping:
        warnings.append({'code': 'opening_balance_unavailable',
                         'message': 'The first transaction cannot be checked without a verified opening balance.'})

    skip_after_reset = False
    same_day_skipped = 0
    incomplete_skipped = 0
    comparisons = {}
    mismatches = []
    for index, (previous, current) in enumerate(zip(entries, entries[1:])):
        _, prior, _ = previous
        _, record, _ = current
        first_date, second_date = prior.get('transaction_date'), record.get('transaction_date')
        before = entries[index - 1][1].get('transaction_date') if index else None
        after = entries[index + 2][1].get('transaction_date') if index + 2 < len(entries) else None
        if first_date and second_date and (first_date == second_date or first_date == before or second_date == after):
            same_day_skipped += 1
            continue
        if not order or not first_date or not second_date:
            if order and 'running_balance' in mapping:
                incomplete_skipped += 1
            skip_after_reset = False
            continue
        if (order == 'ascending' and second_date < first_date) or (order == 'descending' and second_date > first_date):
            skip_after_reset = True
            continue
        if skip_after_reset:
            skip_after_reset = False
            continue
        older, newer = (previous, current) if order == 'ascending' else (current, previous)
        older_row, older_record, older_issues = older
        newer_row, newer_record, newer_issues = newer
        if not older_record.get('currency') or older_record.get('currency') != newer_record.get('currency'):
            incomplete_skipped += 1
            continue
        if older_record.get('bank_account') != newer_record.get('bank_account'):
            incomplete_skipped += 1
            continue
        if (older_record.get('running_balance') is None or newer_record.get('running_balance') is None
                or newer_record.get('signed_amount') is None):
            incomplete_skipped += 1
            continue
        invalid_fields = {item['field'] for item in newer_issues.get('diagnostics', [])
                          if item['severity'] == 'critical' and item.get('code') != 'balance_mismatch'}
        previous_invalid = {item['field'] for item in older_issues.get('diagnostics', [])
                            if item['severity'] == 'critical' and item.get('code') != 'balance_mismatch'}
        if invalid_fields.intersection({'signed_amount', 'debit', 'credit', 'unsigned_amount', 'running_balance', 'currency'}) or previous_invalid.intersection({'running_balance', 'currency'}):
            incomplete_skipped += 1
            continue
        previous_balance = Decimal(older_record['running_balance'])
        movement = Decimal(newer_record['signed_amount'])
        balance = Decimal(newer_record['running_balance'])
        discrepancy_amount = difference(balance, previous_balance, movement)
        consistent = discrepancy_amount.copy_abs() <= TOLERANCE
        comparisons[older_row['id']] = (consistent, newer_row['row_number'])
        if not consistent:
            actual_movement = difference(previous_balance, balance)
            discrepancy = difference(movement, actual_movement)
            expected_balance = difference(Decimal(0), previous_balance, movement)
            currency = newer_record['currency']
            message = (f'Closing balance changed by {currency} {actual_movement:,f}, '
                       f'while the recorded transaction was {currency} {movement:,f}. '
                       f'The unexplained difference is {currency} {discrepancy:,f}.')
            item = {'field': 'running_balance', 'severity': 'critical', 'message': message,
                    'code': 'balance_mismatch', 'previous_row': older_row['row_number'],
                    'previous_balance': str(previous_balance), 'recorded_movement': str(movement),
                    'recorded_debit': newer_record.get('debit'), 'recorded_credit': newer_record.get('credit'),
                    'expected_closing_balance': str(expected_balance),
                    'actual_closing_balance': str(balance), 'absolute_discrepancy': str(discrepancy.copy_abs()),
                    'source_row': newer_row['row_number'], 'transaction_id': newer_record.get('transaction_id'),
                    'actual_movement': str(actual_movement), 'difference': str(discrepancy)}
            newer_record['diagnostics'].append(item)
            newer_issues['diagnostics'].append(item)
            mismatches.append((newer_row, newer_record, newer_issues, item))

    if same_day_skipped and 'running_balance' in mapping:
        warnings.append({'code': 'same_day_order_uncertain', 'count': same_day_skipped,
                         'message': f'{same_day_skipped} comparisons involving same-day transactions were skipped because their order is uncertain.'})
    if incomplete_skipped and 'running_balance' in mapping:
        warnings.append({'code': 'balance_data_incomplete', 'count': incomplete_skipped,
                         'message': f'{incomplete_skipped} balance comparisons were skipped because a date, amount, balance, account, or currency is unavailable or incompatible.'})
    for row, record, issues, item in mismatches:
        following = comparisons.get(row['id'])
        if following and following[0]:
            item['following_row'] = following[1]
            item['following_reconciles'] = True
            item['message'] += (f' The following transaction (row {following[1]}) reconciles with this '
                                'recorded balance, suggesting an isolated discrepancy at this point.')
        item['message'] += ' Review the source statement for missing transactions or incorrect values.'
        issues['errors'].append('running_balance: ' + item['message'])

    # Only persist rows whose diagnostics changed. Blank rows remain excluded.
    for row, record, issues in entries:
        if record != json.loads(row['normalized']) or issues != json.loads(row['issues']):
            accepted = int(not issues.get('errors')) if record else row['accepted']
            db.execute('UPDATE record SET normalized=?, issues=?, accepted=? WHERE id=?',
                       (json.dumps(record, default=str), json.dumps(issues), accepted, row['id']))

    channel_field = next((field for field in ('payment_channel', 'transaction_type') if field in mapping), None)
    conflicts = 0
    if channel_field:
        for _, record, _ in entries:
            signal = narration_signal(record.get('description'))
            category = str(record.get(channel_field) or '').strip().upper()
            if signal and category in ('UPI', 'NEFT', 'IMPS', 'RTGS') and category != signal[0]:
                conflicts += 1
    if conflicts:
        warnings.append({'code': 'category_inconsistency', 'count': conflicts,
                         'message': f'{conflicts} transaction categories differ from the payment method in narration. Review the category mapping and source values.'})
    event = json.dumps({'event': 'Bank validation warnings', 'validation_version': BANK_VALIDATION_VERSION,
                        'warnings': warnings})
    db.execute('INSERT INTO audit VALUES (?,?,?,?)', (str(uuid.uuid4()), batch_id, now, event))
    return warnings
