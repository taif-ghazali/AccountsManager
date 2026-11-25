import unittest
import json
from unittest.mock import patch
from ledger import connect
from ai_allocation import run
from matching import confirm_allocation_group
from test_allocation_intelligence import AllocationIntelligenceTests


class EligibilityParityTests(AllocationIntelligenceTests):
    test_partial_group_excess_and_rerun_after_reversal = None
    test_consolidated_payment_and_ambiguous_split = None
    test_exceptions_and_user_decisions = None

    def test_ai_and_group_share_edge_decisions(self):
        for case, payer, narration, expected in [
            ('valid', 'Acme', 'INV-101: 40', True),
            ('customer conflict', 'Other', 'INV-101: 40', False),
            ('conflicting amount', 'Acme', 'INV-101: 30', False)]:
            with self.subTest(case=case):
                self.setUp()
                batches = self.datasets([('INV-101', 'Acme', 100, '2026-01-01', 'INR')],
                                        [('T1', payer, narration, 40, '2026-01-02', 'INR')])
                inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
                group_db = connect(':memory:'); self.addCleanup(group_db.close); self.db.backup(group_db)
                p = {'invoice_record_id': inv, 'bank_record_id': bank, 'reference': 'INV-101', 'amount': '40',
                     'relationship_type': 'partial', 'evidence': ['INV-101'], 'explanation': 'reference',
                     'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}
                with patch('ai_allocation.model_proposals', return_value=([p], {'model':'test','response_id':'r'})):
                    outcome = run(self.db, *batches)
                try:
                    confirm_allocation_group(group_db, [{'invoice_id': inv, 'bank_id': bank, 'amount': '40'}])
                    confirmed = True
                except ValueError:
                    confirmed = False
                self.assertEqual(bool(outcome['executed']), expected)
                self.assertEqual(confirmed, expected)

    def test_source_status_policy_is_shared_by_ai_and_group(self):
        for status, source, eligible in [(None, None, True), ('posted', 'Posted', True),
                                         ('pending', 'pending', False), ('reversed', 'reversed', False),
                                         ('cancelled', 'cancelled', False), (None, 'unknown', False)]:
            with self.subTest(status=status, source=source):
                self.setUp()
                batches = self.datasets([('INV-101', 'Acme', 100, '2026-01-01', 'INR')],
                                        [('T1', 'Acme', 'INV-101: 40', 40, '2026-01-02', 'INR')])
                inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
                record = json.loads(self.db.execute('SELECT normalized FROM record WHERE id=?', (bank,)).fetchone()[0])
                record['transaction_status'] = status
                record.setdefault('provenance', {})['transaction_status'] = {'original_value': source, 'status': 'invalid' if source == 'unknown' else 'supplied'}
                self.db.execute('UPDATE record SET normalized=? WHERE id=?', (json.dumps(record), bank))
                self.db.commit()
                group_db = connect(':memory:'); self.addCleanup(group_db.close); self.db.backup(group_db)
                proposal = {'invoice_record_id': inv, 'bank_record_id': bank, 'reference': 'INV-101', 'amount': '40',
                            'relationship_type': 'partial', 'evidence': ['INV-101'], 'explanation': 'reference',
                            'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}
                with patch('ai_allocation.model_proposals', return_value=([proposal], {'model': 'test', 'response_id': 'r'})):
                    outcome = run(self.db, *batches)
                try:
                    confirm_allocation_group(group_db, [{'invoice_id': inv, 'bank_id': bank, 'amount': '40'}])
                    confirmed = True
                except ValueError:
                    confirmed = False
                self.assertEqual(bool(outcome['executed']), eligible)
                self.assertEqual(confirmed, eligible)

    def test_overpayment_leaves_same_credit_in_both_paths(self):
        from allocation_balances import balances
        batches = self.datasets([('INV-101', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-101 FINAL', 150, '2026-01-02', 'INR')])
        inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        group_db = connect(':memory:'); self.addCleanup(group_db.close); self.db.backup(group_db)
        proposal = {'invoice_record_id': inv, 'bank_record_id': bank, 'reference': 'INV-101', 'amount': '150',
                    'relationship_type': 'final', 'evidence': ['INV-101 FINAL'], 'explanation': 'reference',
                    'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}
        with patch('ai_allocation.model_proposals', return_value=([proposal], {'model': 'test', 'response_id': 'r'})):
            self.assertEqual(len(run(self.db, *batches)['executed']), 1)
        self.assertEqual(len(confirm_allocation_group(group_db, [{'invoice_id':inv,'bank_id':bank,'amount':'150'}])), 1)
        for db in (self.db, group_db):
            self.assertEqual(balances(db, batches[0])[0]['remaining'], 0)
            self.assertEqual(balances(db, batches[1])[0]['remaining'], 50)

    def test_multiple_payments_for_one_invoice_match_both_paths(self):
        from allocation_balances import balances
        batches = self.datasets([('INV-101', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-101 PART1', 40, '2026-01-02', 'INR'),
                                 ('T2', 'Acme', 'INV-101 PART2', 60, '2026-01-02', 'INR')])
        inv = self.db.execute('SELECT id FROM record WHERE batch_id=?', (batches[0],)).fetchone()[0]
        banks = [r[0] for r in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (batches[1],))]
        group_db = connect(':memory:'); self.addCleanup(group_db.close); self.db.backup(group_db)
        proposals = [{'invoice_record_id': inv, 'bank_record_id': bank, 'reference': 'INV-101', 'amount': amount,
                      'relationship_type': 'partial', 'evidence': [evidence], 'explanation': 'reference',
                      'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}
                     for bank,amount,evidence in zip(banks,['40','60'],['INV-101 PART1','INV-101 PART2'])]
        with patch('ai_allocation.model_proposals', return_value=(proposals, {'model': 'test', 'response_id': 'r'})):
            self.assertEqual(len(run(self.db, *batches)['executed']), 2)
        entries = [{'invoice_id':inv,'bank_id':bank,'amount':amount} for bank,amount in zip(banks,['40','60'])]
        self.assertEqual(len(confirm_allocation_group(group_db, entries)), 2)
        for db in (self.db, group_db):
            self.assertEqual(balances(db, batches[0])[0]['remaining'], 0)
            self.assertTrue(all(item['remaining'] == 0 for item in balances(db, batches[1])))

    def test_many_to_many_group_and_atomic_rollback(self):
        batches = self.datasets([('INV-101', 'Acme', 100, '2026-01-01', 'INR'), ('INV-102', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-101: 30; INV-102: 20', 50, '2026-01-02', 'INR'),
                                 ('T2', 'Acme', 'INV-101: 20; INV-102: 30', 50, '2026-01-02', 'INR')])
        inv, bank = [[row[0] for row in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number',(batch,))] for batch in batches]
        entries = [{'invoice_id': inv[i], 'bank_id': bank[j], 'amount': str(amount)} for j, i, amount in [(0,0,30),(0,1,20),(1,0,20),(1,1,30)]]
        bad = [dict(entry) for entry in entries]; bad[-1]['amount'] = '40'
        with self.assertRaises(ValueError):
            confirm_allocation_group(self.db, bad)
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 0)
        self.assertEqual(len(confirm_allocation_group(self.db, entries)), 4)
        with self.assertRaises(ValueError):
            confirm_allocation_group(self.db, entries)
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 4)
