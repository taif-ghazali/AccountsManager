import unittest
from test_allocation_intelligence import AllocationIntelligenceTests
from ai_allocation import build_context, run
from unittest.mock import patch
from allocation_balances import balances
from matching import confirm_allocation_group
from remittance_distribution import parse_distribution


class DistributionTests(AllocationIntelligenceTests):
    test_partial_group_excess_and_rerun_after_reversal = None
    test_consolidated_payment_and_ambiguous_split = None
    test_exceptions_and_user_decisions = None

    def context(self, narration, credit=150):
        batches = self.datasets([('INV-101', 'Acme', 100, '2026-01-01', 'INR'),
                                 ('INV-102', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', narration, credit, '2026-01-02', 'INR')])
        context = build_context(self.db, *batches, 30, 180)
        return batches, context

    def test_parser_accepts_explicit_amounts_and_rejects_ambiguous(self):
        batches, context = self.context('INV-101: INR 50; INV-102: INR 75')
        bank = context['transactions'][0]
        parsed = parse_distribution(bank)
        ids = [i['record_id'] for i in context['invoices']]
        self.assertEqual(parsed['amounts'], {ids[0]: '50', ids[1]: '75'})
        for text in ('INV-101/INV-102', 'INV-101: 50; INV-102: 0', 'INV-101: 50; INV-102: -75',
                     'INV-101: 50; INV-102: 1,23,45', 'INV-101: 50; INV-101: 20; INV-102: 75'):
            changed = dict(bank, normalized=dict(bank['normalized'], narration=text, description=text), source_values={})
            self.assertIsNone(parse_distribution(changed), text)

    def test_group_rejects_conflicting_customer_before_writes(self):
        batches = self.datasets([('INV-101', 'Acme', 100, '2026-01-01', 'INR'),
                                 ('INV-102', 'Other', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-101: 50; INV-102: 75', 150, '2026-01-02', 'INR')])
        context = build_context(self.db, *batches, 30, 180)
        inv = [i['record_id'] for i in context['invoices']]
        payment = context['transactions'][0]['record_id']
        with self.assertRaisesRegex(ValueError, 'Counterparty'):
            confirm_allocation_group(self.db, [{'invoice_id': inv[0], 'bank_id': payment, 'amount': '50'},
                                               {'invoice_id': inv[1], 'bank_id': payment, 'amount': '75'}])
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 0)

    def test_group_respects_pending_decisions_from_reconciliation(self):
        batches, context = self.context('INV-101: 50; INV-102: 75')
        inv = [i['record_id'] for i in context['invoices']]
        payment = context['transactions'][0]['record_id']
        proposal = {'invoice_record_id': inv[0], 'bank_record_id': payment, 'reference': 'INV-101',
                    'amount': '50', 'relationship_type': 'partial', 'evidence': ['INV-101: 50'],
                    'explanation': 'reference', 'confidence': 'medium', 'inconsistencies': [], 'recommendation': 'review'}
        with patch('ai_allocation.model_proposals', return_value=([proposal], {'model': 'test', 'response_id': 'r'})):
            self.assertEqual(len(run(self.db, *batches)['review']), 1)
        with self.assertRaisesRegex(ValueError, 'Prior review'):
            confirm_allocation_group(self.db, [{'invoice_id': inv[0], 'bank_id': payment, 'amount': '50'},
                                               {'invoice_id': inv[1], 'bank_id': payment, 'amount': '75'}])
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 0)

    def test_atomic_group_commit_and_rollback(self):
        batches, context = self.context('INV-101: 50; INV-102: 75')
        inv = [i['record_id'] for i in context['invoices']]
        payment = context['transactions'][0]['record_id']
        entries = [{'invoice_id': inv[0], 'bank_id': payment, 'amount': '50'},
                   {'invoice_id': inv[1], 'bank_id': payment, 'amount': '110'}]
        with self.assertRaises(ValueError):
            confirm_allocation_group(self.db, entries)
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM audit WHERE event LIKE '%Allocation confirmed%'").fetchone()[0], 0)
        entries[1]['amount'] = '75'
        self.assertEqual(len(confirm_allocation_group(self.db, entries)), 2)
        self.assertEqual(balances(self.db, batches[1])[0]['remaining'], 25)
        with self.assertRaises(ValueError):
            confirm_allocation_group(self.db, entries)
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 2)
