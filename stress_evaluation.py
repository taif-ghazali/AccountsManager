"""Evaluate the full fixture offline; save exact contexts for two bounded pilots."""
import csv
import argparse
import hashlib
import re
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path
from benchmark_shadow import _import
from ledger import connect
from server_config import ai_config
from staged_orchestration import orchestrate


def rows(path):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        return list(csv.DictReader(stream))


def evaluate(directory, live=False):
    files = sorted(directory.glob('*.csv'))
    def hashes():
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    before = hashes()
    db = connect(':memory:')
    ib = _import(db,directory/'invoices.csv','invoice')
    bb = _import(db,directory/'bank_transactions.csv','bank')
    names = {}
    for row in db.execute('SELECT id,normalized FROM record'):
        data = json.loads(row['normalized'])
        names[row['id']] = data.get('transaction_id') or data['invoice_number']
    bank = {r['transaction_id']:r for r in rows(directory/'bank_transactions.csv')}
    queue, pilots, calls = {}, {}, {}
    def capture(payload, *, timeout):
        ctx = json.loads(payload['messages'][1]['content'])
        tx = [r['transaction_id'] for r in ctx['transactions']]
        inv = [r['invoice_number'] for r in ctx['invoices']]
        shape = 'multiple candidate invoices' if len(inv)>1 else 'payments share an invoice'
        for t in tx:
            queue[t] = dict(route='targeted AI',reason=shape,invoices=inv,transactions=tx)
        if shape not in pilots and (not live or len(calls)<2):
            pilots[shape] = payload
            if live:
                from stress_pilot import call_pilot
                audit = calls[shape] = dict(transactions=tx)
                return call_pilot(payload, timeout, audit)
        return {'proposals':[]}
    writes = db.total_changes
    report = orchestrate(db,ib,bb,provider=capture,model=ai_config()[2])
    assert db.total_changes==writes
    db.close()
    predictions = {}
    joint_cases = []
    for o in report['outcomes']:
        if o['outcome']=='deterministic':
            t,i = names[o['bank_record_id']],names[o['invoice_record_id']]
            predictions[t,i] = Decimal(o['amount'])
            queue[t] = dict(route='deterministic',reason='Corroborated reference passed joint financial validation',invoice=i,amount=o['amount'])
        else:
            members = sorted(names[r] for r in o.get('record_ids',[]))
            joint = o['stage']=='dependency' and len(members)>1
            if joint:
                case = len(joint_cases)
                incident = {}
                for dep in o['dependencies']:
                    source = names.get(dep['source'])
                    if source in bank:
                        incident.setdefault(source, Counter())[dep['type']+' '+dep['decision']] += 1
                outside = [dict(source=names.get(d['source']),target=names.get(d['target']),type=d['type'],reason=d['reason'])
                           for d in o['dependencies'] if d['target'] not in names or d['source'] not in names]
                joint_cases.append(dict(records=members, reason=o['reason'], outside=outside,
                    dependencies=dict(Counter(d['type'] for d in o['dependencies'])), by_transaction=incident))
            for t in members:
                if t not in bank:
                    continue
                if o['stage']=='preparation' and o['outcome']=='blocked':
                    queue[t] = dict(route='blocked',reason=o['reason'],status=bank[t]['status'])
                elif t not in queue:
                    queue[t] = dict(route='joint consideration' if joint else 'human review',reason=o['reason'])
                    if joint:
                        queue[t]['joint_case']=case
    assert set(queue)==set(bank)
    truth = {(r['transaction_id'],r['invoice_id']):Decimal(r['allocation_amount']) for r in rows(directory/'ground_truth_allocations.csv')}
    groups = {names[r]:n for n,g in enumerate(report['partition_groups']) for r in g}
    edges = {(names[e['source']],names[e['target']]) for e in report['graph']['edges'] if e['type']=='reference_candidate'}
    for audit in calls.values():
        txs = set(audit['transactions'])
        outcomes = [o for o in report['outcomes'] if txs.intersection(names[r] for r in o.get('record_ids',[]))]
        audit['validation'] = [{k:v for k,v in o.items() if k in ('proposal','outcome','reason','review_reasons')} for o in outcomes]
        if 'response' in audit and 'error' not in audit and all(o['stage']!='provider' or 'no proposal' in o['reason'] for o in outcomes):
            actual = {(names[o['proposal']['bank_record_id']],names[o['proposal']['invoice_record_id']]): Decimal(o['proposal']['amount'])
                      for o in outcomes if o['outcome']=='validated'}
            expected = {k:v for k,v in truth.items() if k[0] in txs}
            audit['score'] = dict(expected=len(expected), validated=len(actual), correct=sum(expected.get(k)==v for k,v in actual.items()),
                false_positive_pairs=len(actual.keys()-expected.keys()), false_negative_pairs=len(expected.keys()-actual.keys()),
                wrong_amounts=sum(k in expected and v!=expected[k] for k,v in actual.items()))
    def score(pairs):
        actual = {k:v for k,v in predictions.items() if k[0] in pairs}
        expected = {k:v for k,v in truth.items() if k[0] in pairs}
        return dict(expected=len(expected),proposed=len(actual),correct=sum(expected.get(k)==v for k,v in actual.items()),
                    false_positive_pairs=len(actual.keys()-expected.keys()),false_negative_pairs=len(expected.keys()-actual.keys()),
                    wrong_amounts=sum(k in expected and v!=expected[k] for k,v in actual.items()))
    scenario_scores = {}
    for r in rows(directory/'scenario_catalog.csv'):
        group = scenario_scores.setdefault(r['scenario_type'],set())
        group.update(re.findall(r'TXN-\d+',r['transaction_ids']))
    assert before==hashes()
    return dict(input_hashes=before,schemas={p.name:list(rows(p)[0]) for p in files},queue=dict(sorted(queue.items())),
                counts=dict(Counter(v['route'] for v in queue.values())), joint_cases=joint_cases,
                deterministic=score(set(bank)),scenario_scores={s:score(ids) for s,ids in scenario_scores.items()},
                currencies={name:dict(Counter(r['currency'] for r in rows(directory/name))) for name in ['bank_transactions.csv','invoices.csv']},
                missing_truth_pairs=len(truth.keys()-edges),separated_truth_pairs=sum(groups[t]!=groups[i] for t,i in truth),
                ledger_changes=0,pilot_contexts=pilots, live_calls=calls)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--live',action='store_true')
    args=parser.parse_args()
    result=evaluate(Path(__file__).parent/'LedgerLens_V2_Bigger_Badder_Better',args.live)
    Path('stress_evaluation.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
    print({k:result[k] for k in ['counts','deterministic','scenario_scores','currencies','missing_truth_pairs','separated_truth_pairs']})
