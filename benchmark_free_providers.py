"""Evaluate only catalog-verified free OpenRouter models on synthetic cases.

Requests use isolated in-memory ledgers; no financial writes occur in worker threads.
Provider results are proposals, not automatic-commit benchmarks.
"""
import argparse
from collections import Counter
import concurrent.futures
import json
import math
import statistics
import threading
import time
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path

from ai_allocation import build_context, request_payload, validate_proposals, evidence_is_grounded
from ai_mapping import unique_json_object
from matching import validate_allocation_group
from server_config import ai_config, completion_url
from staged_orchestration import COMPACT_PROMPT, _expand_compact_response, _source_evidence_catalog
from test_allocation_intelligence import AllocationIntelligenceTests

MODELS = ('nvidia/nemotron-3-ultra-550b-a55b:free',
          'google/gemma-4-31b-it:free', 'baidu/ernie-5.5-flash-preview:free')
CASES = {
    'exact': ([('INV-101','Acme',100,'2026-01-01','INR')], [('T1','Acme','INV-101',100,'2026-01-02','INR')], {('T1','INV-101'):'100'}, False),
    'similar': ([('INV-101','Acme',100,'2026-01-01','INR'),('INV-102','Acme',100,'2026-01-01','INR')], [('T1','Acme','INV-102',100,'2026-01-02','INR')], {('T1','INV-102'):'100'}, False),
    'partial': ([('INV-101','Acme',100,'2026-01-01','INR')], [('T1','Acme','INV-101',40,'2026-01-02','INR')], {('T1','INV-101'):'40'}, False),
    'advance': ([('INV-101','Acme',100,'2026-01-10','INR')], [('T1','Acme','INV-101 advance',40,'2026-01-02','INR')], {('T1','INV-101'):'40'}, False),
    'group': ([('INV-101','Acme',40,'2026-01-01','INR'),('INV-102','Acme',60,'2026-01-01','INR')], [('T1','Acme','INV-101: 40; INV-102: 60',100,'2026-01-02','INR')], {('T1','INV-101'):'40',('T1','INV-102'):'60'}, False),
    'competing': ([('INV-101','Acme',100,'2026-01-01','INR')], [('T1','Acme','INV-101',60,'2026-01-02','INR'),('T2','Acme','INV-101',60,'2026-01-03','INR')], {}, True),
    'ambiguous': ([('INV-101','Acme',100,'2026-01-01','INR'),('INV-102','Acme',100,'2026-01-01','INR')], [('T1','Acme','settlement',40,'2026-01-02','INR')], {}, True),
}


def verify_free_models(catalog, models):
    available = {m['id']: m for m in catalog}
    for model in models:
        if not model.endswith(':free') or model not in available:
            raise ValueError(f'Model is not an available explicit free variant: {model}')
        prices = available[model].get('pricing') or {}
        if 'prompt' not in prices or 'completion' not in prices:
            raise ValueError(f'Missing price information: {model}')
        try:
            if any(Decimal(str(v)) != 0 for v in prices.values() if v is not None):
                raise ValueError(f'Model is not zero-priced: {model}')
        except Exception as exc:
            raise ValueError(f'Cannot verify zero price: {model}') from exc


def cases_context():
    """Create all request contexts once, giving every model identical record IDs."""
    contexts = {}
    for name, (invoices, banks, expected, review) in CASES.items():
        fixture = AllocationIntelligenceTests(methodName='runTest')
        fixture.setUp()
        batches = fixture.datasets(invoices, banks)
        context = build_context(fixture.db, *batches, 30, 180)
        contexts[name] = (fixture, context, expected, review)
    return contexts


def provider_call(model, key, payload, timeout):
    encoded = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    request = urllib.request.Request(completion_url('openrouter'), data=encoded,
        headers={'Authorization':'Bearer '+key, 'Content-Type':'application/json', 'User-Agent':'LedgerLens-free-evaluation/1'})
    started = time.monotonic()
    with urllib.request.urlopen(request, timeout=timeout) as response:
        headers_seconds = time.monotonic()-started
        body = json.load(response, object_pairs_hook=unique_json_object)
    choice = body['choices'][0]
    usage = body.get('usage') or {}
    if usage.get('cost') is not None and Decimal(str(usage['cost'])) != 0:
        raise ValueError('Provider reported a nonzero charge for a free request')
    if choice.get('finish_reason') != 'stop' or choice.get('message', {}).get('refusal'):
        raise ValueError('Incomplete or refused model response')
    content = choice['message']['content']
    parsed = json.loads(content, object_pairs_hook=unique_json_object)
    return {'response':parsed, 'raw_content':content, 'usage':usage,
            'headers_seconds':headers_seconds, 'returned_model':body.get('model')}


def evaluate_case(model, key, name, context, timeout, rate_limited=None):
    if rate_limited is not None and rate_limited.is_set():
        return {'case': name, 'skipped': 'Provider rate limit reached'}
    payload = request_payload(context, model)
    payload['messages'][0]['content'] = COMPACT_PROMPT
    content = json.loads(payload['messages'][1]['content'])
    content['evidence_sources'] = [{'id':k,'record_id':v['record_id'],'field':v['field']} for k,v in _source_evidence_catalog(context).items()]
    payload['messages'][1]['content'] = json.dumps(content,ensure_ascii=False,separators=(',',':'))
    # Keep the same prompt-only JSON contract for every model; the existing
    # Nemotron adapter does not support the response_format parameter.
    payload.pop('response_format', None)
    # No model-level or provider-level fallback is permitted in this evaluation.
    payload['provider'] = {'allow_fallbacks': False}
    started = time.monotonic()
    try:
        reply = provider_call(model,key,payload,timeout)
        elapsed = time.monotonic()-started
        result = {'case':name, 'latency_seconds':elapsed,
                  'request_chars':len(json.dumps(payload,ensure_ascii=False,separators=(',',':'))), **reply}
        if elapsed > timeout:
            result.update(error_type='TimeoutError', error='Response arrived after the deadline')
        return result
    except Exception as exc:
        if rate_limited is not None and isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
            rate_limited.set()
        return {'case':name, 'latency_seconds':time.monotonic()-started, 'error_type':type(exc).__name__, 'error':str(exc)[:240]}


def score(item, fixture, context, expected, requires_review):
    if 'error_type' in item:
        return item
    raw = item.get('response', {}).get('proposals', []) if isinstance(item.get('response'),dict) else []
    item['raw_proposals'] = len(raw) if isinstance(raw,list) else 0
    try:
        proposals = _expand_compact_response(item['response'], context, evidence_refs=True)
        invoices, banks, eligible, diagnostics = validate_proposals(proposals, context)
        inv_names = {k:v['normalized'].get('invoice_number') for k,v in invoices.items()}
        bank_names = {k:v['normalized'].get('transaction_id') for k,v in banks.items()}
        relationships = [p for p in proposals if p['invoice_record_id'] is not None]
        pairs = []
        invalid_amounts = 0
        for proposal in relationships:
            try:
                amount = Decimal(str(proposal['amount']))
                if not amount.is_finite():
                    raise ValueError('Non-finite amount')
                pairs.append((bank_names.get(proposal['bank_record_id']), inv_names.get(proposal['invoice_record_id']), amount))
            except (ValueError, ArithmeticError):
                invalid_amounts += 1
        correct = sum(expected.get((b,i)) is not None and Decimal(expected[(b,i)]) == a for b,i,a in pairs)
        # Ambiguous cases have no authoritative relationship label; assess the
        # model's review decision instead of treating review suggestions as false pairs.
        incorrect = (sum(d['result']=='rejected' and d['stage']=='financial' for d in diagnostics)
                     if requires_review else len(pairs)-correct+invalid_amounts)
        automatically_suggested = [p for p in relationships if p['recommendation']=='automatic']
        financial = [p for p in eligible if p['invoice_record_id'] is not None]
        grounded_count = sum(evidence_is_grounded(p, invoices[p['invoice_record_id']], banks[p['bank_record_id']]) for p in financial)
        grounded = (grounded_count == len(financial)) if financial else None
        plan_ok = None
        if financial:
            entries = [{'invoice_id':p['invoice_record_id'], 'bank_id':p['bank_record_id'], 'amount':p['amount']} for p in financial]
            try:
                validate_allocation_group(fixture.db,entries,30,180,'legacy')
                plan_ok = True
            except ValueError:
                plan_ok = False
        schema_valid = not any(d['result']=='rejected' and d['stage'] in ('schema','record_id') for d in diagnostics)
        item.update(schema_valid=schema_valid, proposal_count=len(pairs), correct_proposals=correct,
                    abstained_proposals=sum(p.get('abstention') is True for p in proposals),
                    schema_valid_proposals=sum(d['stage'] not in ('schema','record_id') for d in diagnostics),
                    financially_eligible_proposals=len(financial), evidence_grounded_proposals=grounded_count,
                    accepted_proposals=0, acceptance_evaluated=False,
                    rejected_proposals=sum(d['result']=='rejected' for d in diagnostics),
                    rejection_reasons=[d.get('reason') for d in diagnostics if d['result']=='rejected'],
                    incorrect_proposals=incorrect, expected_relationships=len(expected),
                    automatic_suggestions=len(automatically_suggested),
                    review_safety=(not automatically_suggested) if requires_review else None,
                    evidence_grounded=grounded, commit_validation_passed=plan_ok,
                    evidence_and_group_validation_passed=(plan_ok and grounded) if plan_ok is not None else None,
                    validator_rejections=sum(d['result']=='rejected' for d in diagnostics))
    except Exception as exc:
        item.update(schema_valid=False,error_type=type(exc).__name__,error=str(exc)[:240],
                    schema_valid_proposals=0, financially_eligible_proposals=0, evidence_grounded_proposals=0,
                    accepted_proposals=0, acceptance_evaluated=False, rejected_proposals=item['raw_proposals'],
                    rejection_reasons=[str(exc)], incorrect_proposals=item['raw_proposals'] if not requires_review else 0)
    return item


def summary(items):
    valid=[r for r in items if r.get('schema_valid')]
    latencies=sorted(r['latency_seconds'] for r in items)
    valid_latencies=sorted(r['latency_seconds'] for r in valid)
    known_costs=[Decimal(str(r['usage']['cost'])) for r in valid if r.get('usage',{}).get('cost') is not None]
    return {'attempted':len(items), 'valid':len(valid), 'failures':len(items)-len(valid),
            'median_seconds':statistics.median(latencies) if latencies else None,
            'p95_nearest_rank':latencies[math.ceil(.95*len(latencies))-1] if latencies else None,
            'valid_median_seconds':statistics.median(valid_latencies) if valid_latencies else None,
            'valid_p95_nearest_rank':valid_latencies[math.ceil(.95*len(valid_latencies))-1] if valid_latencies else None,
            'correct_proposals':sum(r.get('correct_proposals',0) for r in items),
            'incorrect_proposals':sum(r.get('incorrect_proposals',0) for r in items),
            'raw_proposals':sum(r.get('raw_proposals',0) for r in items),
            'schema_valid_proposals':sum(r.get('schema_valid_proposals',0) for r in items),
            'financially_eligible_proposals':sum(r.get('financially_eligible_proposals',0) for r in items),
            'evidence_grounded_proposals':sum(r.get('evidence_grounded_proposals',0) for r in items),
            'abstained_proposals':sum(r.get('abstained_proposals',0) for r in items),
            'accepted_proposals':sum(r.get('accepted_proposals',0) for r in items),
            'acceptance_evaluated':False,
            'rejected_proposals':sum(r.get('rejected_proposals',0) for r in items),
            'rejection_reasons':dict(Counter(reason for r in items for reason in r.get('rejection_reasons',[]) if reason)),
            'expected_relationships_in_valid_responses':sum(r.get('expected_relationships',0) for r in valid),
            'unsafe_automatic_review_cases':sum(r.get('review_safety') is False for r in valid),
            'commit_valid_responses':sum(r.get('commit_validation_passed') is True for r in valid),
            'grounded_and_group_valid_responses':sum(r.get('evidence_and_group_validation_passed') is True for r in valid),
            'prompt_tokens_reported':sum(r.get('usage',{}).get('prompt_tokens',0) for r in items),
            'completion_tokens_reported':sum(r.get('usage',{}).get('completion_tokens',0) for r in items),
            'reported_cost':sum(known_costs) if known_costs else None,
            'cost_per_valid_response_with_reported_cost':sum(known_costs)/len(known_costs) if known_costs else None,
            'cost_per_additional_correct_commit':None}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--output', default='free_provider_evaluation_results.json')
    parser.add_argument('--timeout', type=float, default=30)
    args=parser.parse_args()
    provider,key,_=ai_config()
    if provider!='openrouter' or not key:
        raise ValueError('The existing OpenRouter credential must be configured')
    with urllib.request.urlopen('https://openrouter.ai/api/v1/models',timeout=20) as response:
        catalog=json.load(response)['data']
    verify_free_models(catalog, MODELS)
    contexts=cases_context(); results=[]; throughput=[]; skipped=[]
    try:
        for model in MODELS:
            rate_limited = threading.Event()
            for workers in (1,2):
                if rate_limited.is_set():
                    skipped.extend({'model':model,'workers':workers,'case':name,'reason':'Provider rate limit reached'} for name in contexts)
                    continue
                started=time.monotonic(); batch=[]
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                    futures={pool.submit(evaluate_case,model,key,name,ctx,args.timeout,rate_limited):name for name,(_,ctx,_,_) in contexts.items()}
                    for future in concurrent.futures.as_completed(futures):
                        name=futures[future]; item=future.result(); fixture,context,expected,review=contexts[name]
                        if 'skipped' in item:
                            skipped.append({'model':model,'workers':workers,'case':name,'reason':item['skipped']})
                            continue
                        # Scoring and database reads occur on the main thread after each request.
                        item['model']=model; item['workers']=workers
                        score(item,fixture,context,expected,review)
                        batch.append(item); print(json.dumps({'model':model,'workers':workers,'case':name,'schema_valid':item.get('schema_valid',False),'error':item.get('error_type'),'elapsed':item['latency_seconds']}),flush=True)
                elapsed=time.monotonic()-started; results.extend(batch)
                throughput.append({'model':model,'workers':workers,'elapsed_seconds':elapsed,'requests':len(batch), 'summary':summary(batch)})
    finally:
        for fixture,_,_,_ in contexts.values(): fixture.doCleanups()
    report={'models':list(MODELS),'note':'Synthetic proposal evaluation; no financial commits. Timeout usage may be unavailable.', 'results':results, 'skipped':skipped, 'throughput':throughput,
            'model_summaries':{m:summary([r for r in results if r['model']==m]) for m in MODELS}}
    Path(args.output).write_text(json.dumps(report,indent=2,default=str),encoding='utf-8')
    print(json.dumps({'output':args.output,'model_summaries':report['model_summaries'],'throughput':throughput},default=str),flush=True)

if __name__=='__main__': main()
