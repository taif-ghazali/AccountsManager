"""Offline evidence inventory for the 15 fixture transactions identified in M4.3."""
import csv
import json
from collections import defaultdict
from pathlib import Path

from benchmark_shadow import _import
from canonical_benchmark import DATA, INPUT_HASHES, ROOT, digest
from ledger import connect
from staged_orchestration import orchestrate


def main():
    if {name: digest(DATA / name) for name in INPUT_HASHES} != INPUT_HASHES:
        raise ValueError('Canonical fixture differs')
    traces = json.loads((ROOT / 'recall_diagnosis.json').read_text(encoding='utf-8'))['traces']
    affected = defaultdict(set)
    for trace in traces:
        if trace['legacy_only']:
            for hold in trace['component_hold_dependencies']:
                affected[hold['source']].add((trace['transaction_id'], trace['invoice_id']))
    if len(affected) != 15:
        raise ValueError('Unexpected conflicting-reference cohort')
    def rows(name):
        with (DATA / name).open(encoding='utf-8-sig', newline='') as stream:
            return list(csv.DictReader(stream))
    banks = {r['transaction_id']: r for r in rows('bank_transactions.csv')}
    invoices = {r['invoice_id']: r for r in rows('invoices.csv')}
    ground_truth = rows('ground_truth_allocations.csv')
    truth_transactions = {r['transaction_id']: r for r in rows('ground_truth_transactions.csv')}
    db = connect(':memory:')
    try:
        ib = _import(db, DATA / 'invoices.csv', 'invoice')
        bb = _import(db, DATA / 'bank_transactions.csv', 'bank')
        records = {r['id']: json.loads(r['normalized']) for r in db.execute('SELECT id,normalized FROM record')}
        names = {rid: n.get('transaction_id') or n.get('invoice_number') for rid, n in records.items()}
        changes = db.total_changes
        result = orchestrate(db, ib, bb, provider=None, model='offline', lookback=30, lookahead=180, max_request_chars=100000, timeout=30)
        assert db.total_changes == changes
        audit = []
        for tx in sorted(affected):
            edges = []
            for decision in result['dependency_decisions']:
                if names.get(decision['source']) != tx or decision['type'] != 'reference_candidate':
                    continue
                edge = result['graph']['edges'][decision['edge_index']]
                inv = names.get(decision['target'])
                edges.append({'invoice_id': inv, 'decision': decision['decision'], 'reason': decision['reason'],
                              'match': edge['evidence'].get('match'), 'field': edge['evidence'].get('field'),
                              'excerpt': edge['evidence'].get('excerpt'), 'invoice_source': invoices.get(inv)})
            audit.append({'transaction_id': tx, 'bank_source': banks[tx],
                          'reference_candidates': edges,
                          'fixture_expected_transaction': truth_transactions.get(tx),
                          'fixture_ground_truth_allocations': [r for r in ground_truth if r['transaction_id'] == tx],
                          'affected_legacy_only_pairs': [{'transaction_id': t, 'invoice_id': i} for t, i in sorted(affected[tx])],
                          'interpretation': 'Evidence inventory only; an unresolved source conflict does not prove which allocation is safe.'})
        with (ROOT / 'conflicting_reference_audit.json').open('x', encoding='utf-8') as out:
            json.dump({'input_sha256': {**INPUT_HASHES, 'ground_truth_transactions.csv': digest(DATA / 'ground_truth_transactions.csv')},
                       'transactions': audit}, out, indent=2)
            out.write('\n')
        print(f'Audited {len(audit)} transactions; {sum(len(x["affected_legacy_only_pairs"]) for x in audit)} affected pair occurrences')
    finally:
        db.close()


if __name__ == '__main__':
    main()
