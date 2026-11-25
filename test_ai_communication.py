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
        body = {'id': 'test', 'model': 'test', 'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'proposals': proposals})}}]}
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

