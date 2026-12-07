"""Read-only, reproducible projection of the existing reconciliation ledger.

Edges are observations or candidates, never allocation authority. IDs refer to
ledger rows; no graph state or financial balances are persisted here.
"""
import json
from contextlib import contextmanager

from ai_allocation import build_context, current_scope
from customer_identity import identity_key
from matching import text
from reference_discovery import ReferenceIndex
from record_schema import bank_status_allows_allocation


@contextmanager
def read_snapshot(db):
    # A savepoint also works inside a caller-owned transaction and never commits it.
    db.execute('SAVEPOINT graph_projection')
    try:
        yield
    finally:
        db.execute('RELEASE SAVEPOINT graph_projection')


def _project(db, invoice_batch, bank_batch, lookback, lookahead, scope_id):
    for batch, kind in ((invoice_batch, 'invoice'), (bank_batch, 'bank')):
        if not db.execute('SELECT 1 FROM batch WHERE id=? AND kind=? AND workspace_id=?',
                          (batch, kind, 'local')).fetchone():
            raise ValueError('Expected existing local invoice and bank imports.')
    if type(lookback) is not int or type(lookahead) is not int or min(lookback, lookahead) < 0:
        raise ValueError('Date windows must be non-negative whole days.')
    scope = current_scope(db, invoice_batch, bank_batch) if scope_id is None else scope_id
    context = build_context(db, invoice_batch, bank_batch, lookback, lookahead, scope)
    invoice_by_id = {r['record_id']: r for r in context['invoices']}
    reference_index = ReferenceIndex(context['invoices'])
    nodes, edges, blockers = [], [], []
    selected = {r['record_id'] for r in context['invoices'] + context['transactions']}
    locations = {r['id']: dict(r) for r in db.execute(
        'SELECT r.id,r.batch_id,r.row_number,b.filename FROM record r JOIN batch b ON b.id=r.batch_id')}
    def location(rid):
        return locations.get(rid, {'id': rid})
    for kind, records in (('invoice', context['invoices']), ('transaction', context['transactions'])):
        for record in records:
            rid = record['record_id']
            nodes.append({'id': rid, 'kind': kind, 'source': location(rid), 'accepted': record['accepted']})
            data = record['normalized']
            party = data.get('counterparty') or (data.get('payer_name') if kind == 'transaction' else None)
            key = identity_key(db, party)
            if key:
                alias = db.execute('SELECT alias_key,customer_key FROM customer_alias WHERE alias_key=?',
                                   (text(party),)).fetchone()
                edges.append({'source': rid, 'target': 'identity:' + key, 'type': 'party_context',
                              'classification': 'human_alias' if alias else 'normalized_name',
                              'evidence': {'value': party, 'provenance': data.get('provenance', {}).get('counterparty') or data.get('provenance', {}).get('payer_name'), 'source': location(rid)}})
            else:
                blockers.append({'record_id': rid, 'reason': 'Missing customer identity; independence is unknown'})
            if not record['accepted'] or not record['balance'] or not record['balance']['valid']:
                blockers.append({'record_id': rid, 'reason': 'Record is rejected or has no valid balance'})
            if kind != 'transaction':
                continue
            advice = data.get('remittance_advice')
            advice_fragment = {'normalized': {'narration': advice}, 'source_values': {}}
            advice_candidates = reference_index.discover(advice_fragment) if advice else []
            advice_unknown = reference_index.unrecognized(advice_fragment) if advice else []
            advice_exact = {c['invoice_record_id'] for c in advice_candidates if c['match'] in ('exact', 'normalized')}
            explicit = {c['invoice_record_id'] for c in record['reference_candidates'] if c['match'] in ('exact', 'normalized')}
            for candidate in record['reference_candidates']:
                inv = invoice_by_id[candidate['invoice_record_id']]
                inv_data = inv['normalized']
                invoice_party = identity_key(db, inv_data.get('counterparty'))
                bank_party = identity_key(db, data.get('counterparty') or data.get('payer_name'))
                verified = (candidate['match'] in ('exact', 'normalized') and not candidate['collision']
                            and record['accepted'] and inv['accepted'] and bank_status_allows_allocation(data)
                            and bool(invoice_party and invoice_party == bank_party)
                            and bool(data.get('currency') and data.get('currency') == inv_data.get('currency'))
                            and not record['bank_relationships']['blockers']
                            and not record['unrecognized_references'] and not record['evidence_consistency']['problems']
                            and not advice_unknown
                            and not (advice_exact - explicit))
                edges.append({'source': rid, 'target': candidate['invoice_record_id'], 'type': 'reference_candidate',
                              'classification': 'discovered_candidate', 'category': 'strong' if verified else 'conditional',
                              'independent_advice_claim': candidate['invoice_record_id'] in advice_exact,
                              'evidence': {**candidate, 'source': location(rid),
                              'target_source': location(candidate['invoice_record_id'])}})
                if candidate['collision']:
                    blockers.append({'record_id': rid, 'reason': 'Colliding invoice reference'})
            for candidate in advice_candidates:
                if candidate['invoice_record_id'] not in {c['invoice_record_id'] for c in record['reference_candidates']}:
                    edges.append({'source': rid, 'target': candidate['invoice_record_id'], 'type': 'reference_candidate',
                                  'classification': 'discovered_candidate', 'category': 'conditional',
                                  'independent_advice_claim': candidate['match'] in ('exact', 'normalized'),
                                  'evidence': {**candidate, 'field': 'remittance_advice', 'source': location(rid),
                                               'target_source': location(candidate['invoice_record_id'])}})
            for link in record['bank_relationships']['relationships']:
                edges.append({'source': rid, 'target': link.get('target_record_id'), 'type': link['type'],
                              'classification': 'source_relationship', 'state': link['state'],
                              'evidence': {**link, 'source': location(rid)}})
                if link.get('target_record_id') and link['target_record_id'] not in selected:
                    blockers.append({'record_id': rid, 'reason': 'Bank relationship reaches outside selected imports'})
            for reason in record['bank_relationships']['blockers'] + record['evidence_consistency']['problems']:
                blockers.append({'record_id': rid, 'reason': reason})
            if record['unrecognized_references']:
                blockers.append({'record_id': rid, 'reason': 'Unrecognized invoice references', 'evidence': record['unrecognized_references']})
            if advice_unknown:
                blockers.append({'record_id': rid, 'reason': 'Unrecognized invoice references in remittance advice', 'evidence': advice_unknown})
    for row in db.execute('''SELECT a.*,e.evidence FROM allocation a LEFT JOIN allocation_evidence e ON e.allocation_id=a.id
                              WHERE a.invoice_record_id IN (SELECT id FROM record WHERE batch_id=?)
                                 OR a.bank_record_id IN (SELECT id FROM record WHERE batch_id=?)''', (invoice_batch, bank_batch)):
        edges.append({'source': row['bank_record_id'], 'target': row['invoice_record_id'], 'type': 'allocation',
                      'classification': 'ledger_decision', 'state': row['state'], 'allocation_id': row['id'],
                      'evidence': json.loads(row['evidence']) if row['evidence'] else None})
        if row['invoice_record_id'] not in selected or row['bank_record_id'] not in selected:
            blockers.append({'record_id': row['bank_record_id'] if row['bank_record_id'] in selected else row['invoice_record_id'],
                             'reason': 'Allocation reaches outside selected imports'})
    for row in db.execute('''SELECT ar.*,COALESCE(s.scope_id,'legacy') AS decision_scope,s.source_run_id
                             FROM allocation_review ar LEFT JOIN ai_review_scope s ON s.review_id=ar.id
                             WHERE ar.invoice_batch=? AND ar.bank_batch=?''', (invoice_batch, bank_batch)):
        edges.append({'source': row['bank_record_id'], 'target': row['invoice_record_id'], 'type': 'review',
                      'classification': 'decision', 'state': row['status'], 'review_id': row['id'],
                      'scope': row['decision_scope'], 'evidence': {'reference': row['reference'],
                      'reasons': json.loads(row['reasons']), 'source_run_id': row['source_run_id']}})
        if row['decision_scope'] == scope and row['status'] in ('pending', 'rejected'):
            blockers.append({'record_id': row['bank_record_id'], 'reason': 'Pending or rejected review in current scope', 'review_id': row['id']})
    for edge in edges:
        if 'category' not in edge:
            edge['category'] = ('strong' if (edge['type'] in ('duplicate', 'reversal', 'reversed_by') and edge.get('state') == 'confirmed')
                                or (edge['type'] == 'allocation' and edge.get('state') == 'confirmed') else 'conditional')
    edges.sort(key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))
    blockers.sort(key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))
    nodes.sort(key=lambda x: x['id'])
    history = [dict(row) for row in db.execute('SELECT id,batch_id,created,event FROM audit WHERE batch_id IN (?,?) ORDER BY created,id',
                                               (invoice_batch, bank_batch))]
    for event in history:
        try:
            event['event'] = json.loads(event['event'])
        except (TypeError, ValueError):
            pass  # Older audit events can be plain text.
    alias_history = [dict(row) for row in db.execute('SELECT * FROM customer_alias_audit ORDER BY created,id')]
    return {'version': 1, 'invoice_batch': invoice_batch, 'bank_batch': bank_batch, 'scope_id': scope,
            'nodes': nodes, 'edges': edges, 'blockers': blockers, 'batch_audit_history': history,
            'alias_audit_history': alias_history}, context


def project_graph(db, invoice_batch, bank_batch, lookback=30, lookahead=180, *, scope_id=None):
    """Project a consistent ledger snapshot; never call a model or mutate ledger data."""
    with read_snapshot(db):
        graph, _ = _project(db, invoice_batch, bank_batch, lookback, lookahead, scope_id)
        return graph
