import unittest
import json
import sqlite3
from decimal import Decimal

from allocation_balances import balances
from ledger import connect, import_excel
from matching import confirm_allocation, deallocate, execute


class AllocationBalanceTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)
        self.invoice = import_excel(self.db, b'Invoice,Amount,Date\nINV-101,100,2026-01-01\n',
                                    'i.csv', 'CSV', 1,
                                    {'invoice_number': '1: Invoice', 'invoice_amount': '2: Amount', 'invoice_date': '3: Date'},
                                    'invoice', 'INR', 'receivable')
        self.bank = import_excel(self.db, b'ID,Description,Amount,Date\nTX1,INV101,100,2026-01-02\n',
                                 'b.csv', 'CSV', 1,
                                 {'transaction_id': '1: ID', 'description': '2: Description', 'signed_amount': '3: Amount', 'transaction_date': '4: Date'},
                                 'bank', 'INR', None)

    def test_allocation_and_reversal_change_both_balances(self):
        self.assertEqual(balances(self.db, self.invoice)[0]['remaining'], Decimal('100'))
        execute(self.db, self.invoice, self.bank)
        invoice = balances(self.db, self.invoice)[0]
        bank = balances(self.db, self.bank)[0]
        self.assertEqual((invoice['allocated'], invoice['remaining']), (Decimal('100'), Decimal('0')))
        self.assertEqual((bank['allocated'], bank['remaining']), (Decimal('100'), Decimal('0')))
        allocation = self.db.execute('SELECT id, invoice_record_id FROM allocation').fetchone()
        deallocate(self.db, allocation['id'], allocation['invoice_record_id'])
        self.assertEqual(balances(self.db, self.invoice)[0]['remaining'], Decimal('100'))
        self.assertEqual(balances(self.db, self.bank)[0]['remaining'], Decimal('100'))

    def test_corrupt_allocation_is_flagged(self):
        execute(self.db, self.invoice, self.bank)
        row = self.db.execute('SELECT id, normalized FROM record WHERE batch_id=?', (self.invoice,)).fetchone()
        data = json.loads(row['normalized'])
        data['currency'] = 'USD'
        self.db.execute('UPDATE record SET normalized=? WHERE id=?', (json.dumps(data), row['id']))
        self.assertFalse(balances(self.db, self.invoice)[0]['valid'])

    def test_partial_allocations_and_database_limits(self):
        second = import_excel(self.db, b'ID,Description,Amount,Date\nTX2,INV101,70,2026-01-03\n',
                              'b2.csv', 'CSV', 1,
                              {'transaction_id': '1: ID', 'description': '2: Description', 'signed_amount': '3: Amount', 'transaction_date': '4: Date'},
                              'bank', 'INR', None)
        invoice_id = self.db.execute('SELECT id FROM record WHERE batch_id=?', (self.invoice,)).fetchone()[0]
        bank_id = self.db.execute('SELECT id FROM record WHERE batch_id=?', (self.bank,)).fetchone()[0]
        second_id = self.db.execute('SELECT id FROM record WHERE batch_id=?', (second,)).fetchone()[0]
        first = confirm_allocation(self.db, invoice_id, bank_id, '40')
        self.assertEqual(balances(self.db, self.invoice)[0]['remaining'], Decimal('60'))
        self.assertEqual(balances(self.db, self.bank)[0]['remaining'], Decimal('60'))
        with self.assertRaises(ValueError):
            confirm_allocation(self.db, invoice_id, second_id, '61')
        confirm_allocation(self.db, invoice_id, second_id, '60')
        self.assertEqual(balances(self.db, self.invoice)[0]['remaining'], Decimal('0'))
        self.assertEqual(balances(self.db, second)[0]['remaining'], Decimal('10'))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE allocation SET amount_decimal='41' WHERE id=?", (first,))
        self.db.rollback()
        deallocate(self.db, first, invoice_id)
        self.assertEqual(balances(self.db, self.invoice)[0]['remaining'], Decimal('40'))
        self.assertEqual(balances(self.db, self.bank)[0]['remaining'], Decimal('100'))

    def test_one_payment_can_cover_multiple_invoices_without_overallocation(self):
        second = import_excel(self.db, b'Invoice,Amount,Date\nINV-202,70,2026-01-01\n',
                              'i2.csv', 'CSV', 1,
                              {'invoice_number': '1: Invoice', 'invoice_amount': '2: Amount', 'invoice_date': '3: Date'},
                              'invoice', 'INR', 'receivable')
        invoice_id = self.db.execute('SELECT id FROM record WHERE batch_id=?', (self.invoice,)).fetchone()[0]
        second_id = self.db.execute('SELECT id FROM record WHERE batch_id=?', (second,)).fetchone()[0]
        bank_id = self.db.execute('SELECT id FROM record WHERE batch_id=?', (self.bank,)).fetchone()[0]
        confirm_allocation(self.db, invoice_id, bank_id, '60')
        with self.assertRaises(ValueError):
            confirm_allocation(self.db, second_id, bank_id, '41')
        confirm_allocation(self.db, second_id, bank_id, '40')
        self.assertEqual(balances(self.db, self.bank)[0]['remaining'], Decimal('0'))
        self.assertEqual(balances(self.db, second)[0]['remaining'], Decimal('30'))
        with self.assertRaises(ValueError):
            confirm_allocation(self.db, invoice_id, bank_id, '1')

    def test_manual_confirmation_respects_invoice_window(self):
        invoice_id = self.db.execute('SELECT id FROM record WHERE batch_id=?', (self.invoice,)).fetchone()[0]
        bank_id = self.db.execute('SELECT id FROM record WHERE batch_id=?', (self.bank,)).fetchone()[0]
        with self.assertRaisesRegex(ValueError, 'window'):
            confirm_allocation(self.db, invoice_id, bank_id, '10', lookback=0, lookahead=0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
