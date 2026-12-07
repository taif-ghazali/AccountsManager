import json,statistics,time,urllib.request
from test_allocation_intelligence import AllocationIntelligenceTests
from ai_allocation import build_context, request_payload, validate_proposals
from matching import validate_allocation_group
from staged_orchestration import configured_provider, _invoke_provider, _expand_compact_response, _source_evidence_catalog, COMPACT_PROMPT
from benchmark_free_providers import verify_free_models
from server_config import ai_config
name,key,selected_model=ai_config()
if name!='openrouter' or not key:
 raise ValueError('This benchmark requires a configured free OpenRouter model')
with urllib.request.urlopen('https://openrouter.ai/api/v1/models',timeout=20) as response:
 verify_free_models(json.load(response)['data'],[selected_model])
provider,model=configured_provider(); results=[]; stop=False
for n in (1,2,4):
 f=AllocationIntelligenceTests(methodName='runTest'); f.setUp()
 invoices=[(f'INV-{101+i}',f'Customer{i}',100,'2026-01-01','INR') for i in range(n)]
 banks=[(f'T{i}',f'Customer{i}',f'INV-{101+i}: 40 advance',40,'2026-01-02','INR') for i in range(n)]
 batches=f.datasets(invoices,banks); context=build_context(f.db,*batches,30,180)
 payload=request_payload(context,model); payload['messages'][0]['content']=COMPACT_PROMPT
 content=json.loads(payload['messages'][1]['content']); content['evidence_sources']=[{'id':k,'record_id':v['record_id'],'field':v['field']} for k,v in _source_evidence_catalog(context).items()]; payload['messages'][1]['content']=json.dumps(content,separators=(',',':'))
 for attempt in range(3):
  t=time.monotonic(); item={'n':n,'attempt':attempt+1,'request_chars':len(json.dumps(payload,separators=(',',':')))}
  try:
   response=_invoke_provider(provider,payload,30); item['elapsed_seconds']=time.monotonic()-t
   proposals=_expand_compact_response(response,context,evidence_refs=True); _,_,eligible,diags=validate_proposals(proposals,context)
   item.update(schema_valid=True, proposals=len(proposals), valid_proposals=len(eligible),response_fields=[sorted(p.keys()) for p in response['proposals']], response_chars=len(json.dumps(response)))
   passed=0
   for p in eligible:
    if p['invoice_record_id'] is None: continue
    try:
     validate_allocation_group(f.db,[{'invoice_id':p['invoice_record_id'],'bank_id':p['bank_record_id'],'amount':p['amount']}],30,180,'legacy'); passed+=1
    except ValueError: pass
   item['commit_validation_passed']=passed
   if provider.metrics['partitions']: item['provider']=provider.metrics['partitions'][-1]
  except Exception as e:
   item.update(elapsed_seconds=time.monotonic()-t,schema_valid=False,error_type=type(e).__name__,error=str(e)[:200])
   if isinstance(e,TimeoutError): stop=True
  results.append(item); print(json.dumps(item),flush=True)
  if stop: break
 f.doCleanups()
 if stop: break
for n in (1,2,4):
 samples=[r for r in results if r['n']==n]; values=sorted(r['elapsed_seconds'] for r in samples)
 print(json.dumps({'n':n,'attempted':len(samples),'successes':sum(bool(r['schema_valid']) for r in samples),'median':statistics.median(values) if values else None,'p95_nearest_rank':values[-1] if values else None}),flush=True)
