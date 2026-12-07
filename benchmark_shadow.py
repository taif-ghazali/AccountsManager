"""Offline comparison of old and revised shadow partitioning on one snapshot."""
import argparse
import csv
import json
from collections import Counter
from pathlib import Path

from ledger import connect, import_excel
from shadow_partition import plan_shadow


def _import(db, path, kind):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        headers = next(csv.reader(stream))
    fields = ({'invoice_number':'invoice_id', 'counterparty':'customer_name', 'invoice_date':'invoice_date',
               'due_date':'due_date', 'invoice_amount':'invoice_amount', 'currency':'currency'} if kind == 'invoice' else
              {'transaction_id':'transaction_id', 'transaction_date':'transaction_date', 'value_date':'value_date',
               'payer_name':'payer_name', 'description':'bank_description', 'reference':'remittance_reference',
               'credit':'credit_amount', 'debit':'debit_amount', 'currency':'currency', 'bank_account':'bank_account',
               'transaction_status':'status', 'duplicate_of_transaction_id':'duplicate_of_transaction_id',
               'reverses_transaction_id':'reverses_transaction_id', 'remittance_advice':'remittance_advice'})
    mapping = {key:f'{headers.index(value)+1}: {value}' for key, value in fields.items()}
    return import_excel(db, path.read_bytes(), path.name, 'CSV', 1, mapping, kind, 'INR', 'receivable' if kind == 'invoice' else None)


def benchmark(directory):
    directory = Path(directory)
    db = connect(':memory:')
    try:
        invoice_batch = _import(db, directory / 'invoices.csv', 'invoice')
        bank_batch = _import(db, directory / 'bank_transactions.csv', 'bank')
        plan = plan_shadow(db, invoice_batch, bank_batch)
        graph = plan['graph']
        ids = {n['id'] for n in graph['nodes']}
        parent = {rid:rid for rid in ids}
        def root(x):
            parent.setdefault(x, x)
            while x != parent[x]:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x
        for edge in plan['dependency_decisions']:
            # Immediately preceding policy connected both INCLUDE and HOLD.
            if edge['decision'] == 'EXCLUDE' or edge['source'] not in ids or edge.get('target') not in ids:
                continue
            a, b = root(edge['source']), root(edge['target'])
            parent[b] = a
        before = Counter(root(rid) for rid in ids)
        records = {row['id']:json.loads(row['normalized']) for row in db.execute('SELECT id,normalized FROM record')}
        pairs = {(records[e['source']].get('transaction_id'), records[e['target']].get('invoice_number'))
                 for e in graph['edges'] if e['type'] == 'reference_candidate'}
        group_by_record = {rid:i for i, group in enumerate(plan['groups']) for rid in group['record_ids']}
        by_tx = {n['transaction_id']:rid for rid,n in records.items() if n.get('transaction_id')}
        by_inv = {n['invoice_number']:rid for rid,n in records.items() if n.get('invoice_number')}
        with (directory / 'ground_truth_allocations.csv').open(encoding='utf-8-sig', newline='') as stream:
            truth = {(row['transaction_id'], row['invoice_id']) for row in csv.DictReader(stream)}
        separated = sorted((tx, inv) for tx, inv in truth if tx not in by_tx or inv not in by_inv or group_by_record[by_tx[tx]] != group_by_record[by_inv[inv]])
        missing = sorted(truth - pairs)
        def sizes(values):
            return dict(sorted(Counter(values).items()))
        after_sizes = [len(g['record_ids']) for g in plan['groups']]
        largest_group = max(plan['groups'], key=lambda g: len(g['record_ids']), default=None)
        largest_connections = Counter((d['type'], d['reason']) for d in (largest_group or {}).get('dependencies', [])
                                      if d['connects'] and d['source'] in largest_group['record_ids'] and d['target'] in largest_group['record_ids'])
        held = [group for group in plan['groups'] if group['partition_status'] == 'held']
        return {'dataset_records': len(ids),
                'before': {'components':len(before), 'largest':max(before.values(), default=0), 'size_distribution':sizes(before.values())},
                'after': {'components':len(plan['groups']), 'largest':max(after_sizes, default=0),
                          'largest_fraction':max(after_sizes, default=0) / len(ids) if ids else 0,
                          'size_distribution':sizes(after_sizes),
                          'largest_component_connectivity': [{'type': kind, 'reason': reason, 'count': count}
                                                             for (kind, reason), count in sorted(largest_connections.items())],
                          'held_groups':len(held), 'held_reasons':dict(Counter(b['reason'] for g in held for b in g['blockers']))},
                'relationship_categories':dict(Counter(e['category'] for e in graph['edges'])),
                'dependency_decisions':dict(Counter(d['decision'] for d in plan['dependency_decisions'])),
                'decision_reasons':dict(Counter(d['reason'] for d in plan['dependency_decisions'])),
                'expected_pairs':len(truth), 'expected_pairs_discovered':len(truth & pairs),
                'cross_partition_holds':len([d for d in plan['boundary_dependencies'] if d['source'] in group_by_record and d['target'] in group_by_record]),
                'expected_pairs_in_same_group':len(truth)-len(separated),
                'missing_expected_pairs': missing, 'separated_expected_pairs':separated,
                'note':'Offline shadow diagnostic, not AI inference or allocation accuracy.'}
    finally:
        db.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('directory')
    print(json.dumps(benchmark(parser.parse_args().directory), indent=2))
