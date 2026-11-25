import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from development_reset import (CONFIRMATION, ENABLE_ENV, history_counts,
                               reset_import_history, schema_snapshot)
from import_history_ui import sync_import_history
from ledger import connect, import_excel
from matching import execute


def seed(db):
    invoices = import_excel(db, b'Invoice,Customer,Amount,Date\nINV-101,Acme,100,2026-01-01\n',
                            'invoices.csv', 'CSV', 1,
                            {'invoice_number': '1: Invoice', 'counterparty': '2: Customer',
                             'invoice_amount': '3: Amount', 'invoice_date': '4: Date'},
                            'invoice', 'INR', 'receivable')
    bank = import_excel(db, b'ID,Description,Amount,Date\nTX1,Acme INV101,100,2026-01-02\n',
                        'bank.csv', 'CSV', 1,
                        {'transaction_id': '1: ID', 'description': '2: Description',
                         'signed_amount': '3: Amount', 'transaction_date': '4: Date'},
                        'bank', 'INR', None)
    execute(db, invoices, bank)
    return invoices, bank


class DevelopmentResetTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {ENABLE_ENV: '1'}))
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)
        self.invoices, self.bank = seed(self.db)

    def test_reset_preserves_schema_other_workspace_and_allows_fresh_imports(self):
        db = self.db
        with db:
            db.execute("INSERT INTO workspace VALUES ('other','Other workspace')")
            db.execute('''INSERT INTO batch SELECT 'other-batch','other',filename,digest,kind,
                          sheet,created,configuration,original FROM batch WHERE id=?''', (self.invoices,))
            db.execute('''INSERT INTO record SELECT 'other-record','other-batch',row_number,
                          original,normalized,issues,accepted FROM record WHERE batch_id=?''', (self.invoices,))
            db.execute("INSERT INTO audit VALUES ('other-audit','other-batch','today','Import committed')")
            db.execute('CREATE TABLE preferences (name TEXT, value TEXT)')
            db.execute("INSERT INTO preferences VALUES ('theme','dark')")
        schema = schema_snapshot(db)
        foreign_rows = [tuple(row) for row in db.execute("SELECT * FROM record WHERE id='other-record'")]
        counts = history_counts(db)
        self.assertEqual(counts['allocation'], 1)
        self.assertEqual(counts['allocation_evidence'], 1)
        self.assertEqual(reset_import_history(db, CONFIRMATION), counts)
        self.assertFalse(any(history_counts(db).values()))
        self.assertEqual(schema_snapshot(db), schema)
        self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM record WHERE id='other-record'")], foreign_rows)
        self.assertEqual(tuple(db.execute('SELECT * FROM preferences').fetchone()), ('theme', 'dark'))
        self.assertEqual(db.execute('SELECT count(*) FROM workspace').fetchone()[0], 2)
        self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'immutable'):
            db.execute("DELETE FROM audit WHERE id='other-audit'")
        db.rollback()
        self.assertFalse(any(reset_import_history(db, CONFIRMATION).values()))
        new_invoices, new_bank = seed(db)
        self.assertNotEqual(new_invoices, self.invoices)
        self.assertNotEqual(new_bank, self.bank)
        self.assertEqual(history_counts(db)['allocation'], 1)

    def test_failure_restores_rows_allocations_and_audit_guard(self):
        self.db.execute("CREATE TRIGGER fail_reset BEFORE DELETE ON record BEGIN SELECT RAISE(ABORT,'test failure'); END")
        self.db.commit()
        schema = schema_snapshot(self.db)
        before = {table: [tuple(row) for row in self.db.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                  for table in ['batch', 'record', 'audit', 'allocation', 'allocation_evidence']}
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'test failure'):
            reset_import_history(self.db, CONFIRMATION)
        self.assertEqual(schema_snapshot(self.db), schema)
        for table, rows in before.items():
            self.assertEqual([tuple(row) for row in self.db.execute(f'SELECT * FROM {table} ORDER BY rowid')], rows)

    def test_requires_development_flag_confirmation_and_idle_transaction(self):
        before = history_counts(self.db)
        with patch.dict(os.environ, {ENABLE_ENV: '0'}):
            with self.assertRaisesRegex(ValueError, 'disabled'):
                reset_import_history(self.db, CONFIRMATION)
        with self.assertRaisesRegex(ValueError, 'Type'):
            reset_import_history(self.db, 'yes')
        self.db.execute('BEGIN')
        with self.assertRaisesRegex(ValueError, 'current transaction'):
            reset_import_history(self.db, CONFIRMATION)
        self.db.rollback()
        self.assertEqual(history_counts(self.db), before)

    def test_session_invalidation_preserves_unrelated_preferences(self):
        state = {'theme': 'dark', 'selected_import': self.invoices,
                 'workbench-invoice-batch': self.invoices, 'workbench-bank-batch': self.bank,
                 'imports-upload': b'old upload', 'analysis-old': {}, 'settings-old': {},
                 'a' * 64 + '-invoice-invoice_amount': 'old column'}
        sync_import_history(self.db, state)
        # Adding a batch does not discard a user's current import controls.
        sync_import_history(self.db, state)
        self.assertEqual(state['selected_import'], self.invoices)
        reset_import_history(self.db, CONFIRMATION)
        sync_import_history(self.db, state)
        self.assertEqual(state, {'theme': 'dark', '_import_history_ids': set()})


class DevelopmentResetUITests(unittest.TestCase):
    def test_deliberate_reset_clears_workbench_and_import_history(self):
        from streamlit.testing.v1 import AppTest

        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'ledger.sqlite'
            db = connect(database)
            invoices, bank = seed(db)
            db.close()
            with (patch('ledger.connect', side_effect=lambda: connect(database)),
                  patch.dict(os.environ, {ENABLE_ENV: '1'})):
                app = AppTest.from_file(str(Path(__file__).with_name('app.py'))).run()
                self.assertFalse(app.exception)
                self.assertTrue(app.button(key='dev-reset-submit').disabled)
                app.radio[0].set_value('Reconciliation Workbench').run()
                app.selectbox(key='workbench-invoice-batch').set_value(invoices).run()
                app.selectbox(key='workbench-bank-batch').set_value(bank).run()
                self.assertTrue(any('Invoice row 2' in item.label for item in app.expander))
                app.text_input(key='dev-reset-confirmation').set_value(CONFIRMATION).run()
                app.button(key='dev-reset-submit').click().run()
                self.assertFalse(app.exception)
                self.assertEqual(app.selectbox(key='workbench-invoice-batch').options, ['Select an import'])
                self.assertIsNone(app.selectbox(key='workbench-bank-batch').value)
                self.assertFalse(any('Invoice row 2' in item.label for item in app.expander))
                self.assertTrue(any('Import history cleared' in item.value for item in app.success))
                app.radio[0].set_value('Imports').run()
                self.assertFalse(app.exception)
                self.assertFalse(any(item.label == 'Import' for item in app.selectbox))
                self.assertTrue(any('first import' in item.value for item in app.info))
            with patch('ledger.connect', side_effect=lambda: connect(database)), patch.dict(os.environ, {ENABLE_ENV: '0'}):
                app = AppTest.from_file(str(Path(__file__).with_name('app.py'))).run()
                self.assertFalse(any(item.label == 'Reset import history' for item in app.button))


if __name__ == '__main__':
    unittest.main()
