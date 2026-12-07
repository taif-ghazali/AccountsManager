import threading
import urllib.error
from unittest.mock import patch
import pytest
from benchmark_free_providers import verify_free_models, summary, evaluate_case


def test_only_explicitly_free_zero_priced_catalog_models_are_allowed():
    free = {'id':'sample/model:free','pricing':{'prompt':'0','completion':'0'}}
    verify_free_models([free], ['sample/model:free'])
    for model, catalog in [('sample/model', [free]), ('sample/model:free', []),
                           ('sample/model:free', [{**free,'pricing':{'prompt':'0','completion':'0.01'}}]),
                           ('sample/model:free', [{**free,'pricing':{'prompt':'0'}}])]:
        with pytest.raises(ValueError):
            verify_free_models(catalog,[model])


def test_failed_requests_are_not_counted_as_valid_or_successful():
    report = summary([{'schema_valid':True,'latency_seconds':1,'correct_proposals':1,'usage':{'prompt_tokens':10,'completion_tokens':5,'cost':0}},
                      {'error_type':'TimeoutError','latency_seconds':30}])
    assert (report['attempted'], report['valid'], report['failures']) == (2,1,1)
    assert report['correct_proposals'] == 1
    assert report['prompt_tokens_reported'] == 10
    assert report['valid_median_seconds'] == 1


def test_rate_limited_model_skips_future_requests():
    stopped = threading.Event()
    stopped.set()
    result = evaluate_case('sample/model:free', 'unused', 'case', {}, 30, stopped)
    assert result == {'case': 'case', 'skipped': 'Provider rate limit reached'}


def test_http_429_stops_new_calls_for_model():
    from benchmark_free_providers import cases_context
    contexts = cases_context()
    try:
        _, context, _, _ = contexts['exact']
        stopped = threading.Event()
        error = urllib.error.HTTPError('https://example.invalid',429,'rate limited',{},None)
        with patch('benchmark_free_providers.provider_call',side_effect=error) as provider:
            result = evaluate_case('sample/model:free','unused','exact',context,30,stopped)
            skipped = evaluate_case('sample/model:free','unused','exact',context,30,stopped)
        assert result['error_type'] == 'HTTPError'
        assert stopped.is_set()
        assert 'skipped' in skipped
        assert provider.call_count == 1
    finally:
        for fixture, _, _, _ in contexts.values():
            fixture.doCleanups()


def test_financially_invalid_raw_proposal_is_counted_as_incorrect():
    from benchmark_free_providers import cases_context, score
    contexts=cases_context()
    try:
        fixture, context, expected, review = contexts['partial']
        inv=context['invoices'][0]['record_id']; bank=context['transactions'][0]['record_id']
        proposal={'proposal_id':'p1','group_id':None,'invoice_record_id':inv,'bank_record_id':bank,
                  'reference':'INV-101','amount':'999','evidence':[f'b:{bank}:narration'],
                  'decision':'automatic','reason_code':'partial','confidence':'high'}
        item=score({'response':{'proposals':[proposal]},'latency_seconds':1},fixture,context,expected,review)
        assert item['raw_proposals']==1
        assert item['incorrect_proposals']==1
        assert item['rejected_proposals']==1
        assert item['financially_eligible_proposals']==0
        assert item['rejection_reasons']
        aggregate=summary([item])
        assert aggregate['raw_proposals']==1
        assert aggregate['incorrect_proposals']==1
        assert aggregate['rejected_proposals']==1
        assert aggregate['rejection_reasons']
        assert aggregate['acceptance_evaluated'] is False
    finally:
        for fixture, _, _, _ in contexts.values(): fixture.doCleanups()
