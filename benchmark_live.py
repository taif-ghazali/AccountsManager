"""Evaluate live shadow proposals and hybrid commits against the supplied fixture."""
import copy, csv, json, time, urllib.request
from pathlib import Path
from decimal import Decimal
from ledger import connect
from benchmark_shadow import _import
from staged_orchestration import orchestrate, configured_provider
from ai_allocation import run
from benchmark_free_providers import verify_free_models
from server_config import ai_config
provider_name, key, selected_model = ai_config()
if provider_name != 'openrouter' or not key:
    raise ValueError('This benchmark requires a configured free OpenRouter model')
with urllib.request.urlopen('https://openrouter.ai/api/v1/models', timeout=20) as response:
    verify_free_models(json.load(response)['data'], [selected_model])
p=Path('LedgerLens_V2_Bigger_Badder_Better')
db=connect(':memory:')
i=_import(db,p/'invoices.csv','invoice'); b=_import(db,p/'bank_transactions.csv','bank')
provider,model=configured_provider()
t=time.monotonic()
shadow=orchestrate(db,i,b,provider=provider,model=model,max_provider_calls=8,timeout=20,compact_output=True)
shadow_seconds=time.monotonic()-t
shadow_usage=copy.deepcopy(provider.metrics)
shadow_usage.update({'calls':shadow['provider_attempts'], 'failed':shadow['provider_failures'],
                     'timeouts':shadow['provider_timeouts'], 'observed_wait_seconds':shadow['provider_wait_seconds']})
names={}
for r in db.execute('SELECT id,normalized FROM record'):
    n=json.loads(r['normalized']); names[r['id']]=n.get('transaction_id') or n.get('invoice_number')
candidates={(names.get(e['source']),names.get(e['target'])) for e in shadow['graph']['edges'] if e['type']=='reference_candidate'}
proposals={(names.get(x['proposal'].get('bank_record_id')),names.get(x['proposal'].get('invoice_record_id'))) for x in shadow['ai_proposals'] if isinstance(x.get('proposal'),dict)}
t=time.monotonic(); result=run(db,i,b,deterministic=True); hybrid_seconds=time.monotonic()-t
actual={}
for r in db.execute("SELECT a.amount_decimal,i.normalized AS invoice,b.normalized AS bank FROM allocation a JOIN record i ON i.id=a.invoice_record_id JOIN record b ON b.id=a.bank_record_id WHERE a.state='confirmed'"):
    iv,bv=json.loads(r['invoice']),json.loads(r['bank']); actual[(bv['transaction_id'],iv['invoice_number'])]=Decimal(r['amount_decimal'])
with (p/'ground_truth_allocations.csv').open(encoding='utf-8-sig',newline='') as f:
    truth={(r['transaction_id'],r['invoice_id']):Decimal(r['allocation_amount']) for r in csv.DictReader(f)}
correct=sum(truth.get(k)==v for k,v in actual.items())
print(json.dumps({'model':model,'truth_pairs':len(truth),'candidate_recalled':len(truth.keys() & candidates),'shadow_proposal_recalled':len(truth.keys() & proposals),'shadow_proposals':len(proposals),'shadow_usage':shadow_usage,'shadow_requests':shadow['request_measurements'],'shadow_seconds':shadow_seconds,'committed_correct':correct,'committed_incorrect':len(actual)-correct,'missed_expected':len(truth)-correct,'review_transactions':db.execute("SELECT count(DISTINCT bank_record_id) FROM allocation_review WHERE status='pending'").fetchone()[0],'allocated_transactions':len({k[0] for k in actual}),'routing':result['routing'],'hybrid_usage':result['usage'],'hybrid_seconds':hybrid_seconds},indent=2),flush=True)
