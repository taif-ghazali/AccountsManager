from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from import_history_ui import delete_saved_import
from ledger import connect, delete_import, import_excel
from test_development_reset import seed


class DeleteImportTests(unittest.TestCase):
    def test_dialog_deletion_uses_new_connections_for_each_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'ledger.sqlite'
            db = connect(path)
            invoice, bank = seed(db)
            db.close()  # The main Streamlit run has already ended.
            with patch('ledger.connect', side_effect=lambda: connect(path)):
                delete_saved_import(bank)
                db = connect(path)
                self.assertIsNone(db.execute('SELECT 1 FROM batch WHERE id=?', (bank,)).fetchone())
                self.assertIsNotNone(db.execute('SELECT 1 FROM batch WHERE id=?', (invoice,)).fetchone())
                db.close()
                delete_saved_import(invoice)
            db = connect(path)
            self.assertEqual(db.execute('SELECT count(*) FROM batch').fetchone()[0], 0)
            db.close()

    def test_dialog_closes_connection_when_deletion_fails(self):
        db = connect(':memory:')
        _, bank = seed(db)
        db.execute("CREATE TRIGGER fail_dialog_delete BEFORE DELETE ON record BEGIN SELECT RAISE(ABORT, 'failure'); END")
        db.commit()
        with patch('ledger.connect', return_value=db):
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'failure'):
                delete_saved_import(bank)
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute('SELECT 1')

    def test_delete_survives_reopen_and_allows_fresh_import(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'ledger.sqlite'
            db = connect(path)
            invoice, bank = seed(db)
            original_invoice = tuple(db.execute('SELECT * FROM batch WHERE id=?', (invoice,)).fetchone())
            bank_records = [row[0] for row in db.execute('SELECT id FROM record WHERE batch_id=?', (bank,))]
            self.assertTrue(db.execute('SELECT 1 FROM allocation').fetchone())
            delete_import(db, bank)
            db.close()
            db = connect(path)
            self.assertIsNone(db.execute('SELECT * FROM batch WHERE id=?', (bank,)).fetchone())
            self.assertFalse(db.execute('SELECT * FROM record WHERE batch_id=?', (bank,)).fetchall())
            self.assertFalse(db.execute('SELECT * FROM audit WHERE batch_id=?', (bank,)).fetchall())
            self.assertFalse(db.execute('SELECT * FROM allocation').fetchall())
            self.assertFalse(db.execute('SELECT * FROM allocation_evidence').fetchall())
            self.assertEqual(tuple(db.execute('SELECT * FROM batch WHERE id=?', (invoice,)).fetchone()), original_invoice)
            fresh = import_excel(db, b'ID,Description,Amount,Date\nTX1,Acme INV101,100,2026-01-02\n',
                                 'bank.csv', 'CSV', 1,
                                 {'transaction_id': '1: ID', 'description': '2: Description',
                                  'signed_amount': '3: Amount', 'transaction_date': '4: Date'},
                                 'bank', 'INR', None)
            self.assertNotEqual(fresh, bank)
            self.assertNotIn(db.execute('SELECT id FROM record WHERE batch_id=?', (fresh,)).fetchone()[0], bank_records)
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
            db.close()

    def test_failure_rolls_back_everything_and_restores_guard(self):
        db = connect(':memory:')
        self.addCleanup(db.close)
        _, bank = seed(db)
        db.execute("CREATE TRIGGER fail_delete BEFORE DELETE ON record BEGIN SELECT RAISE(ABORT, 'failure'); END")
        db.commit()
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'failure'):
            delete_import(db, bank)
        self.assertTrue(db.execute('SELECT 1 FROM batch WHERE id=?', (bank,)).fetchone())
        self.assertTrue(db.execute('SELECT 1 FROM allocation').fetchone())
        self.assertTrue(db.execute('SELECT 1 FROM allocation_evidence').fetchone())
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'immutable'):
            db.execute('DELETE FROM audit WHERE batch_id=?', (bank,))
        db.rollback()
        with self.assertRaises(ValueError):
            delete_import(db, bank, 'other')


if __name__ == '__main__':
    unittest.main()
