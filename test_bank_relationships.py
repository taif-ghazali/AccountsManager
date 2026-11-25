import json
import sqlite3
import tempfile
from decimal import Decimal
from pathlib import Path
import unittest
from unittest.mock import patch

from allocation_balances import balances
from bank_relationships import bank_relationship_state
from ledger import connect, import_excel
from matching import execute, inspect, confirm_allocation, confirm_allocation_group
from ai_allocation import build_context, request_payload, run
from mapping import suggest_mapping


class BankRelationshipTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)
        self.inv = import_excel(self.db, b'Invoice,Customer,Amount,Date\nINV-101,Acme,100,2026-01-01\n', 'i.csv', 'CSV', 1,
            {'invoice_number':'1: Invoice', 'counterparty':'2: Customer', 'invoice_amount':'3: Amount', 'invoice_date':'4: Date'}, 'invoice', 'INR', 'receivable')
        self.invoice_id = self.db.execute('SELECT id FROM record WHERE batch_id=?', (self.inv,)).fetchone()[0]

    def bank(self, rows, filename):
        header = 'transaction_id,transaction_date,credit_amount,debit_amount,currency,bank_account,status,duplicate_of_transaction_id,reverses_transaction_id,remittance_advice,bank_description\n'
        headers = header.strip().split(',')
        mapping, _ = suggest_mapping(headers, [], 'bank')
        batch = import_excel(self.db, (header + rows).encode(), filename, 'CSV', 1, mapping, 'bank', 'INR', None)
        records = self.db.execute('SELECT id, normalized FROM record WHERE batch_id=? ORDER BY row_number', (batch,)).fetchall()
        return batch, records

    def test_links_survive_database_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'ledger.sqlite'
            original_db = self.db
            db = connect(path)
            self.db = db
            try:
                _, originals = self.bank('T1,2026-01-02,100,0,INR,A,posted,,,,INV101\n', 'a.csv')
                _, copies = self.bank('T2,2026-01-03,100,0,INR,A,posted,T1,,,INV101\n', 'b.csv')
                original_id, copy_id = originals[0]['id'], copies[0]['id']
                db.close()
                db = connect(path)
                link = bank_relationship_state(db, copy_id)['relationships'][0]
                self.assertEqual((link['state'], link['target_record_id']), ('confirmed', original_id))
            finally:
                db.close()
                self.db = original_db

    def test_cross_batch_duplicate_and_financial_mismatch(self):
        _, originals = self.bank('T1,2026-01-02,100,0,INR,A,posted,,,,INV101\n', 'a.csv')
        batch, copies = self.bank('T2,2026-01-03,100,0,INR,A,posted,T1,,,INV101\nT3,2026-01-03,99,0,INR,A,posted,T1,,,INV101\n', 'b.csv')
        first, second = (bank_relationship_state(self.db, row['id']) for row in copies)
        self.assertEqual(first['relationships'][0]['state'], 'confirmed')
        self.assertEqual(first['relationships'][0]['target_record_id'], originals[0]['id'])
        self.assertEqual(second['relationships'][0]['state'], 'unresolved')
        self.assertIn('amount', second['relationships'][0]['reason'])
        self.assertFalse(inspect(self.db, self.inv, batch)['matches'])
        for row in copies:
            with self.assertRaises(ValueError): confirm_allocation(self.db, self.invoice_id, row['id'], '100')
            with self.assertRaises(ValueError): confirm_allocation_group(self.db, [{'invoice_id':self.invoice_id, 'bank_id':row['id'], 'amount':'100'}])
            with self.assertRaises(sqlite3.IntegrityError):
                self.db.execute('INSERT INTO allocation VALUES (?,?,?,?,?,?,?)', ('x', 'local', self.invoice_id, row['id'], '100', 'INR', 'confirmed'))
            self.db.rollback()

    def test_reversal_after_allocation_preserves_history(self):
        original_batch, original = self.bank('T1,2026-01-02,100,0,INR,A,posted,,,,INV101\n', 'a.csv')
        self.assertEqual(len(execute(self.db, self.inv, original_batch)['matches']), 1)
        allocation = self.db.execute('SELECT id FROM allocation').fetchone()[0]
        evidence = self.db.execute('SELECT evidence FROM allocation_evidence WHERE allocation_id=?', (allocation,)).fetchone()[0]
        self.assertEqual((balances(self.db, self.inv)[0]['allocated'], balances(self.db, self.inv)[0]['remaining']), (Decimal('100'), Decimal('0')))
        batch, reversal = self.bank('T2,2026-01-03,0,100,INR,A,reversal,,T1,,Reversal\n', 'b.csv')
        self.assertEqual(self.db.execute('SELECT state FROM allocation WHERE id=?', (allocation,)).fetchone()[0], 'reversed')
        self.assertEqual(self.db.execute('SELECT evidence FROM allocation_evidence WHERE allocation_id=?', (allocation,)).fetchone()[0], evidence)
        self.assertEqual((balances(self.db, self.inv)[0]['allocated'], balances(self.db, self.inv)[0]['remaining']), (Decimal('0'), Decimal('100')))
        self.assertEqual(self.db.execute("SELECT count(*) FROM allocation WHERE state IN ('confirmed','proposed')").fetchone()[0], 0)
        event = [json.loads(row[0]) for row in self.db.execute("SELECT event FROM audit WHERE event LIKE '%Allocation deallocated%'")]
        self.assertTrue(any(e.get('reason') == 'Confirmed source bank reversal' for e in event))
        link = bank_relationship_state(self.db, reversal[0]['id'])['relationships'][0]
        self.assertEqual(link['state'], 'confirmed')
        self.assertEqual(link['target_record_id'], original[0]['id'])
        for row in (original[0], reversal[0]):
            self.assertTrue(bank_relationship_state(self.db, row['id'])['blockers'])
            with self.assertRaises(ValueError): confirm_allocation(self.db, self.invoice_id, row['id'], '100')
        self.assertFalse(inspect(self.db, self.inv, original_batch)['matches'])
        self.assertFalse(inspect(self.db, self.inv, batch)['matches'])

    def test_transaction_ids_scoped_to_account_across_imports(self):
        _, first = self.bank('T1,2026-01-02,100,0,INR,A,posted,,,,INV101\n', 'a.csv')
        _, second = self.bank('T1,2026-01-03,100,0,INR,B,posted,,,,INV101\n', 'b.csv')
        _, linked = self.bank('T2,2026-01-04,100,0,INR,B,posted,T1,,,INV101\n'
                              'T3,2026-01-04,0,100,INR,A,reversal,,T1,,Reversal\n', 'c.csv')
        duplicate = bank_relationship_state(self.db, linked[0]['id'])['relationships'][0]
        reversal = bank_relationship_state(self.db, linked[1]['id'])['relationships'][0]
        self.assertEqual((duplicate['state'], duplicate['target_record_id']), ('confirmed', second[0]['id']))
        self.assertEqual((reversal['state'], reversal['target_record_id']), ('confirmed', first[0]['id']))
        self.assertTrue(bank_relationship_state(self.db, first[0]['id'])['blockers'])
        self.assertFalse(bank_relationship_state(self.db, second[0]['id'])['blockers'])

    def test_same_account_repeated_id_cannot_choose_original(self):
        _, first = self.bank('T1,2026-01-02,100,0,INR,A,posted,,,,INV101\n', 'a.csv')
        _, second = self.bank('T1,2026-01-03,100,0,INR,A,posted,,,,INV101\n', 'b.csv')
        _, other = self.bank('T1,2026-01-04,100,0,INR,B,posted,,,,INV101\n', 'other.csv')
        batch, linked = self.bank('T2,2026-01-05,100,0,INR,A,posted,T1,,,INV101\n'
                                  'T3,2026-01-05,0,100,INR,A,reversal,,T1,,Reversal\n', 'links.csv')
        for row in linked:
            state = bank_relationship_state(self.db, row['id'])
            self.assertEqual(state['relationships'][0]['state'], 'unresolved')
            self.assertIsNone(state['relationships'][0]['target_record_id'])
            with self.assertRaises(ValueError):
                confirm_allocation(self.db, self.invoice_id, row['id'], '100')
        for row in (first[0], second[0]):
            self.assertTrue(bank_relationship_state(self.db, row['id'])['blockers'])
            with self.assertRaises(ValueError):
                confirm_allocation(self.db, self.invoice_id, row['id'], '100')
        self.assertFalse(bank_relationship_state(self.db, other[0]['id'])['blockers'])
        self.assertFalse(inspect(self.db, self.inv, batch)['matches'])

    def test_chain_and_multiple_reversals_block_allocations(self):
        _, rows = self.bank('T1,2026-01-02,100,0,INR,A,posted,,,,INV101\n'
                            'T2,2026-01-03,100,0,INR,A,posted,T1,,,INV101\n'
                            'T3,2026-01-03,100,0,INR,A,posted,T2,,,INV101\n'
                            'T4,2026-01-03,0,100,INR,A,reversal,,T1,,Reversal\n'
                            'T5,2026-01-04,0,100,INR,A,reversal,,T1,,Reversal\n', 'all.csv')
        for row in rows:
            self.assertTrue(bank_relationship_state(self.db, row['id'])['blockers'])
            with self.assertRaises(ValueError):
                confirm_allocation(self.db, self.invoice_id, row['id'], '100')
            with self.assertRaises(sqlite3.IntegrityError):
                self.db.execute('INSERT INTO allocation VALUES (?,?,?,?,?,?,?)', ('x','local',self.invoice_id,row['id'],'100','INR','confirmed'))
            self.db.rollback()
        self.assertEqual(bank_relationship_state(self.db, rows[2]['id'])['relationships'][0]['state'], 'unresolved')
        for row in rows[3:]:
            self.assertIn('Multiple reversal', bank_relationship_state(self.db, row['id'])['relationships'][0]['reason'])

    def test_invalid_links_and_chains(self):
        batch, rows = self.bank('T1,2026-01-02,100,0,INR,A,posted,,,,INV101\n'
                                'T2,2026-01-03,0,99,INR,A,reversal,,T1,,Reversal\n'
                                'T3,2026-01-03,0,100,INR,A,reversal,,MISSING,,Reversal\n'
                                'T4,2026-01-03,100,0,INR,A,posted,T4,,,INV101\n'
                                'T5,2026-01-03,100,0,INR,A,posted,T1,,,INV101\n'
                                'T6,2026-01-03,100,0,INR,A,posted,T5,,,INV101\n', 'all.csv')
        states = [bank_relationship_state(self.db, r['id']) for r in rows]
        self.assertTrue(states[0]['blockers'])
        for state in (states[1], states[2], states[3], states[5]):
            self.assertEqual(state['relationships'][0]['state'], 'unresolved')
            self.assertTrue(state['blockers'])
        self.assertEqual(states[4]['relationships'][0]['state'], 'confirmed')

    def test_multiple_reversals_and_context_mismatch(self):
        _, first = self.bank('T1,2026-01-02,100,0,INR,A,reversed,,,,INV101\n', 'a.csv')
        _, reversals = self.bank('T2,2026-01-03,0,100,INR,A,reversal,,T1,,Reverse\n'
                                 'T3,2026-01-03,0,100,INR,A,reversal,,T1,,Reverse\n'
                                 'T4,2026-01-03,0,100,INR,B,reversal,,T1,,Reverse\n', 'b.csv')
        for row in reversals:
            self.assertEqual(bank_relationship_state(self.db, row['id'])['relationships'][0]['state'], 'unresolved')
        self.assertTrue(bank_relationship_state(self.db, first[0]['id'])['blockers'])

    def test_duplicate_ai_proposal_cannot_allocate(self):
        self.bank('T1,2026-01-02,100,0,INR,A,posted,,,,INV101\n', 'a.csv')
        batch, rows = self.bank('T2,2026-01-03,100,0,INR,A,posted,T1,,,INV101\n', 'b.csv')
        proposal = {'invoice_record_id': self.invoice_id, 'bank_record_id': rows[0]['id'], 'reference':'INV-101',
                    'amount':'100', 'relationship_type':'final', 'evidence':['INV101'], 'explanation':'reference',
                    'confidence':'high', 'inconsistencies':[], 'recommendation':'automatic'}
        with patch('ai_allocation.model_proposals', return_value=([proposal], {'model':'test','response_id':'r'})):
            outcome = run(self.db, self.inv, batch)
        self.assertFalse(outcome['executed'])
        self.assertFalse(self.db.execute("SELECT 1 FROM allocation WHERE state='confirmed'").fetchone())

    def test_inconsistent_reversal_preserves_existing_allocation_for_review(self):
        original_batch, original = self.bank('T1,2026-01-02,100,0,INR,A,posted,,,,INV101\n', 'a.csv')
        self.assertEqual(len(execute(self.db, self.inv, original_batch)['matches']), 1)
        self.bank('T2,2026-01-03,0,99,INR,A,reversal,,T1,,Reversal\n', 'b.csv')
        self.assertEqual(self.db.execute('SELECT state FROM allocation').fetchone()[0], 'confirmed')
        self.assertTrue(bank_relationship_state(self.db, original[0]['id'])['blockers'])
        self.assertTrue(self.db.execute("SELECT 1 FROM audit WHERE event LIKE '%Bank relationship requires allocation review%'").fetchone())

    def test_advice_citation_needs_review(self):
        batch, rows = self.bank('T1,2026-01-02,100,0,INR,A,posted,,,INV-101: 100,Acme\n', 'a.csv')
        proposal = {'invoice_record_id': self.invoice_id, 'bank_record_id': rows[0]['id'], 'reference':'INV-101',
                    'amount':'100', 'relationship_type':'final', 'evidence':['INV-101: 100'], 'explanation':'advice',
                    'confidence':'high', 'inconsistencies':[], 'recommendation':'automatic'}
        with patch('ai_allocation.model_proposals', return_value=([proposal], {'model':'test','response_id':'r'})):
            outcome = run(self.db, self.inv, batch)
        self.assertFalse(outcome['executed'])
        self.assertTrue(outcome['review'])

    def test_remittance_advice_preserved_and_not_instruction(self):
        batch, rows = self.bank('T1,2026-01-02,100,0,INR,A,posted,,,INV-101: 100,Acme\n', 'a.csv')
        record = json.loads(rows[0]['normalized'])
        self.assertEqual(record['remittance_advice'], 'INV-101: 100')
        self.assertIsNone(record['reference'])
        self.assertEqual(record['provenance']['remittance_advice']['original_value'], 'INV-101: 100')
        context = build_context(self.db, self.inv, batch, 30, 180)
        payload = request_payload(context, 'test')
        self.assertEqual(json.loads(payload['messages'][1]['content'])['transactions'][0]['remittance_advice'], 'INV-101: 100')
        self.assertFalse(context['transactions'][0]['evidence_consistency']['instructions'])

if __name__ == '__main__': unittest.main()

