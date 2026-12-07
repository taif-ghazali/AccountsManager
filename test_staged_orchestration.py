import unittest
import json
import io
import threading
from unittest.mock import Mock, patch
from ledger import import_excel
from staged_orchestration import configured_provider, orchestrate
import test_knowledge_graph


class StagedOrchestrationTests(unittest.TestCase):
    setUp = test_knowledge_graph.GraphProjectionTests.setUp

    def run_plan(self, provider=None, **kwargs):
        return orchestrate(self.db, self.invoice, self.bank, provider=provider, **kwargs)

    def make_ambiguous(self):
        self.bank = import_excel(self.db, b'ID,Party,Description,Amount,Date\nT8,Beta,INV-101,100,2026-01-02\n',
            'ambiguous.csv', 'CSV', 1, {'transaction_id':'1: ID','payer_name':'2: Party', 'description':'3: Description',
            'signed_amount':'4: Amount','transaction_date':'5: Date'}, 'bank', 'INR', None)
        self.tx = self.db.execute('SELECT id FROM record WHERE batch_id=?', (self.bank,)).fetchone()[0]

    def proposal(self, **changes):
        p = {'invoice_record_id':self.inv, 'bank_record_id':self.tx, 'reference':'INV-101', 'amount':'100',
             'relationship_type':'reference', 'evidence':['INV-101'], 'explanation':'Explicit reference',
             'confidence':'high', 'inconsistencies':[], 'recommendation':'review'}
        p.update(changes)
        return p

    def test_exact_match_does_not_call_provider_or_write(self):
        provider = Mock(side_effect=AssertionError('unexpected provider call'))
        before = self.db.total_changes
        result = self.run_plan(provider)
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual([o['outcome'] for o in result['outcomes']], ['deterministic'])
        self.assertTrue(result['outcomes'][0]['evidence_edge_indices'])
        provider.assert_not_called()

    def test_ambiguous_case_uses_bounded_context_and_validates(self):
        self.make_ambiguous()
        provider = Mock(return_value={'proposals':[self.proposal()]})
        result = self.run_plan(provider)
        out = result['outcomes'][0]
        self.assertEqual(out['outcome'], 'validated')
        self.assertTrue(out['review_required'])
        self.assertTrue(out['review_reasons'])
        request = provider.call_args.args[0]
        self.assertIn('graph_relationships', request['messages'][1]['content'])
        relationships = json.loads(request['messages'][1]['content'])['graph_relationships']
        self.assertEqual(relationships[0]['source'], self.tx)
        self.assertEqual(relationships[0]['target'], self.inv)
        self.assertEqual(relationships[0]['decision'], 'HOLD')
        self.assertEqual(relationships[0]['evidence']['excerpt'], 'INV-101')
        self.assertNotIn('target_source', relationships[0]['evidence'])
        measurement = result['request_measurements'][0]
        self.assertEqual((measurement['invoice_count'], measurement['transaction_count']), (1, 1))
        self.assertEqual(measurement['candidate_relationships'], 1)
        self.assertEqual(measurement['status'], 'completed')
        self.assertEqual(measurement['retries'], 0)
        self.assertEqual(provider.call_args.kwargs['timeout'], 30)

    def test_compact_response_is_validated_before_existing_checks(self):
        self.make_ambiguous()
        item={'proposal_id':'p1','group_id':None,'invoice_record_id':self.inv,'bank_record_id':self.tx,
              'reference':'INV-101','amount':'100','evidence':[f'b:{self.tx}:narration'],'decision':'review',
              'reason_code':'conflict','confidence':'medium'}
        result=self.run_plan(lambda request, timeout: {'proposals':[item]},compact_output=True)
        self.assertEqual(result['outcomes'][0]['outcome'],'validated')
        self.assertTrue(result['outcomes'][0]['review_reasons'])
        for changed in ({'invoice_record_id':'invented'}, {'decision':'automatic'}, {'proposal_id':''}, {'amount':10}):
            bad={**item,**changed}
            result=self.run_plan(lambda request, timeout: {'proposals':[bad]},compact_output=True)
            self.assertIn(result['outcomes'][0]['outcome'],('rejected','needs_review'))

    def test_compact_abstention_never_creates_allocation(self):
        self.make_ambiguous()
        item={'proposal_id':'p1','group_id':None,'invoice_record_id':None,'bank_record_id':self.tx,
              'reference':'','amount':None,'evidence':[],'decision':'abstain',
              'reason_code':'insufficient','confidence':'low'}
        result=self.run_plan(lambda request, timeout: {'proposals':[item]},compact_output=True)
        self.assertEqual(result['outcomes'][0]['outcome'],'needs_review')
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0],0)

    def test_unreferenced_ai_suggestion_requires_review_and_two_record_citations(self):
        self.bank = import_excel(self.db, b'ID,Party,Description,Amount,Date\nT9,Acme,Advance payment,40,2026-01-02\n',
            'unreferenced.csv', 'CSV', 1, {'transaction_id':'1: ID','payer_name':'2: Party',
            'description':'3: Description','signed_amount':'4: Amount','transaction_date':'5: Date'}, 'bank', 'INR', None)
        self.tx = self.db.execute('SELECT id FROM record WHERE batch_id=?', (self.bank,)).fetchone()[0]
        item = {'proposal_id':'p1','group_id':None,'invoice_record_id':self.inv,'bank_record_id':self.tx,
                'reference':'INV-101','amount':'40','evidence':[f'i:{self.inv}:invoice_number', f'b:{self.tx}:narration'],
                'decision':'review','reason_code':'advance','confidence':'medium'}
        result = self.run_plan(lambda request, timeout: {'proposals':[item]}, compact_output=True)
        self.assertTrue(any(o['outcome']=='needs_review' and o.get('proposal',{}).get('reference')=='INV-101'
                            and 'absent' in o['reason'] for o in result['outcomes']))
        full = {'invoice_record_id':self.inv, 'bank_record_id':self.tx, 'reference':'INV-101', 'amount':'40',
                'relationship_type':'advance', 'evidence':['INV-101', 'Advance payment'],
                'explanation':'Possible advance', 'confidence':'medium', 'inconsistencies':[], 'recommendation':'review'}
        result = self.run_plan(lambda request, timeout: {'proposals':[full]})
        self.assertTrue(any(o['outcome']=='needs_review' and o.get('proposal',{}).get('reference')=='INV-101'
                            and 'absent' in o['reason'] for o in result['outcomes']))
        for bad in ({**item, 'decision':'automatic', 'confidence':'high'},
                    {**item, 'evidence':[f'b:{self.tx}:narration']},
                    {**item, 'reference':'INVENTED'}):
            result = self.run_plan(lambda request, timeout: {'proposals':[bad]}, compact_output=True)
            self.assertFalse(any(o['outcome']=='validated' for o in result['outcomes']))
            self.assertTrue(any(o['outcome']=='rejected' for o in result['outcomes']))
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 0)

    def test_abstention_remains_visible_beside_automatic_proposal(self):
        self.make_ambiguous()
        auto={'proposal_id':'p1','group_id':None,'invoice_record_id':self.inv,'bank_record_id':self.tx,
              'reference':'INV-101','amount':'100','evidence':[f'b:{self.tx}:narration'],
              'decision':'automatic','reason_code':'reference','confidence':'high'}
        abstain={'proposal_id':'p2','group_id':None,'invoice_record_id':None,'bank_record_id':self.tx,
                 'reference':'','amount':None,'evidence':[],'decision':'abstain',
                 'reason_code':'insufficient','confidence':'low'}
        result=self.run_plan(lambda request,timeout:{'proposals':[auto,abstain]},compact_output=True)
        holds=[o for o in result['outcomes'] if o['outcome']=='needs_review' and o.get('proposal',{}).get('abstention')]
        self.assertEqual(len(holds),1)
        self.assertEqual(holds[0]['proposal']['model_proposal_id'],'p2')
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0],0)

    def test_evidence_references_resolve_only_selected_source_records(self):
        from staged_orchestration import _expand_compact_response
        from ai_allocation import build_context, evidence_is_grounded
        context=build_context(self.db,self.invoice,self.bank,30,180)
        item={'proposal_id':'p1','group_id':None,'invoice_record_id':self.inv,'bank_record_id':self.tx,
              'reference':'INV-101','amount':'100','evidence':[f'b:{self.tx}:narration'],
              'decision':'automatic','reason_code':'reference','confidence':'high'}
        proposal,=_expand_compact_response({'proposals':[item]},context,evidence_refs=True)
        self.assertEqual(proposal['evidence'],['INV-101'])
        self.assertEqual(proposal['evidence_refs'],item['evidence'])
        self.assertTrue(evidence_is_grounded(proposal,context['invoices'][0],context['transactions'][0]))
        for ref in ('invented', f'b:{self.inv}:narration', f'b:{self.tx}:signed_amount'):
            with self.assertRaises(ValueError):
                _expand_compact_response({'proposals':[{**item,'evidence':[ref]}]},context,evidence_refs=True)

    def test_independent_partitions_namespace_identical_model_ids(self):
        from staged_orchestration import _namespace_proposals
        from ai_allocation import validate_proposals, build_context
        context=build_context(self.db,self.invoice,self.bank,30,180)
        first={'proposal_id':'p1','group_id':None,'invoice_record_id':self.inv,'bank_record_id':self.tx,
               'reference':'INV-101','amount':'40','evidence':['INV-101'],'relationship_type':'reference',
               'explanation':'reference','confidence':'high','inconsistencies':[],'recommendation':'automatic'}
        # Independent IDs must remain distinct even if a provider reuses p1.
        a=_namespace_proposals([dict(first)],['partition-a'])[0]
        b=_namespace_proposals([dict(first,bank_record_id='another-bank')],['partition-b'])[0]
        self.assertNotEqual(a['proposal_id'],b['proposal_id'])
        self.assertEqual((a['model_proposal_id'],b['model_proposal_id']),('p1','p1'))
        other=dict(context['transactions'][0],record_id='another-bank')
        context['transactions'].append(other)
        self.assertEqual(len(validate_proposals([a,b],context)[2]),2)

    def test_compact_group_retains_amounts_ids_and_evidence(self):
        from staged_orchestration import _expand_compact_response
        context={'invoices':[{'record_id':'i1'},{'record_id':'i2'}], 'transactions':[{'record_id':'b1'}]}
        items=[{'proposal_id':'p'+str(i),'group_id':'g1','invoice_record_id':'i'+str(i),
                'bank_record_id':'b1','reference':'INV-'+str(i),'amount':amount,
                'evidence':['INV-'+str(i)+': '+amount], 'decision':'automatic',
                'reason_code':'group','confidence':'high'} for i,amount in [(1,'30'),(2,'20')]]
        expanded=_expand_compact_response({'proposals':items},context)
        self.assertEqual([(p['group_id'],p['amount'],p['evidence']) for p in expanded],
                         [('g1','30',['INV-1: 30']),('g1','20',['INV-2: 20'])])

    def test_partition_only_calls_provider_for_allowed_fallback_transactions(self):
        self.make_ambiguous()
        provider = Mock(return_value={'proposals': []})
        result = self.run_plan(provider, allowed_transaction_ids=set())
        provider.assert_not_called()
        self.assertEqual(result['provider_attempts'], 0)
        self.assertEqual(result['provider_bank_ids'], [])
        result = self.run_plan(provider, allowed_transaction_ids={self.tx})
        self.assertEqual(result['provider_bank_ids'], [self.tx])

    def test_unknown_record_and_unsupported_evidence_rejected(self):
        self.make_ambiguous()
        for proposal in (self.proposal(invoice_record_id='invented'), self.proposal(evidence=['made up']),
                         self.proposal(reference='made up'), self.proposal(amount='-1')):
            result = self.run_plan(lambda request, timeout: {'proposals':[proposal]})
            self.assertEqual(result['outcomes'][0]['outcome'], 'rejected')

    def test_duplicate_proposals_both_rejected(self):
        self.make_ambiguous()
        result = self.run_plan(lambda request, timeout: {'proposals':[self.proposal(), self.proposal()]})
        self.assertEqual([o['outcome'] for o in result['outcomes']], ['rejected', 'rejected'])

    def test_provider_failure_malformed_response_and_budget(self):
        self.make_ambiguous()
        def fail(request, timeout):
            raise TimeoutError('timed out')
        for provider in (fail, lambda request, timeout: 'invalid'):
            self.assertEqual(self.run_plan(provider)['outcomes'][0]['outcome'], 'needs_review')
        provider = Mock()
        self.assertEqual(self.run_plan(provider, max_request_chars=1)['outcomes'][0]['outcome'], 'blocked')
        provider.assert_not_called()
        result = self.run_plan(provider, max_provider_calls=0)
        self.assertEqual(result['outcomes'][0]['outcome'], 'needs_review')
        self.assertIn('budget', result['outcomes'][0]['reason'])
        self.assertEqual(result['provider_attempts'], 0)
        provider.assert_not_called()

    def test_nonresponsive_provider_is_timed_out(self):
        self.make_ambiguous()
        event = threading.Event()
        try:
            result = self.run_plan(lambda request, timeout: event.wait(5), timeout=0.05)
            self.assertEqual(result['outcomes'][0]['outcome'], 'needs_review')
            self.assertIn('TimeoutError', result['outcomes'][0]['reason'])
            self.assertEqual(result['provider_attempts'], 1)
            self.assertEqual(result['provider_failures'], 1)
            self.assertEqual(result['provider_timeouts'], 1)
        finally:
            event.set()

    def test_configured_provider_adapter_uses_existing_configuration(self):
        response = {'choices':[{'finish_reason':'stop', 'message':{'content':'{"proposals": []}'}}]}
        with patch('server_config.ai_config', return_value=('groq', 'test-key', 'test-model')):
            provider, model = configured_provider()
            with patch('urllib.request.urlopen', return_value=io.BytesIO(json.dumps(response).encode())) as urlopen:
                self.assertEqual(provider({'model':model}, timeout=4), {'proposals':[]})
        self.assertEqual(model, 'test-model')
        self.assertEqual(urlopen.call_args.kwargs['timeout'], 4)
        timing = provider.metrics['partitions'][0]
        self.assertGreater(timing['request_bytes'], 0)
        self.assertGreaterEqual(timing['headers_seconds'], 0)
        self.assertGreaterEqual(timing['body_read_seconds'], 0)
        self.assertGreaterEqual(timing['proposal_parse_seconds'], 0)

    def test_free_openrouter_request_disables_provider_fallback(self):
        response = {'choices':[{'finish_reason':'stop','message':{'content':'{"proposals": []}'}}]}
        with patch('server_config.ai_config',return_value=('openrouter','test-key','vendor/model:free')):
            provider,_=configured_provider()
            with patch('urllib.request.urlopen',return_value=io.BytesIO(json.dumps(response).encode())) as call:
                provider({'model':'vendor/model:free'},timeout=4)
        payload=json.loads(call.call_args.args[0].data)
        self.assertIs(payload['provider']['allow_fallbacks'],False)

    def test_reversed_transaction_rejects_proposal(self):
        self.make_ambiguous()
        row = self.db.execute('SELECT normalized FROM record WHERE id=?', (self.tx,)).fetchone()
        normalized = json.loads(row['normalized'])
        normalized['transaction_status'] = 'reversed'
        self.db.execute('UPDATE record SET normalized=? WHERE id=?', (json.dumps(normalized), self.tx))
        result = self.run_plan(lambda request, timeout: {'proposals':[self.proposal()]})
        self.assertFalse(any(o['outcome'] in ('validated', 'deterministic') for o in result['outcomes']))

    def test_blank_status_remains_eligible(self):
        self.assertEqual(self.run_plan()['outcomes'][0]['outcome'], 'deterministic')

    def test_currency_mismatch_and_invoice_overpayment_rejected(self):
        self.make_ambiguous()
        proposal = self.proposal(amount='101')
        self.assertEqual(self.run_plan(lambda request, timeout: {'proposals':[proposal]})['outcomes'][0]['outcome'], 'rejected')
        row = self.db.execute('SELECT normalized FROM record WHERE id=?', (self.tx,)).fetchone()
        normalized = json.loads(row['normalized'])
        normalized['currency'] = 'USD'
        self.db.execute('UPDATE record SET normalized=? WHERE id=?', (json.dumps(normalized), self.tx))
        out = self.run_plan(lambda request, timeout: {'proposals':[self.proposal()]})['outcomes'][0]
        self.assertEqual(out['outcome'], 'rejected')

    def test_existing_partial_allocation_reduces_available_balance(self):
        from matching import confirm_allocation
        confirm_allocation(self.db, self.inv, self.tx, '50')
        self.make_ambiguous()
        result = self.run_plan(lambda request, timeout: {'proposals':[self.proposal(amount='100')]})
        self.assertFalse(any(o['outcome'] == 'validated' for o in result['outcomes']))

    def test_amount_only_candidate_is_not_deterministic(self):
        self.bank = import_excel(self.db, b'ID,Party,Description,Amount,Date\nT9,Acme,Payment,100,2026-01-02\n',
            'amount-only.csv', 'CSV', 1, {'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description',
            'signed_amount':'4: Amount','transaction_date':'5: Date'}, 'bank','INR',None)
        result = self.run_plan()
        self.assertFalse(any(o['outcome'] == 'deterministic' for o in result['outcomes']))
        self.assertTrue(any(o['outcome'] == 'needs_review' for o in result['outcomes']))

    def test_provider_cannot_select_an_invoice_from_another_import(self):
        self.make_ambiguous()
        other = import_excel(self.db, b'Invoice,Party,Amount,Date\nINV-999,Acme,100,2026-01-01\n',
            'other-invoice.csv', 'CSV', 1, {'invoice_number':'1: Invoice','counterparty':'2: Party','invoice_amount':'3: Amount','invoice_date':'4: Date'}, 'invoice', 'INR', 'receivable')
        other_id = self.db.execute('SELECT id FROM record WHERE batch_id=?', (other,)).fetchone()[0]
        result = self.run_plan(lambda request, timeout: {'proposals':[self.proposal(invoice_record_id=other_id)]})
        self.assertEqual(result['outcomes'][0]['outcome'], 'rejected')

    def test_cross_partition_hold_is_included_in_request(self):
        self.invoice = import_excel(self.db, b'Invoice,Party,Amount,Date\nINV-1235,Acme,100,2026-01-01\nINV-1236,Acme,100,2026-01-01\n',
            'candidates.csv', 'CSV', 1, {'invoice_number':'1: Invoice','counterparty':'2: Party','invoice_amount':'3: Amount','invoice_date':'4: Date'}, 'invoice', 'INR', 'receivable')
        self.bank = import_excel(self.db, b'ID,Party,Description,Amount,Date\nT8,Beta,INV-1235,100,2026-01-02\n',
            'candidate-bank.csv', 'CSV', 1, {'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description','signed_amount':'4: Amount','transaction_date':'5: Date'}, 'bank', 'INR', None)
        provider = Mock(return_value={'proposals':[]})
        result = self.run_plan(provider)
        self.assertTrue(any(d['decision']=='HOLD' and not d['connects'] for d in result['dependency_decisions']))
        payload = json.loads(provider.call_args.args[0]['messages'][1]['content'])
        self.assertEqual(len(payload['invoices']), 2)
        self.assertTrue(any(r['decision']=='HOLD' and not r['connects'] for r in payload['graph_relationships']))

    def test_corroborated_multiple_claims_keep_competitors_and_make_fuzzy_informational(self):
        self.invoice = import_excel(self.db, b'Invoice,Party,Amount,Date\nINV-0271,Acme,100,2026-01-01\nINV-0272,Acme,100,2026-01-01\nINV-0273,Beta,100,2026-01-01\n',
            'multi.csv','CSV',1,{'invoice_number':'1: Invoice','counterparty':'2: Party','invoice_amount':'3: Amount','invoice_date':'4: Date'},'invoice','INR','receivable')
        self.bank = import_excel(self.db, b'ID,Party,Description,Amount,Date\nT9,Acme,INV-0271/INV-0272,150,2026-01-02\n',
            'multi-bank.csv','CSV',1,{'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description','signed_amount':'4: Amount','transaction_date':'5: Date'},'bank','INR',None)
        provider = Mock(return_value={'proposals':[]})
        result = self.run_plan(provider)
        content = json.loads(provider.call_args.args[0]['messages'][1]['content'])
        self.assertEqual({i['invoice_number'] for i in content['invoices']}, {'INV-0271','INV-0272'})
        self.assertTrue(any(e['handling']=='informational_superseded' and e['decision']['decision']=='HOLD'
                            for e in result['dependency_evaluations']))

    def test_numeric_reference_from_another_field_remains_a_competitor(self):
        self.invoice = import_excel(self.db, b'Invoice,Party,Amount,Date\nINV-20123,Acme,100,2026-01-01\nINV-0123,Acme,100,2026-01-01\n',
            'numeric.csv','CSV',1,{'invoice_number':'1: Invoice','counterparty':'2: Party','invoice_amount':'3: Amount','invoice_date':'4: Date'},'invoice','INR','receivable')
        self.bank = import_excel(self.db, b'ID,Party,Description,Reference,Amount,Date\nT9,Acme,INV-20123,0123,100,2026-01-02\n',
            'numeric-bank.csv','CSV',1,{'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description','reference':'4: Reference','signed_amount':'5: Amount','transaction_date':'6: Date'},'bank','INR',None)
        provider = Mock(return_value={'proposals':[]})
        result = self.run_plan(provider)
        content = json.loads(provider.call_args.args[0]['messages'][1]['content'])
        self.assertEqual({i['invoice_number'] for i in content['invoices']}, {'INV-20123','INV-0123'})
        other = next(i['record_id'] for i in content['invoices'] if i['invoice_number']=='INV-0123')
        self.assertFalse(any(e['decision']['target']==other and e['handling']=='informational_superseded'
                             for e in result['dependency_evaluations']))

    def test_separate_numeric_token_in_same_field_remains_a_competitor(self):
        self.invoice = import_excel(self.db, b'Invoice,Party,Amount,Date\nINV-20123,Acme,100,2026-01-01\nINV-0123,Acme,100,2026-01-01\n',
            'same-field.csv','CSV',1,{'invoice_number':'1: Invoice','counterparty':'2: Party','invoice_amount':'3: Amount','invoice_date':'4: Date'},'invoice','INR','receivable')
        self.bank = import_excel(self.db, b'ID,Party,Description,Amount,Date\nT9,Acme,INV-20123 / 0123,100,2026-01-02\n',
            'same-field-bank.csv','CSV',1,{'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description','signed_amount':'4: Amount','transaction_date':'5: Date'},'bank','INR',None)
        provider = Mock(return_value={'proposals':[]})
        result = self.run_plan(provider)
        content = json.loads(provider.call_args.args[0]['messages'][1]['content'])
        self.assertEqual({i['invoice_number'] for i in content['invoices']}, {'INV-20123','INV-0123'})
        other = next(i['record_id'] for i in content['invoices'] if i['invoice_number']=='INV-0123')
        self.assertFalse(any(e['decision']['target']==other and e['handling']=='informational_superseded'
                             for e in result['dependency_evaluations']))

    def test_independent_cases_produce_separate_requests(self):
        self.invoice = import_excel(self.db, b'Invoice,Party,Amount,Date\nALPHA-1234,Acme,100,2026-01-01\nZEBRA-9876,Beta,100,2026-01-01\n',
            'independent.csv','CSV',1,{'invoice_number':'1: Invoice','counterparty':'2: Party','invoice_amount':'3: Amount','invoice_date':'4: Date'},'invoice','INR','receivable')
        self.bank = import_excel(self.db, b'ID,Party,Description,Amount,Date\nT1,Other,ALPHA-1234,100,2026-01-02\nT2,Other,ZEBRA-9876,100,2026-01-02\n',
            'independent-bank.csv','CSV',1,{'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description','signed_amount':'4: Amount','transaction_date':'5: Date'},'bank','INR',None)
        provider = Mock(return_value={'proposals':[]})
        self.run_plan(provider)
        self.assertEqual(provider.call_count, 2)
        self.assertTrue(all(len(json.loads(call.args[0]['messages'][1]['content'])['invoices']) == 1 for call in provider.call_args_list))

    def test_provider_failure_preserves_independent_deterministic_result(self):
        self.invoice = import_excel(self.db, b'Invoice,Party,Amount,Date\nALPHA-1234,Acme,100,2026-01-01\nZEBRA-9876,Beta,100,2026-01-01\n',
            'failure-invoices.csv','CSV',1,{'invoice_number':'1: Invoice','counterparty':'2: Party','invoice_amount':'3: Amount','invoice_date':'4: Date'},'invoice','INR','receivable')
        self.bank = import_excel(self.db, b'ID,Party,Description,Amount,Date\nT1,Acme,ALPHA-1234,100,2026-01-02\nT2,Other,ZEBRA-9876,100,2026-01-02\n',
            'failure-bank.csv','CSV',1,{'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description','signed_amount':'4: Amount','transaction_date':'5: Date'},'bank','INR',None)
        def provider(request, timeout):
            raise TimeoutError('provider timeout')
        result = self.run_plan(provider)
        self.assertEqual(sum(o['outcome']=='deterministic' for o in result['outcomes']), 1)
        self.assertTrue(any(o['outcome']=='needs_review' and 'TimeoutError' in o.get('reason','') for o in result['outcomes']))

    def test_late_response_after_timeout_never_becomes_proposal(self):
        self.make_ambiguous()
        release, finished = threading.Event(), threading.Event()
        def provider(request, timeout):
            release.wait(2)
            finished.set()
            return {'proposals':[self.proposal()]}
        result = self.run_plan(provider, timeout=0.05)
        release.set()
        self.assertTrue(finished.wait(1))
        self.assertEqual(result['ai_proposals'], [])
        self.assertFalse(any(o['outcome']=='validated' for o in result['outcomes']))

    def test_same_customer_capacity_candidates_are_not_omitted_without_reference(self):
        self.invoice = import_excel(self.db, b'Invoice,Party,Amount,Date\nALPHA-1234,Acme,100,2026-01-01\nZEBRA-9876,Acme,100,2026-01-01\n',
            'capacity.csv','CSV',1,{'invoice_number':'1: Invoice','counterparty':'2: Party','invoice_amount':'3: Amount','invoice_date':'4: Date'},'invoice','INR','receivable')
        self.bank = import_excel(self.db, b'ID,Party,Description,Amount,Date\nT9,Acme,Payment,100,2026-01-02\n',
            'capacity-bank.csv','CSV',1,{'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description','signed_amount':'4: Amount','transaction_date':'5: Date'},'bank','INR',None)
        provider = Mock(return_value={'proposals':[]})
        self.run_plan(provider)
        content = json.loads(provider.call_args.args[0]['messages'][1]['content'])
        self.assertEqual({i['invoice_number'] for i in content['invoices']}, {'ALPHA-1234','ZEBRA-9876'})

    def test_partial_provider_response_leaves_other_transaction_in_review(self):
        self.bank = import_excel(self.db, b'ID,Party,Description,Amount,Date\nT8,Beta,INV-101,40,2026-01-02\nT9,Beta,INV-101,40,2026-01-02\n',
            'partial-bank.csv','CSV',1,{'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description','signed_amount':'4: Amount','transaction_date':'5: Date'},'bank','INR',None)
        ids = [r[0] for r in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (self.bank,))]
        self.tx = ids[0]
        result = self.run_plan(lambda request, timeout: {'proposals':[self.proposal(amount='40')]})
        self.assertTrue(any(o['outcome']=='needs_review' and ids[1] in o.get('record_ids',[]) for o in result['outcomes']))

    def test_currency_mismatch_boundary_remains_visible_without_joining(self):
        self.bank = import_excel(self.db, b'ID,Party,Description,Amount,Date\nT9,Acme,Payment,100,2026-01-02\n',
            'unreferenced.csv', 'CSV', 1, {'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description',
            'signed_amount':'4: Amount','transaction_date':'5: Date'}, 'bank','INR',None)
        row = self.db.execute('SELECT normalized FROM record WHERE id=?', (self.inv,)).fetchone()
        normalized = json.loads(row['normalized'])
        normalized['currency'] = 'USD'
        self.db.execute('UPDATE record SET normalized=? WHERE id=?', (json.dumps(normalized), self.inv))
        result = self.run_plan()
        evaluation = result['dependency_evaluations'][0]
        self.assertEqual(evaluation['handling'], 'independent_currency_mismatch')
        self.assertEqual(evaluation['decision']['decision'], 'HOLD')

    def test_missing_currency_does_not_discharge_boundary(self):
        self.bank = import_excel(self.db, b'ID,Party,Description,Amount,Date\nT9,Acme,Payment,100,2026-01-02\n',
            'missing-currency.csv', 'CSV', 1, {'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description',
            'signed_amount':'4: Amount','transaction_date':'5: Date'}, 'bank','INR',None)
        row = self.db.execute('SELECT normalized FROM record WHERE id=?', (self.inv,)).fetchone()
        normalized = json.loads(row['normalized'])
        normalized['currency'] = None
        self.db.execute('UPDATE record SET normalized=? WHERE id=?', (json.dumps(normalized), self.inv))
        result = self.run_plan()
        self.assertFalse(any(e['handling']=='independent_currency_mismatch' for e in result['dependency_evaluations']))
        self.assertTrue(any(d['type']=='possible_shared_capacity' and d['decision']=='HOLD' for d in result['dependency_decisions']))

    def test_invoice_needs_attention_is_excluded(self):
        self.db.execute('UPDATE record SET issues=? WHERE id=?', ('{"errors":["bad"]}', self.inv))
        result = self.run_plan()
        self.assertTrue(any(o['outcome']=='blocked' and self.inv in o['record_ids'] for o in result['outcomes']))
        self.assertFalse(any(o['outcome']=='deterministic' for o in result['outcomes']))

    def test_boundary_dependency_is_preserved(self):
        inv = import_excel(self.db, b'Invoice,Party,Amount,Date\nINV-102,Acme,100,2026-01-01\n', 'other.csv', 'CSV', 1,
            {'invoice_number':'1: Invoice','counterparty':'2: Party','invoice_amount':'3: Amount','invoice_date':'4: Date'}, 'invoice', 'INR', 'receivable')
        # An invoice from another import can never be passed to a provider.
        result = self.run_plan()
        other = self.db.execute('SELECT id FROM record WHERE batch_id=?', (inv,)).fetchone()[0]
        self.assertNotIn(other, [n['id'] for n in result['graph']['nodes']])


if __name__ == '__main__':
    unittest.main()
