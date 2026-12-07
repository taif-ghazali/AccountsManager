import unittest
from unittest.mock import patch
from ai_allocation import run
from allocation_balances import balances
from test_allocation_intelligence import AllocationIntelligenceTests


class ExperimentalRoutingTests(AllocationIntelligenceTests):
    test_partial_group_excess_and_rerun_after_reversal = None
    test_consolidated_payment_and_ambiguous_split = None
    test_exceptions_and_user_decisions = None

    def test_explicit_reference_bypasses_provider_in_both_modes(self):
        for mode in ('fresh', 'continue'):
            with self.subTest(mode=mode):
                self.setUp()
                batches = self.datasets([('INV-101','Acme',100,'2026-01-01','INR')],
                                        [('T1','Acme','INV-101 ADV1',40,'2026-01-02','INR')])
                with patch('ai_allocation.model_proposals', side_effect=AssertionError('unexpected provider call')):
                    result=run(self.db,*batches,mode=mode,deterministic=True)
                    repeated=run(self.db,*batches,deterministic=True)
                self.assertEqual(len(result['executed']),1)
                self.assertEqual(result['routing']['resolved_without_ai'],1)
                self.assertEqual(result['routing']['ai_calls'],0)
                self.assertEqual(len(repeated['executed']),0)
                self.assertEqual(balances(self.db,batches[0])[0]['remaining'],60)

    def test_context_loads_bank_relationships_once(self):
        from ai_allocation import build_context
        from bank_relationships import relationship_states
        batches = self.datasets([('INV-101','Acme',100,'2026-01-01','INR')],
                                [('T1','Acme','INV-101',40,'2026-01-02','INR'),
                                 ('T2','Acme','INV-101',20,'2026-01-03','INR')])
        expected = relationship_states(self.db)
        with patch('ai_allocation.relationship_states', wraps=relationship_states) as loader:
            context = build_context(self.db, *batches, 30, 180)
        self.assertEqual(loader.call_count, 1)
        for bank in context['transactions']:
            self.assertEqual(bank['bank_relationships'], expected[bank['record_id']])

    def test_explicit_distribution_is_atomic_without_provider(self):
        batches=self.datasets([('INV-101','Acme',100,'2026-01-01','INR'),('INV-102','Acme',100,'2026-01-01','INR')],
                              [('T1','Acme','INV-101: 30; INV-102: 20',50,'2026-01-02','INR')])
        with patch('ai_allocation.model_proposals', side_effect=AssertionError('unexpected provider call')):
            result=run(self.db,*batches,deterministic=True)
        self.assertEqual(len(result['executed']),2)
        self.assertEqual([r['remaining'] for r in balances(self.db,batches[0])],[70,80])
        self.assertEqual(result['routing']['resolved_without_ai'],1)

    def test_fallback_is_filtered_and_does_not_send_resolved_payment(self):
        batches=self.datasets([('INV-101','Acme',100,'2026-01-01','INR'),('INV-202','Beta',100,'2026-01-01','INR')],
                              [('T1','Acme','INV-101',40,'2026-01-02','INR'),('T2','Beta','October settlement',20,'2026-01-02','INR')])
        def provider(context, *args):
            self.assertEqual(len(context['transactions']),1)
            self.assertEqual(context['transactions'][0]['normalized']['transaction_id'],'T2')
            self.assertEqual(len(context['invoices']),1)
            return [], {'model':'test','response_id':'r'}
        with patch('ai_allocation.model_proposals',side_effect=provider):
            result=run(self.db,*batches,deterministic=True)
        self.assertEqual((result['routing']['resolved_without_ai'],result['routing']['sent_to_ai']),(1,1))
        self.assertEqual(len(result['executed']),1)
        self.assertEqual(result['routing_details'], [{'Transaction':'T1','Route':'Deterministic','Outcome':'Allocated'}, {'Transaction':'T2','Route':'AI fallback','Outcome':'No proposal'}])

    def test_oversized_fallback_preserves_safe_allocations_and_reviews_unsent_payment(self):
        from ai_allocation import RequestTooLarge
        batches=self.datasets([('INV-101','Acme',100,'2026-01-01','INR'),('INV-202','Beta',100,'2026-01-01','INR')],
                              [('T1','Acme','INV-101',40,'2026-01-02','INR'),('T2','Beta','October settlement',20,'2026-01-02','INR')])
        with patch('ai_allocation.request_payload', side_effect=RequestTooLarge('too large')), \
             patch('staged_orchestration.configured_provider', side_effect=ValueError('provider unavailable')), \
             patch('ai_allocation.model_proposals', side_effect=AssertionError('provider must not be called')):
            result=run(self.db,*batches,deterministic=True)
        self.assertEqual(len(result['executed']),1)
        self.assertEqual(len(result['review']),1)
        self.assertEqual(result['routing']['sent_to_ai'],0)
        self.assertTrue(result['routing']['fallback_request_too_large'])
        self.assertEqual(self.db.execute("SELECT count(*) FROM allocation_review WHERE status='pending'").fetchone()[0],1)
        self.assertIn('did not resolve', self.db.execute("SELECT reasons FROM allocation_review WHERE status='pending'").fetchone()[0])

    def test_partition_proposal_still_requires_global_commit_validation(self):
        from ai_allocation import RequestTooLarge
        batches=self.datasets([('INV-101','Acme',100,'2026-01-01','INR'),('INV-202','Beta',100,'2026-01-01','INR')],
                              [('T1','Acme','INV-101',40,'2026-01-02','INR'),('T2','Beta','October settlement',20,'2026-01-02','INR')])
        inv = self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number DESC',(batches[0],)).fetchone()[0]
        bank = self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number DESC',(batches[1],)).fetchone()[0]
        proposal={'proposal_id':'p1','invoice_record_id':inv,'bank_record_id':bank,'reference':'INV-202','amount':'20',
                  'relationship_type':'partial','evidence':['October settlement','Beta'],'explanation':'Settlement',
                  'confidence':'high','inconsistencies':[],'recommendation':'automatic'}
        report={'outcomes':[{'outcome':'validated','proposal':proposal,'record_ids':[inv,bank],'review_reasons':[]}]}
        with patch('ai_allocation.request_payload', side_effect=RequestTooLarge('too large')), \
             patch('staged_orchestration.configured_provider', return_value=(lambda *a, **kw: None,'test')), \
             patch('staged_orchestration.orchestrate', return_value=report):
            result=run(self.db,*batches,deterministic=True)
        self.assertEqual(len(result['executed']),1)
        self.assertEqual(len(result['review']),1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0],1)

    def test_partition_proposal_with_verified_reference_can_commit(self):
        from ai_allocation import RequestTooLarge
        batches=self.datasets([('INV-101','Acme',100,'2026-01-01','INR')],
                              [('T1','Acme','INV-101 advance',40,'2026-01-02','INR')])
        inv,bank=[self.db.execute('SELECT id FROM record WHERE batch_id=?',(b,)).fetchone()[0] for b in batches]
        proposal={'proposal_id':'p1','invoice_record_id':inv,'bank_record_id':bank,'reference':'INV-101','amount':'40',
                  'relationship_type':'advance','evidence':['INV-101 advance'],'explanation':'Reference',
                  'confidence':'high','inconsistencies':[],'recommendation':'automatic'}
        def route(db,context,*args):
            return {'edges':[],'resolved_banks':set(),'fallback_banks':{bank},'unmatched_banks':set(),
                    'held_banks':set(),'model_context':context,'processed':1,'total_transactions':1}
        report={'outcomes':[{'outcome':'validated','proposal':proposal,'record_ids':[inv,bank],'review_reasons':[]}]}
        with patch('deterministic_routing.plan_routes',side_effect=route), \
             patch('ai_allocation.request_payload',side_effect=RequestTooLarge('too large')), \
             patch('staged_orchestration.configured_provider',return_value=(lambda *a, **kw: None,'test')), \
             patch('staged_orchestration.orchestrate',return_value=report):
            result=run(self.db,*batches,deterministic=True)
        self.assertEqual(len(result['executed']),1)
        self.assertFalse(result['review'])
        self.assertEqual(balances(self.db,batches[0])[0]['remaining'],60)

    def test_abstention_and_automatic_proposal_hold_payment_and_audit(self):
        from ai_allocation import RequestTooLarge, build_context
        from staged_orchestration import _expand_compact_response, _namespace_proposals
        batches=self.datasets([('INV-101','Acme',100,'2026-01-01','INR')],
                              [('T1','Acme','INV-101',40,'2026-01-02','INR')])
        context=build_context(self.db,*batches,30,180)
        inv=context['invoices'][0]['record_id']; bank=context['transactions'][0]['record_id']
        proposal={'proposal_id':'p1','group_id':None,'invoice_record_id':inv,'bank_record_id':bank,'reference':'INV-101','amount':'40',
                  'relationship_type':'partial','evidence':['INV-101'],'explanation':'Reference','confidence':'high',
                  'inconsistencies':[],'recommendation':'automatic'}
        abstention={'proposal_id':'p2','group_id':None,'invoice_record_id':None,'bank_record_id':bank,'reference':'',
                    'amount':None,'evidence':[],'decision':'abstain','reason_code':'insufficient','confidence':'low'}
        abstain,=_namespace_proposals(_expand_compact_response({'proposals':[abstention]},context),[inv,bank])
        report={'outcomes':[{'outcome':'validated','proposal':proposal,'record_ids':[inv,bank],'review_reasons':[]},
                            {'outcome':'needs_review','proposal':abstain,'record_ids':[inv,bank]}]}
        def route(db,context,*args):
            return {'edges':[],'resolved_banks':set(),'fallback_banks':{bank},'unmatched_banks':set(),
                    'held_banks':set(),'model_context':context,'processed':1,'total_transactions':1}
        with patch('deterministic_routing.plan_routes',side_effect=route), \
             patch('ai_allocation.request_payload',side_effect=RequestTooLarge('too large')), \
             patch('staged_orchestration.configured_provider',return_value=(lambda *a, **kw: None,'test')), \
             patch('staged_orchestration.orchestrate',return_value=report):
            result=run(self.db,*batches,deterministic=True)
        self.assertFalse(result['executed'])
        self.assertTrue(result['review'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0],0)
        self.assertTrue(self.db.execute("SELECT 1 FROM audit WHERE event LIKE '%AI abstained%'").fetchone())

    def test_many_to_many_explicit_groups_bypass_provider(self):
        batches=self.datasets([('INV-101','Acme',100,'2026-01-01','INR'),('INV-102','Acme',100,'2026-01-01','INR')],
                              [('T1','Acme','INV-101: 30; INV-102: 20',50,'2026-01-02','INR'),
                               ('T2','Acme','INV-101: 20; INV-102: 30',50,'2026-01-02','INR')])
        with patch('ai_allocation.model_proposals', side_effect=AssertionError('unexpected provider call')):
            result=run(self.db,*batches,deterministic=True)
        self.assertEqual((len(result['executed']),result['routing']['resolved_without_ai']),(4,2))
        self.assertEqual([x['remaining'] for x in balances(self.db,batches[0])],[50,50])

    def test_unanswered_ambiguous_payment_remains_in_review(self):
        batches=self.datasets([('INV-101','Acme',100,'2026-01-01','INR'),('INV-102','Acme',100,'2026-01-01','INR')],
                              [('T1','Acme','INV-101/INV-102',50,'2026-01-02','INR')])
        with patch('ai_allocation.model_proposals',return_value=([],{'model':'test','response_id':'r'})):
            result=run(self.db,*batches,deterministic=True)
            repeated=run(self.db,*batches,deterministic=True)
        self.assertEqual((len(result['executed']),len(result['review'])),(0,1))
        self.assertEqual(len(repeated['review']),1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM allocation_review WHERE status='pending'").fetchone()[0],1)

    def test_provider_failure_preserves_deterministic_commit_and_reviews_fallback(self):
        batches=self.datasets([('INV-101','Acme',100,'2026-01-01','INR'),('INV-202','Beta',100,'2026-01-01','INR')],
                              [('T1','Acme','INV-101',40,'2026-01-02','INR'),('T2','Beta','October settlement',20,'2026-01-02','INR')])
        with patch('ai_allocation.model_proposals',side_effect=ValueError('provider unavailable')):
            result=run(self.db,*batches,deterministic=True)
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0],1)
        self.assertEqual(len(result['review']),1)
        self.assertIn('provider unavailable', result['routing']['provider_failure'])

    def test_rejection_scope_is_preserved_in_experimental_routing(self):
        from allocation_intelligence import decide
        batches=self.datasets([('INV-101','Acme',100,'2026-01-01','INR')],
                              [('T1','Acme','INV-101',40,'2026-01-02','INR')])
        inv, bank=[self.db.execute('SELECT id FROM record WHERE batch_id=?',(batch,)).fetchone()[0] for batch in batches]
        p={'invoice_record_id':inv,'bank_record_id':bank,'reference':'INV-101','amount':'40',
           'relationship_type':'partial','evidence':['INV-101'],'explanation':'reference','confidence':'medium',
           'inconsistencies':[],'recommendation':'review'}
        with patch('ai_allocation.model_proposals',return_value=([p],{'model':'test','response_id':'r'})):
            self.assertEqual(len(run(self.db,*batches)['review']),1)
            review=self.db.execute("SELECT id FROM allocation_review WHERE status='pending'").fetchone()[0]
            decide(self.db,review,'rejected')
            result=run(self.db,*batches,deterministic=True)
            self.assertEqual(len(result['executed']),0)
            result=run(self.db,*batches,mode='fresh',deterministic=True)
            self.assertEqual(len(result['executed']),1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM allocation_review WHERE status='rejected'").fetchone()[0],1)

    def test_nemotron_fallback_uses_real_request_path_without_benchmark_stub(self):
        import json
        batches=self.datasets([('INV-101','Acme',100,'2026-01-01','INR'),('INV-202','Beta',100,'2026-01-01','INR')],
                              [('T1','Acme','INV-101',40,'2026-01-02','INR'),('T2','Beta','October settlement',20,'2026-01-02','INR')])
        response={'id':'r','model':'nvidia/nemotron-test','usage':{'prompt_tokens': 123, 'completion_tokens': 8, 'total_tokens': 131}, 'choices':[{'finish_reason':'stop','message':{'content':'{"proposals": []}'}}]}
        with patch('ai_allocation.ai_config',return_value=('openrouter','example-key','nvidia/nemotron-test')), \
             patch('ai_allocation.request_completion',return_value=response) as provider:
            result=run(self.db,*batches,deterministic=True)
        request=provider.call_args.args[0]
        payload=json.loads(request.data)
        context=json.loads(payload['messages'][1]['content'])
        self.assertEqual(request.full_url,'https://openrouter.ai/api/v1/chat/completions')
        self.assertEqual(payload['model'],'nvidia/nemotron-test')
        self.assertEqual([r['transaction_id'] for r in context['transactions']],['T2'])
        self.assertEqual((len(result['executed']),result['routing']['sent_to_ai']),(1,1))
        self.assertEqual(result['usage'], {'prompt_tokens': 123, 'completion_tokens': 8, 'total_tokens': 131})

    def test_incomplete_nemotron_response_preserves_deterministic_plan(self):
        batches=self.datasets([('INV-101','Acme',100,'2026-01-01','INR'),('INV-202','Beta',100,'2026-01-01','INR')],
                              [('T1','Acme','INV-101',40,'2026-01-02','INR'),('T2','Beta','October settlement',20,'2026-01-02','INR')])
        response={'choices':[{'finish_reason':'length','message':{'content':'{"proposals": []}'}}]}
        with patch('ai_allocation.ai_config',return_value=('openrouter','example-key','nvidia/nemotron-test')), \
             patch('ai_allocation.request_completion',return_value=response):
            result=run(self.db,*batches,deterministic=True)
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0],1)
        self.assertEqual(len(result['review']),1)
        self.assertIn('incomplete',result['routing']['provider_failure'])

    def test_unresolved_competing_payment_does_not_allow_fifo(self):
        batches=self.datasets([('INV-101','Acme',100,'2026-01-01','INR')],
                              [('T1','Acme','INV-101',60,'2026-01-02','INR'),('T2','Acme','October settlement',60,'2026-01-02','INR')])
        with patch('ai_allocation.model_proposals',return_value=([],{'model':'test','response_id':'r'})):
            result=run(self.db,*batches,deterministic=True)
        self.assertEqual(len(result['executed']),0)
        self.assertEqual(result['routing']['sent_to_ai'],2)
