"""Reproducible offline M3.1 benchmark; ground truth is evaluation only."""
import argparse
import csv
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path
from benchmark_shadow import _import
from ledger import connect
from staged_orchestration import orchestrate


def benchmark(directory, max_request_chars=100000):
    directory = Path(directory)
    db = connect(':memory:')
    requests = []
    def stub(payload, *, timeout):
        content = json.loads(payload['messages'][1]['content'])
        requests.append({'invoices':len(content['invoices']), 'transactions':len(content['transactions']),
                         'characters':len(json.dumps(payload, ensure_ascii=False, separators=(',', ':'))),
                         'invoice_identifiers':[i.get('invoice_number') for i in content['invoices']],
                         'transaction_identifiers':[b.get('transaction_id') for b in content['transactions']]})
        invoices = {i['record_id']:i for i in content['invoices']}
        proposals = []
        for bank in content['transactions']:
            candidates = [c for c in bank.get('reference_candidates', []) if c['match'] in ('exact','normalized') and not c['collision'] and c['invoice_record_id'] in invoices]
            if len(candidates) != 1:
                continue
            inv = invoices[candidates[0]['invoice_record_id']]
            ref = str(inv.get('invoice_number') or '')
            text = ' '.join(str(bank.get(k) or '') for k in ('narration','reference','remittance_advice'))
            if not ref or ref.casefold() not in text.casefold():
                continue
            amount = min(Decimal(inv['remaining']), Decimal(bank['remaining']))
            if amount <= 0:
                continue
            proposals.append({'invoice_record_id':inv['record_id'],'bank_record_id':bank['record_id'],
                'reference':ref,'amount':str(amount),'relationship_type':'reference','evidence':[ref],
                'explanation':'The supplied transaction contains this explicit reference.',
                'confidence':'medium','inconsistencies':[],'recommendation':'review'})
        return {'proposals':proposals}
    try:
        inv_batch = _import(db, directory/'invoices.csv', 'invoice')
        bank_batch = _import(db, directory/'bank_transactions.csv', 'bank')
        before = db.total_changes
        report = orchestrate(db, inv_batch, bank_batch, provider=stub, max_request_chars=max_request_chars)
        records = {r['id']:json.loads(r['normalized']) for r in db.execute('SELECT id,normalized FROM record')}
        banks = {rid for rid, v in records.items() if v.get('transaction_id')}
        deterministic = {o['bank_record_id'] for o in report['outcomes'] if o['outcome']=='deterministic'}
        ai_banks = {rid for p in report['ai_proposals'] for rid in [p['proposal'].get('bank_record_id')] if rid in banks}
        reviews = {rid for o in report['outcomes'] if o['outcome']=='needs_review' for rid in o.get('record_ids',[]) if rid in banks}
        reviews.update(o['proposal']['bank_record_id'] for o in report['outcomes']
                       if o['outcome'] in ('validated','rejected') and isinstance(o.get('proposal'),dict)
                       and o['proposal'].get('bank_record_id') in banks)
        blocked = {rid for o in report['outcomes'] if o['outcome']=='blocked' for rid in o.get('record_ids',[]) if rid in banks}
        reviews.difference_update(deterministic | blocked)
        failures = [o for o in report['outcomes'] if o.get('stage')=='provider' and ('Error:' in str(o.get('reason')) or 'Timeout' in str(o.get('reason')))]
        groups = {rid:i for i, group in enumerate(report['partition_groups']) for rid in group}
        by_tx = {v['transaction_id']:rid for rid,v in records.items() if v.get('transaction_id')}
        by_inv = {v['invoice_number']:rid for rid,v in records.items() if v.get('invoice_number')}
        with (directory/'ground_truth_allocations.csv').open(encoding='utf-8-sig',newline='') as stream:
            truth = {(r['transaction_id'],r['invoice_id']) for r in csv.DictReader(stream)}
        pairs = {(records[e['source']].get('transaction_id'),records[e['target']].get('invoice_number')) for e in report['graph']['edges'] if e['type']=='reference_candidate'}
        separated = sorted((tx,inv) for tx,inv in truth if tx not in by_tx or inv not in by_inv or groups[by_tx[tx]] != groups[by_inv[inv]])
        return {'cases_evaluated':len(banks), 'deterministic_transactions':len(deterministic),
                'ai_requests':len(requests), 'ai_proposals':len(report['ai_proposals']),
                'validated_proposals':sum(o['outcome']=='validated' for o in report['outcomes']),
                'human_review_transactions':len(reviews), 'blocked_transactions':len(blocked),
                'outcome_counts':dict(Counter(o['outcome'] for o in report['outcomes'])),
                'unclassified_transactions':len(banks - deterministic - ai_banks - reviews - blocked),
                'mean_records_per_request':sum(r['invoices']+r['transactions'] for r in requests)/len(requests) if requests else 0,
                'maximum_request_characters':max((r['characters'] for r in requests),default=0),
                'candidate_invoice_count_distribution':dict(sorted(Counter(r['invoices'] for r in requests).items())),
                'provider_failures':len(failures), 'boundary_holds_preserved':len(report['boundary_dependencies']),
                'cross_partition_holds':sum(d['source'] in groups and d['target'] in groups for d in report['boundary_dependencies']),
                'dependency_handling':dict(Counter(e['handling'] for e in report['dependency_evaluations'])),
                'blocked_reasons':dict(Counter(o['reason'] for o in report['outcomes'] if o['outcome']=='blocked')),
                'blocked_records':[{'transaction_id':records[rid].get('transaction_id'), 'reason':o['reason']}
                                   for o in report['outcomes'] if o['outcome']=='blocked'
                                   for rid in o.get('record_ids',[]) if rid in banks],
                'expected_pairs':len(truth),'expected_pairs_discovered':len(truth & pairs),
                'missing_expected_pairs':sorted(truth-pairs),'separated_expected_pairs':separated,
                'ledger_changes':db.total_changes-before,
                'sample_requests':requests[:5], 'note':'Synthetic benchmark; stub is not AI or allocation accuracy.'}
    finally:
        db.close()


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('directory')
    parser.add_argument('--max-request-chars', type=int, default=100000)
    args=parser.parse_args()
    print(json.dumps(benchmark(args.directory,args.max_request_chars),indent=2))
