import json
import sqlite3
import unittest
from unittest.mock import patch

from ai_mapping import detect_columns
from ledger import connect, import_excel
from record_schema import bank_status_allows_allocation
from mapping import field_search, suggest_mapping
from matching import inspect, confirm_allocation, execute, deallocate
from test_hybrid_mapping import response, mapping


class ImportIntelligenceTests(unittest.TestCase):
    def test_partial_ai_recovery(self):
        headers = ['transaction_date', 'credit_amount', 'memo x', 'token x', 'extra x']
        proposals = [mapping('description', 3, evidence='memo x'), mapping('reference', 3, evidence='memo x'),
                     mapping('bank_account', 4, evidence='token x'), mapping('bank_name', 99, evidence='extra x'),
                     mapping('credit', 5, evidence='extra x'), mapping('bank_account', 5, evidence='extra x')]
        with patch('ai_mapping.request_completion', return_value=response(proposals)):
            result = detect_columns(headers, [['2026-01-01', 10, 'memo', 'account', 'x']], 'bank', 'key', 'model', 'Bank')
        self.assertEqual(result['mapping']['description'], '3: memo x')
        self.assertEqual(result['mapping']['bank_account'], '4: token x')
        self.assertEqual(len(result['rejected_ai_proposals']), 4)
        self.assertTrue(result['requires_confirmation'])

    def test_reference_and_search(self):
        fields = ['reference', 'bank_account', 'counterparty_account', 'credit', 'signed_amount', 'unsigned_amount']
        self.assertEqual(field_search(fields, 'utr'), ['reference'])
        self.assertEqual(field_search(fields, 'bank account'), ['bank_account'])
        self.assertEqual(field_search(fields, 'credit amount'), ['credit'])
        self.assertEqual(field_search(fields, 'sou'), [])
        found, notes = suggest_mapping(['utr', 'remittance_reference', 'bank_account', 'counterparty_account'], [], 'bank')
        self.assertNotIn('reference', found)
        self.assertIn('Multiple', notes['reference'])
        self.assertEqual(found['bank_account'], '3: bank_account')
        self.assertEqual(found['counterparty_account'], '4: counterparty_account')

    def test_missing_historical_and_corrected_status(self):
        self.assertTrue(bank_status_allows_allocation({}))
        self.assertTrue(bank_status_allows_allocation({'transaction_status': None}))
        self.assertTrue(bank_status_allows_allocation({'transaction_status': '  '}))
        self.assertFalse(bank_status_allows_allocation({'transaction_status': None, 'provenance': {
            'transaction_status': {'status': 'invalid', 'original_value': 'unknown'}}}))
        self.assertTrue(bank_status_allows_allocation({'transaction_status': None, 'provenance': {
            'transaction_status': {'status': 'corrected', 'original_value': 'unknown', 'corrected_value': ''}}}))
        self.assertFalse(bank_status_allows_allocation({'transaction_status': None, 'provenance': {
            'transaction_status': {'status': 'corrected', 'original_value': '', 'corrected_value': 'unknown'}}}))

    def test_historical_record_without_status_remains_allocatable(self):
        db = connect(':memory:')
        self.addCleanup(db.close)
        imap = {'invoice_number':'1: Invoice', 'counterparty':'2: Customer', 'invoice_amount':'3: Amount', 'invoice_date':'4: Date'}
        bmap = {'transaction_id':'1: ID', 'description':'2: Description', 'signed_amount':'3: Amount', 'transaction_date':'4: Date'}
        inv = import_excel(db, b'Invoice,Customer,Amount,Date\nINV-101,Acme,100,2026-01-01\n', 'i.csv', 'CSV', 1, imap, 'invoice', 'INR', 'receivable')
        bank = import_excel(db, b'ID,Description,Amount,Date\nT1,INV101,100,2026-01-02\n', 'b.csv', 'CSV', 1, bmap, 'bank', 'INR', None)
        row = db.execute('SELECT id, normalized FROM record WHERE batch_id=?', (bank,)).fetchone()
        data = json.loads(row['normalized'])
        data.pop('transaction_status')
        data['schema_version'] = 12
        db.execute('UPDATE record SET normalized=? WHERE id=?', (json.dumps(data), row['id']))
        db.commit()
        self.assertEqual(len(execute(db, inv, bank)['matches']), 1)
        restored = json.loads(db.execute('SELECT normalized FROM record WHERE id=?', (row['id'],)).fetchone()[0])
        self.assertNotIn('transaction_status', restored)

    def test_status_persistence_and_allocation_paths(self):
        for status in ['POSTED', 'pending', 'reversed', 'cancelled', 'mystery', '']:
            with self.subTest(status=status):
                db = connect(':memory:')
                try:
                    imap = {'invoice_number':'1: Invoice', 'counterparty':'2: Customer', 'invoice_amount':'3: Amount', 'invoice_date':'4: Date'}
                    bmap = {'transaction_id':'1: ID', 'description':'2: Description', 'signed_amount':'3: Amount', 'transaction_date':'4: Date', 'transaction_status':'5: Status'}
                    inv = import_excel(db, b'Invoice,Customer,Amount,Date\nINV-101,Acme,100,2026-01-01\n', 'i.csv', 'CSV', 1, imap, 'invoice', 'INR', 'receivable')
                    content = ('ID,Description,Amount,Date,Status\nT1,INV101,100,2026-01-02,' + status + '\n').encode()
                    bank = import_excel(db, content, 'b.csv', 'CSV', 1, bmap, 'bank', 'INR', None)
                    row = db.execute('SELECT id, normalized FROM record WHERE batch_id=?', (bank,)).fetchone()
                    data = json.loads(row['normalized'])
                    self.assertEqual(data['transaction_status'], status.lower() if status.lower() in ('posted','pending','reversed','cancelled') else None)
                    self.assertEqual(data['provenance']['transaction_status']['original_value'], status)
                    invoice_id = db.execute('SELECT id FROM record WHERE batch_id=?', (inv,)).fetchone()[0]
                    if status in ('POSTED', ''):
                        result = execute(db, inv, bank)
                        self.assertEqual(len(result['matches']), 1)
                        allocation = db.execute('SELECT id FROM allocation').fetchone()[0]
                        deallocate(db, allocation, row['id'])
                        self.assertEqual(json.loads(db.execute('SELECT normalized FROM record WHERE id=?', (row['id'],)).fetchone()[0])['transaction_status'], 'posted' if status else None)
                    else:
                        self.assertFalse(inspect(db, inv, bank)['matches'])
                        with self.assertRaises(ValueError):
                            confirm_allocation(db, invoice_id, row['id'], '100')
                        with self.assertRaises(sqlite3.IntegrityError):
                            db.execute("INSERT INTO allocation VALUES (?,?,?,?,?,?,?)", ('direct', 'local', invoice_id, row['id'], '100', 'INR', 'confirmed'))
                        db.rollback()
                finally:
                    db.close()

if __name__ == '__main__':
    unittest.main()

