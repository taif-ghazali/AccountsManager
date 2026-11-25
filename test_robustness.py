import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from openpyxl import Workbook
from ledger import connect, import_excel, workbook
from normalization import normalize


class RobustnessTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.db = connect(Path(folder) / 'test.sqlite')
        self.addCleanup(self.db.close)

    def load(self, content):
        return import_excel(self.db, content, 'test.csv', 'CSV', 1,
                            {'invoice_number': '1: ID', 'invoice_amount': '2: Amount'},
                            'invoice', 'GBP', 'receivable')

    def test_csv_delimiters_encodings_and_precision(self):
        for delimiter in (',', ';', '\t', '|'):
            for encoding in ('utf-8', 'utf-8-sig', 'utf-16', 'cp1252'):
                with self.subTest(delimiter=delimiter, encoding=encoding):
                    text = delimiter.join(['ID', 'Amount', 'Notes']) + '\n' + delimiter.join(['A', '123456789012345678901.01', '£ payment'])
                    batch = self.load(text.encode(encoding))
                    row = self.db.execute('SELECT * FROM record WHERE batch_id=?', (batch,)).fetchone()
                    self.assertEqual(json.loads(row['normalized'])['invoice_amount'], '123456789012345678901.01')
                    self.assertEqual(json.loads(row['original'])['3: Notes'], '£ payment')

    def test_uneven_rows_blanks_quotes_and_formula_text_preserved(self):
        content = b'ID,Amount\nA,10,"line one\nline two"\n\nB\nC,20,=1+1,extra\n'
        batch = self.load(content)
        rows = self.db.execute('SELECT * FROM record WHERE batch_id=? ORDER BY row_number', (batch,)).fetchall()
        self.assertEqual([row['accepted'] for row in rows], [1, 0, 0, 1])
        self.assertEqual(json.loads(rows[0]['original'])['3: Unnamed'], 'line one\nline two')
        self.assertEqual(json.loads(rows[3]['original'])['4: Unnamed'], 'extra')
        self.assertEqual(json.loads(rows[3]['original'])['3: Unnamed'], '=1+1')
        self.assertEqual(self.db.execute('SELECT original FROM batch').fetchone()[0], content)

    def test_empty_and_malformed_files_leave_no_batches(self):
        for content in (b'', b'   ', b'ID,Amount\n', b'\nA,1\n', b'ID,Amount\nA,"unterminated'):
            with self.subTest(content=content):
                with self.assertRaises(ValueError):
                    self.load(content)
        self.assertEqual(self.db.execute('SELECT count(*) FROM batch').fetchone()[0], 0)
        with self.assertRaisesRegex(ValueError, 'XLSX'):
            workbook(b'not a zip', 'bad.xlsx')

    def test_partial_and_all_invalid_imports_and_exact_retry(self):
        content = b'ID,Amount\nA,10\nB,broken\n'
        batch = self.load(content)
        self.assertEqual(self.load(content), batch)
        self.assertEqual(self.db.execute('SELECT sum(accepted) FROM record').fetchone()[0], 1)
        rejected = self.load(b'ID,Amount\nB,broken\n')
        self.assertEqual(self.db.execute('SELECT accepted FROM record WHERE batch_id=?', (rejected,)).fetchone()[0], 0)

    def test_duplicate_flags_respect_source_differences(self):
        self.load(b'ID,Amount,Extra\nA,10,x\nA,10,x\nA,10,y\nA,11,x\n')
        flags = [any('duplicate' in item['message'] for item in json.loads(row[0])['diagnostics'])
                 for row in self.db.execute('SELECT issues FROM record ORDER BY row_number')]
        self.assertEqual(flags, [False, True, False, False])

    def test_failure_rolls_back_then_retry_works(self):
        from ledger import normalize as original
        calls = 0
        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError('synthetic failure')
            return original(*args, **kwargs)
        content = b'ID,Amount\nA,10\nB,20'
        with patch('ledger.normalize', side_effect=fail_second):
            with self.assertRaises(RuntimeError):
                self.load(content)
        for table in ('batch', 'record', 'audit'):
            self.assertEqual(self.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)
        self.load(content)
        self.assertEqual(self.db.execute('SELECT count(*) FROM record').fetchone()[0], 2)

    def test_invalid_debit_does_not_generate_amount(self):
        raw = {'debit': 'broken', 'credit': '10', 'transaction_date': '2026-11-01'}
        result, errors, _ = normalize(raw, {field: field for field in raw}, 'bank', 'GBP', 'bank')
        self.assertTrue(errors)
        self.assertIsNone(result['signed_amount'])

    def test_xlsx_multiple_sheets_and_unnamed_overflow(self):
        book = Workbook()
        book.active.title = 'Empty'
        sheet = book.create_sheet('Invoices')
        sheet.append(['ID', 'Amount'])
        sheet.append(['A', 10, 'retained'])
        output = io.BytesIO()
        book.save(output)
        content = output.getvalue()
        with self.assertRaisesRegex(ValueError, 'header row is empty'):
            import_excel(self.db, content, 'test.xlsx', 'Empty', 1, {}, 'invoice', 'GBP', 'receivable')
        batch = import_excel(self.db, content, 'test.xlsx', 'Invoices', 1,
                             {'invoice_number': '1: ID', 'invoice_amount': '2: Amount'}, 'invoice', 'GBP', 'receivable')
        raw = json.loads(self.db.execute('SELECT original FROM record WHERE batch_id=?', (batch,)).fetchone()[0])
        self.assertEqual(raw['3: Unnamed'], 'retained')
