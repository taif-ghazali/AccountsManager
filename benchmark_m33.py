"""Offline M3.3 audit. Truth and cohort labels are joined after routing."""
import json
from pathlib import Path
from collections import Counter
from decimal import Decimal
from stress_evaluation import rows
from benchmark_shadow import _import
from ledger import connect
from staged_orchestration import orchestrate, _advice_distribution, _ready
from ai_allocation import build_context
from matching import validate_allocation_group
import hashlib

directory=Path(__file__).parent/'LedgerLens_V2_Bigger_Badder_Better'
hashes={p:hashlib.sha256(p.read_bytes()).digest() for p in directory.glob('*.csv')}
db=connect(':memory:')
ib=_import(db,directory/'invoices.csv','invoice')
bb=_import(db,directory/'bank_transactions.csv','bank')
targeted=set()
def stub(payload,*,timeout):
    targeted.update(r['record_id'] for r in json.loads(payload['messages'][1]['content'])['transactions'])
    return {'proposals':[]}
before=db.total_changes
r=orchestrate(db,ib,bb,provider=stub)
assert db.total_changes==before
names={}
for row in db.execute('SELECT id,normalized FROM record'):
    n=json.loads(row['normalized'])
    names[row['id']]=n.get('transaction_id') or n['invoice_number']
context=build_context(db,ib,bb,30,180)
invoices={i['record_id']:i for i in context['invoices'] if _ready(i)}
preflight={}
for b in context['transactions']:
    if not b['normalized'].get('remittance_advice'):
        continue
    dist,_=_advice_distribution(b,invoices)
    if dist:
        b['explicit_distribution']=dist
        entries=[dict(invoice_id=i,bank_id=b['record_id'],amount=v) for i,v in dist['amounts'].items()]
        try:
            validate_allocation_group(db,entries,30,180,r['scope_id'],context=context)
            preflight[names[b['record_id']]]='passed'
        except ValueError as exc:
            preflight[names[b['record_id']]]=str(exc)
assert db.total_changes==before
db.close()
bank={b['transaction_id']:b for b in rows(directory/'bank_transactions.csv')}
scenarios={s['scenario_id']:s['scenario_type'] for s in rows(directory/'scenario_catalog.csv')}
truth={(a['transaction_id'],a['invoice_id']):Decimal(a['allocation_amount']) for a in rows(directory/'ground_truth_allocations.csv')}
actual={}
status={names[b]:'targeted AI' for b in targeted}
reason={names[b]:v for b,v in r['route_reasons'].items()}
for o in r['outcomes']:
    if o['outcome']=='deterministic':
        t=names[o['bank_record_id']]
        actual[t,names[o['invoice_record_id']]]=Decimal(o['amount'])
        status[t]='deterministic'
    else:
        for rid in o.get('record_ids',[]):
            t=names[rid]
            if t in bank:
                if o['outcome']=='blocked': status[t]='blocked'
                else: status.setdefault(t,'joint review' if o['stage']=='dependency' else 'review')
                reason.setdefault(t,o['reason'])
assert set(status)==set(bank)
groups={names[rid]:i for i,g in enumerate(r['partition_groups']) for rid in g}
edges={(names[d['source']],names[d['target']]) for d in r['dependency_decisions'] if d['type']=='reference_candidate'}
assert all(pair in edges and groups[pair[0]]==groups[pair[1]] for pair in truth)
advice={names[b]:v for b,v in r['advice_audit'].items()}
screen=json.loads(Path('joint_and_missed_audit.json').read_text())['one_to_many_screen']
short={a['transaction'] for a in screen if a['shortlisted']}
cases={}
for t in bank:
    scenario=scenarios[bank[t]['scenario_id']]
    if scenario in ('many_to_many','one_to_many'):
        cases[t]=dict(cohort='shortlist' if t in short else scenario,parse=advice.get(t),individual_preflight=preflight.get(t),route=status[t],reason=reason.get(t) if status[t]!='deterministic' else None)
for rid, indices in r['decision_holds'].items():
    t=names[rid]
    if t in cases:
        cases[t]['competing_edges']=[dict(source=names.get(d['source']),target=names.get(d['target']),type=d['type'],reason=d['reason'])
                                     for index in indices for d in [r['dependency_decisions'][index]]]
correct={p for p,v in actual.items() if truth.get(p)==v}
metrics=dict(routes=dict(Counter(status.values())),proposed_pairs=len(actual),exact=len(correct),wrong_amounts=sum(p in truth and truth[p]!=v for p,v in actual.items()),false_positives=len(actual.keys()-truth.keys()),false_negatives=len(truth.keys()-actual.keys()))
result=dict(metrics=metrics,distributions=cases,misses=[dict(transaction=t,invoice=i,reason=reason.get(t,status[t])) for t,i in sorted(truth.keys()-correct)],proposals=[dict(transaction=t,invoice=i,amount=str(v)) for (t,i),v in actual.items()])
assert all(hashlib.sha256(p.read_bytes()).digest()==h for p,h in hashes.items())
Path('m33_shadow_results.json').write_text(json.dumps(result,indent=2))
print(metrics)
for cohort in ('shortlist','one_to_many','many_to_many'):
    print(cohort,Counter((c['parse'],c['route'],c['reason']) for c in cases.values() if c['cohort']==cohort))
