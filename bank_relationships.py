"""Resolve explicit bank links conservatively from persistent source records."""
import json
from collections import defaultdict
from decimal import Decimal, InvalidOperation


def relationship_states(db, workspace='local'):
    rows = db.execute("""SELECT r.id, r.batch_id, r.normalized FROM record r JOIN batch b ON b.id=r.batch_id
                         WHERE b.kind='bank' AND b.workspace_id=?""", (workspace,)).fetchall()
    data = {r['id']: (r['batch_id'], json.loads(r['normalized'])) for r in rows}
    by_id = defaultdict(list)
    for rid, (_, n) in data.items():
        if n.get('transaction_id'):
            by_id[str(n['transaction_id']).strip().casefold()].append(rid)
    result = {rid: {'relationships': [], 'blockers': []} for rid in data}
    incoming = defaultdict(list)
    def key(value):
        return str(value or '').strip().casefold()
    def same_context(a, b):
        ba, x = data[a]; bb, y = data[b]
        ac, bc = key(x.get('bank_account')), key(y.get('bank_account'))
        return bool(x.get('currency') and x.get('currency') == y.get('currency') and
                    ((ac and bc and ac == bc) or (not ac and not bc and ba == bb)))
    for rid, (batch, n) in data.items():
        for field, relation in [('duplicate_of_transaction_id', 'duplicate'), ('reverses_transaction_id', 'reversal')]:
            target = n.get(field)
            if not target or not str(target).strip():
                continue
            candidates = by_id.get(key(target), [])
            scoped = [other for other in candidates if same_context(rid, other)]
            link = {'type': relation, 'source_transaction_id': target, 'state': 'unresolved', 'target_record_id': None}
            result[rid]['relationships'].append(link)
            result[rid]['blockers'].append(f'{relation.title()} relationship requires review')
            if len(scoped) != 1:
                link['reason'] = 'Target missing, ambiguous, or in a different account or currency'
                # Ambiguous reversal targets in matching context are all held for review.
                if relation == 'reversal':
                    for candidate in scoped:
                        if candidate != rid:
                            result[candidate]['blockers'].append('Possible reversal relationship requires review')
                continue
            dest = scoped[0]
            link['target_record_id'] = dest
            if rid == dest:
                link['reason'] = 'Relationship references itself'
                continue
            if relation == 'reversal':
                incoming[dest].append((rid, link))
                result[dest]['blockers'].append('Referenced by a bank reversal; review or reversal confirmed')
            original = data[dest][1]
            if original.get('provenance', {}).get('transaction_id', {}).get('status') == 'derived':
                link['reason'] = 'Target identifier is derived rather than supplied; review required'
                continue
            if original.get('duplicate_of_transaction_id') or original.get('reverses_transaction_id'):
                link['reason'] = 'Relationship chain requires review'
                continue
            try:
                amount = Decimal(str(n.get('signed_amount')))
                original_amount = Decimal(str(original.get('signed_amount')))
                equal = amount.is_finite() and original_amount.is_finite() and amount != 0 and (amount == original_amount if relation == 'duplicate' else amount == original_amount.copy_negate())
            except (InvalidOperation, ValueError, TypeError):
                equal = False
            if not equal:
                link['reason'] = 'Transaction amounts are missing or inconsistent'
                continue
            if relation == 'reversal' and key(n.get('transaction_status')) != 'reversal':
                link['reason'] = 'Reversal entry does not have reversal status'
                continue
            link['state'] = 'confirmed'
            link['reason'] = 'Explicit source relationship and financial context agree'
            result[rid]['blockers'][-1] = f'Confirmed {relation} entry is not allocatable'
    for target, links in incoming.items():
        if len(links) > 1:
            for rid, link in links:
                link['state'] = 'unresolved'
                link['reason'] = 'Multiple reversal entries reference this transaction'
                result[rid]['blockers'] = ['Multiple reversal entries require review']
    for target, links in incoming.items():
        for source, link in links:
            result[target]['relationships'].append({
                'type': 'reversed_by', 'source_transaction_id': data[source][1].get('transaction_id'),
                'target_record_id': source, 'state': link['state'], 'reason': link['reason']})
    return result


def bank_relationship_state(db, record_id):
    # Fast path for historical datasets with no explicit links.
    exists = db.execute("""SELECT 1 FROM record r JOIN batch b ON b.id=r.batch_id WHERE b.kind='bank'
        AND b.workspace_id='local' AND (coalesce(json_extract(r.normalized,'$.duplicate_of_transaction_id'),'') != ''
        OR coalesce(json_extract(r.normalized,'$.reverses_transaction_id'),'') != '') LIMIT 1""").fetchone()
    if not exists:
        return {'relationships': [], 'blockers': []}
    return relationship_states(db).get(record_id, {'relationships': [], 'blockers': ['Bank record unavailable']})
