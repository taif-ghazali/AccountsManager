import json
from decimal import Decimal
from unittest.mock import patch

from ai_allocation import build_context, current_scope, request_payload, run
from allocation_balances import balances
from allocation_intelligence import decide
from matching import confirm_allocation
from test_ai_allocation import AIAllocationTests


class FreshReconciliationTests(AIAllocationTests):
    def test_eight_rejections_fresh_scope_and_active_allocation(self):
        invoices = [(f'INV-{1000 + n}', 'Acme', 100, '2026-01-01', 'INR') for n in range(9)]
        payments = [(f'TXN-{n}', 'Acme', f'INV-{1000 + n} payment', 40, '2026-01-02', 'INR') for n in range(9)]
        batches = self.datasets(invoices, payments)
        invoice_ids = [r[0] for r in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (batches[0],))]
        bank_ids = [r[0] for r in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (batches[1],))]
        active = confirm_allocation(self.db, invoice_ids[8], bank_ids[8], '40')
        proposals = [{'invoice_record_id': invoice_ids[n], 'bank_record_id': bank_ids[n], 'reference': f'INV-{1000+n}',
                      'amount': '40', 'relationship_type': 'partial', 'evidence': [f'INV-{1000+n} payment'],
                      'explanation': 'Referenced payment', 'confidence': 'high', 'inconsistencies': [],
                      'recommendation': 'review'} for n in range(8)]
        meta = {'model': 'test', 'response_id': 'r'}
        with patch('ai_allocation.model_proposals', return_value=(proposals, meta)):
            self.assertEqual(len(run(self.db, *batches)['review']), 8)
        old_reviews = self.db.execute("SELECT id FROM allocation_review WHERE status='pending'").fetchall()
        for row in old_reviews:
            decide(self.db, row['id'], 'rejected')
        for p in proposals:
            p['recommendation'] = 'automatic'
        with patch('ai_allocation.model_proposals', return_value=(proposals, meta)):
            continuing = run(self.db, *batches)
            self.assertFalse(continuing['executed'])
            self.assertFalse(continuing['review'])
            fresh = run(self.db, *batches, mode='fresh')
            self.assertEqual((len(fresh['executed']), len(fresh['review'])), (8, 0))
            again = run(self.db, *batches)
            self.assertEqual((len(again['executed']), len(again['review'])), (0, 0))
        self.assertEqual(self.db.execute("SELECT count(*) FROM allocation WHERE state='confirmed'").fetchone()[0], 9)
        self.assertEqual(self.db.execute('SELECT state FROM allocation WHERE id=?', (active,)).fetchone()[0], 'confirmed')
        self.assertEqual(self.db.execute("SELECT count(*) FROM allocation_review WHERE status='rejected'").fetchone()[0], 8)
        self.assertEqual(self.db.execute("SELECT count(*) FROM allocation_review WHERE status='pending'").fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM ai_review_scope').fetchone()[0], 8)
        self.assertEqual([b['remaining'] for b in balances(self.db, batches[0])], [Decimal('60')] * 9)
        scope = current_scope(self.db, *batches)
        context = build_context(self.db, *batches, 30, 180)
        request = json.loads(request_payload(context, 'test')['messages'][1]['content'])
        self.assertTrue(all(decision['status'] == 'pending' for decision in request['prior_decisions']))
        self.assertEqual(len(request['prior_decisions']), 0)
        self.assertNotEqual(scope, 'legacy')
        self.assertEqual(self.db.execute("SELECT count(*) FROM audit WHERE event LIKE '%Allocation review rejected%'").fetchone()[0], 16)

    def test_modes_share_eligibility_and_financial_safeguards(self):
        invoices = [(f'INV-{n}', 'Acme', 100, '2026-01-01', 'INR') for n in range(1001, 1008)]
        payments = [(f'T{n}', 'Acme', narration, amount, '2026-01-02', 'INR') for n, narration, amount in [
            (1, 'INV-1001/ADV1', 40), (2, 'INV-1002/PART1', 30),
            (3, 'INV-1003/PART2', 30), (4, 'INV-1004/FINAL', 100),
            (5, 'INV-1005 or INV-1006', 40), (6, 'INV-1006', 40),
            (7, 'INV-1007/PART1', 70), (8, 'INV-1007/PART2', 70),
            (9, 'INV-1005', 20)]]
        batches = self.datasets(invoices, payments)
        ids = [[r[0] for r in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (batch,))] for batch in batches]
        def proposal(invoice, bank, amount, evidence, **changes):
            result = {'invoice_record_id': ids[0][invoice], 'bank_record_id': ids[1][bank],
                      'reference': f'INV-{1001 + invoice}', 'amount': str(amount),
                      'relationship_type': 'payment', 'evidence': [evidence], 'explanation': 'Payment reference',
                      'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}
            result.update(changes)
            return result
        proposals = [proposal(0, 0, 40, 'INV-1001/ADV1'), proposal(1, 1, 30, 'INV-1002/PART1'),
                     proposal(2, 2, 30, 'INV-1003/PART2'), proposal(3, 3, 100, 'INV-1004/FINAL'),
                     proposal(4, 4, 40, 'INV-1005 or INV-1006'),
                     proposal(5, 5, 40, 'INV-1006'), proposal(5, 5, 40, 'INV-1006'),
                     proposal(6, 6, 70, 'INV-1007/PART1'), proposal(6, 7, 70, 'INV-1007/PART2'),
                     proposal(4, 8, 30, 'INV-1005')]
        results = []
        from ledger import connect
        for mode in ('fresh', 'continue'):
            db = connect(':memory:')
            self.addCleanup(db.close)
            self.db.backup(db)
            with patch('ai_allocation.model_proposals', return_value=(proposals, {'model': 'test', 'response_id': 'r'})):
                outcome = run(db, *batches, mode=mode)
            results.append((len(outcome['executed']), len(outcome['review']),
                            sorted(item['reason'] for item in outcome['rejected']),
                            [str(b['remaining']) for b in balances(db, batches[0])]))
        self.assertEqual(results[0], results[1])
        executed, review, rejected, remaining = results[0]
        self.assertEqual((executed, review), (4, 2))
        self.assertEqual(len(rejected), 4)
        self.assertTrue(any('Duplicate proposal' in reason for reason in rejected))
        self.assertTrue(any('Combined proposals exceed' in reason for reason in rejected))
        self.assertTrue(any('remaining payment balance' in reason for reason in rejected))
        self.assertEqual(remaining[:4], ['60.00', '70.00', '70.00', '0.00'])

    def test_other_invoice_reference_requires_review_in_both_modes(self):
        batches = self.datasets([('INV-1001', 'Acme', 100, '2026-01-01', 'INR'),
                                 ('INV-1002', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-1002', 40, '2026-01-02', 'INR')])
        inv = self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (batches[0],)).fetchone()[0]
        bank = self.db.execute('SELECT id FROM record WHERE batch_id=?', (batches[1],)).fetchone()[0]
        p = {'invoice_record_id': inv, 'bank_record_id': bank, 'reference': 'INV-1001', 'amount': '40',
             'relationship_type': 'partial', 'evidence': ['INV-1002'], 'explanation': 'Payment',
             'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}
        from ledger import connect
        for mode in ('fresh', 'continue'):
            db = connect(':memory:')
            self.addCleanup(db.close)
            self.db.backup(db)
            with patch('ai_allocation.model_proposals', return_value=([p], {'model': 'test', 'response_id': 'r'})):
                result = run(db, *batches, mode=mode)
            self.assertEqual((len(result['executed']), len(result['review'])), (0, 1))
            self.assertIn('Payment references a different invoice', json.loads(db.execute('SELECT reasons FROM allocation_review').fetchone()[0]))

    def test_failed_fresh_keeps_scope_and_stale_review_cannot_be_approved(self):
        batches = self.datasets([('INV-1001', 'Acme', 100, '2026-01-01', 'INR')],
                                [('TXN-1', 'Acme', 'INV-1001', 40, '2026-01-02', 'INR')])
        invoice, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        p = {'invoice_record_id': invoice, 'bank_record_id': bank, 'reference': 'INV-1001', 'amount': '40',
             'relationship_type': 'partial', 'evidence': ['INV-1001'], 'explanation': 'Referenced payment',
             'confidence': 'medium', 'inconsistencies': [], 'recommendation': 'review'}
        with patch('ai_allocation.model_proposals', return_value=([p], {'model': 'test', 'response_id': 'r'})):
            run(self.db, *batches)
        old = self.db.execute("SELECT id FROM allocation_review WHERE status='pending'").fetchone()[0]
        with patch('ai_allocation.model_proposals', side_effect=ValueError('provider unavailable')):
            with self.assertRaises(ValueError):
                run(self.db, *batches, mode='fresh')
        self.assertEqual(current_scope(self.db, *batches), 'legacy')
        with patch('ai_allocation.model_proposals', return_value=([], {'model': 'test', 'response_id': 'r'})):
            run(self.db, *batches, mode='fresh')
        with self.assertRaises(ValueError):
            decide(self.db, old, 'approved', '40')
        with self.assertRaises(ValueError):
            decide(self.db, old, 'rejected')
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 0)

