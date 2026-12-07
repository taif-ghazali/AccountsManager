import json
from unittest.mock import patch
from decimal import Decimal

from ai_allocation import run
from allocation_balances import balances
from test_ai_allocation import AIAllocationTests


class CommunicationTests(AIAllocationTests):
    def proposal(self, inv, bank, amount, evidence):
        return {'invoice_record_id': inv, 'bank_record_id': bank, 'reference': 'INV-1', 'amount': amount,
                'relationship_type': 'partial', 'evidence': [evidence], 'explanation': 'Referenced payment',
                'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}

    def run_response(self, batches, proposals):
        compact = []
        for index, proposal in enumerate(proposals):
            bank = proposal['bank_record_id']
            if bank is None:
                compact.append({'proposal_id':f'p{index}','group_id':None,'invoice_record_id':proposal['invoice_record_id'],
                                'bank_record_id':None,'reference':'','amount':None,'evidence':[],
                                'decision':'abstain','reason_code':'insufficient','confidence':'low'})
            else:
                compact.append({'proposal_id':f'p{index}','group_id':None,'invoice_record_id':proposal['invoice_record_id'],
                                'bank_record_id':bank,'reference':proposal['reference'],'amount':proposal['amount'],
                                'evidence':[f'b:{bank}:narration'],'decision':proposal['recommendation'],
                                'reason_code':'partial','confidence':proposal['confidence']})
        body = {'id': 'test', 'model': 'test', 'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'proposals': compact})}}]}
        with patch('ai_allocation.ai_config', return_value=('openrouter', 'key', 'test')), \
             patch('ai_allocation.request_completion', return_value=body) as request:
            result = run(self.db, *batches)
        payload = json.loads(request.call_args.args[0].data)
        return result, json.loads(payload['messages'][1]['content'])

    def test_bad_ids_are_isolated_and_request_identifies_exact_ids(self):
        batches = self.datasets([('INV-1', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-1 ADV', 40, '2026-01-02', 'INR')])
        inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        good = self.proposal(inv, bank, '40', 'INV-1 ADV')
        bad = self.proposal(inv, '2', '40', 'INV-1 ADV')
        result, context = self.run_response(batches, [bad, good])
        self.assertEqual(len(result['executed']), 1)
        self.assertEqual(len(result['rejected']), 1)
        self.assertIn("Invalid bank_record_id '2'", result['rejected'][0]['reason'])
        self.assertIn(bank, result['rejected'][0]['reason'])
        self.assertEqual(context['permitted_ids'], {'invoices': [inv], 'transactions': [bank]})
        self.assertNotIn('source_values', context['transactions'][0])
        self.assertIn(f'b:{bank}:narration', {source['id'] for source in context['evidence_sources']})
        evidence = json.loads(self.db.execute('SELECT evidence FROM allocation_evidence').fetchone()[0])
        self.assertEqual(evidence['review']['proposal']['evidence_refs'], [f'b:{bank}:narration'])

    def test_legacy_request_holds_and_audits_conflicting_abstention(self):
        batches = self.datasets([('INV-1', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-1', 40, '2026-01-02', 'INR')])
        inv,bank=[self.db.execute('SELECT id FROM record WHERE batch_id=?',(b,)).fetchone()[0] for b in batches]
        proposal={'proposal_id':'p1','group_id':None,'invoice_record_id':inv,'bank_record_id':bank,
                  'reference':'INV-1','amount':'40','evidence':[f'b:{bank}:narration'],
                  'decision':'automatic','reason_code':'partial','confidence':'high'}
        abstain={'proposal_id':'p2','group_id':None,'invoice_record_id':None,'bank_record_id':bank,
                 'reference':'','amount':None,'evidence':[],'decision':'abstain','reason_code':'insufficient','confidence':'low'}
        body={'id':'test','model':'test','choices':[{'finish_reason':'stop','message':{'content':json.dumps({'proposals':[proposal,abstain]})}}]}
        with patch('ai_allocation.ai_config',return_value=('openrouter','key','test')), \
             patch('ai_allocation.request_completion',return_value=body):
            result=run(self.db,*batches)
        self.assertFalse(result['executed'])
        self.assertTrue(result['review'])
        self.assertTrue(self.db.execute("SELECT 1 FROM audit WHERE event LIKE '%Model abstained%'").fetchone())

    def test_invalid_evidence_on_same_payment_blocks_automatic_proposal(self):
        batches=self.datasets([('INV-1','Acme',100,'2026-01-01','INR')],
                              [('T1','Acme','INV-1',40,'2026-01-02','INR')])
        inv,bank=[self.db.execute('SELECT id FROM record WHERE batch_id=?',(b,)).fetchone()[0] for b in batches]
        proposal={'proposal_id':'p1','group_id':None,'invoice_record_id':inv,'bank_record_id':bank,
                  'reference':'INV-1','amount':'40','evidence':[f'b:{bank}:narration'],
                  'decision':'automatic','reason_code':'partial','confidence':'high'}
        bad={**proposal,'proposal_id':'p2','evidence':['invented-reference']}
        body={'id':'test','model':'test','choices':[{'finish_reason':'stop','message':{'content':json.dumps({'proposals':[proposal,bad]})}}]}
        with patch('ai_allocation.ai_config',return_value=('openrouter','key','test')), \
             patch('ai_allocation.request_completion',return_value=body):
            result=run(self.db,*batches)
        self.assertFalse(result['executed'])
        self.assertTrue(result['review'])
        self.assertEqual(len(result['rejected']),1)

    def test_unmatched_invoice_does_not_discard_valid_proposal(self):
        batches = self.datasets([('INV-1', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-1 ADV', 40, '2026-01-02', 'INR')])
        inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        unmatched = self.proposal(inv, None, None, 'INV-1')
        unmatched.update(relationship_type='unresolved', recommendation='review', confidence='medium')
        result, _ = self.run_response(batches, [self.proposal(inv, bank, '40', 'INV-1 ADV'), unmatched])
        self.assertEqual((len(result['executed']), len(result['unmatched'])), (1, 1))

    def test_consolidated_and_grouped_payments(self):
        batches = self.datasets([('INV-1', 'Acme', 60, '2026-01-01', 'INR'), ('INV-2', 'Acme', 40, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-1: 30; INV-2: 40', 70, '2026-01-02', 'INR'), ('T2', 'Acme', 'INV-1 FINAL', 30, '2026-01-03', 'INR')])
        invs = [x[0] for x in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (batches[0],))]
        banks = [x[0] for x in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (batches[1],))]
        proposals = [self.proposal(invs[0], banks[0], '30', 'INV-1: 30; INV-2: 40'),
                     self.proposal(invs[1], banks[0], '40', 'INV-1: 30; INV-2: 40'),
                     self.proposal(invs[0], banks[1], '30', 'INV-1 FINAL')]
        result, _ = self.run_response(batches, proposals)
        self.assertEqual(len(result['executed']), 3)
        self.assertTrue(all(item['remaining'] == Decimal(0) for item in balances(self.db, batches[0])))

    def test_invalid_ids_and_duplicate_are_recorded(self):
        batches = self.datasets([('INV-1', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-1', 40, '2026-01-02', 'INR')])
        inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        cases = [self.proposal('2', bank, '40', 'INV-1'), self.proposal('unknown', bank, '40', 'INV-1'),
                 self.proposal(inv, inv, '40', 'INV-1'), self.proposal(inv, 'unknown', '40', 'INV-1')]
        result, _ = self.run_response(batches, cases)
        self.assertEqual(len(result['rejected']), 4)
        self.assertTrue(all(x['stage'] == 'record_id' for x in result['rejected']))
        good = self.proposal(inv, bank, '40', 'INV-1')
        result, _ = self.run_response(batches, [good, good])
        self.assertEqual(len(result['rejected']), 1)
        self.assertIn('Duplicate', result['rejected'][0]['reason'])

    def test_overallocated_group_does_not_block_unrelated_pair(self):
        batches = self.datasets([('INV-1', 'Acme', 50, '2026-01-01', 'INR'), ('INV-2', 'Acme', 20, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-1', 40, '2026-01-02', 'INR'), ('T2', 'Acme', 'INV-1 PART', 40, '2026-01-03', 'INR'),
                                 ('T3', 'Acme', 'INV-2', 20, '2026-01-04', 'INR')])
        invs = [x[0] for x in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (batches[0],))]
        banks = [x[0] for x in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (batches[1],))]
        proposals = [self.proposal(invs[0], banks[0], '40', 'INV-1'), self.proposal(invs[0], banks[1], '40', 'INV-1 PART'),
                     self.proposal(invs[1], banks[2], '20', 'INV-2')]
        result, _ = self.run_response(batches, proposals)
        self.assertEqual((len(result['executed']), len(result['rejected'])), (1, 2))
        self.assertTrue(all(d['stage'] == 'financial' for d in result['rejected']))

    def test_truncated_response_is_diagnosed_without_allocations(self):
        batches = self.datasets([('INV-1', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-1', 40, '2026-01-02', 'INR')])
        body = {'choices': [{'finish_reason': 'length', 'message': {'content': '{'}}]}
        with patch('ai_allocation.ai_config', return_value=('openrouter', 'key', 'test')), \
             patch('ai_allocation.request_completion', return_value=body):
            with self.assertRaisesRegex(ValueError, 'incomplete'):
                run(self.db, *batches)
        run_record = self.db.execute('SELECT * FROM ai_allocation_run ORDER BY rowid DESC LIMIT 1').fetchone()
        self.assertEqual(json.loads(run_record['validation_json'])[0]['stage'], 'response_format')
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 0)

