import io
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ai_mapping import validate_result
from ledger import bank_batch_warnings, connect, correct_bank_record, import_excel, source_label, table_headers, workbook
from normalization import normalize


class BankValidationTests(unittest.TestCase):
    mapping = {'transaction_date': '1: Date', 'description': '2: Narration',
               'debit': '3: Debit', 'credit': '4: Credit', 'running_balance': '5: Balance',
               'payment_channel': '6: Txn Category'}
    header = 'Date,Narration,Debit,Credit,Balance,Txn Category\n'

    def import_rows(self, db, rows):
        content = (self.header + rows).encode()
        return import_excel(db, content, 'statement.csv', 'CSV', 1, self.mapping, 'bank', 'INR', 'bank')

    def codes(self, row):
        return {item.get('code') for item in json.loads(row['issues'])['diagnostics']}

    def test_balance_and_narration_missing_amount(self):
        rows = ('2026-01-01,NEFT CR/A,,100,1100,Transfer\n'
                '2026-01-02,NEFT CR/B,,50,1200,UPI\n'
                '2026-01-03,IMPS DR/C,,0,1180,UPI\n')
        with closing(connect(':memory:')) as db:
            batch = self.import_rows(db, rows)
            records = db.execute('SELECT * FROM record ORDER BY row_number').fetchall()
            self.assertEqual([row['accepted'] for row in records], [1, 0, 0])
            self.assertIn('balance_mismatch', self.codes(records[1]))
            self.assertIn('narration_direction', self.codes(records[2]))
            values = json.loads(records[2]['normalized'])
            self.assertIsNone(values['debit'])
            self.assertEqual(values['credit'], '0.00')
            self.assertIsNone(values['signed_amount'])
            self.assertEqual({w['code'] for w in bank_batch_warnings(db, batch)},
                             {'category_inconsistency', 'opening_balance_unavailable', 'balance_data_incomplete'})

    def test_reverse_chronology_and_rounding(self):
        rows = ('2026-01-03,NEFT CR/C,,50,1150.01,Transfer\n'
                '2026-01-02,IMPS DR/B,100,,1100,Transfer\n'
                '2026-01-01,NEFT CR/A,,100,1200,Transfer\n')
        with closing(connect(':memory:')) as db:
            self.import_rows(db, rows)
            records = db.execute('SELECT * FROM record ORDER BY row_number').fetchall()
            self.assertTrue(all(row['accepted'] for row in records))

    def test_date_reset_skips_boundary_and_checks_within_run(self):
        rows = ('2026-01-01,NEFT CR/A,,10,110,Transfer\n'
                '2026-01-02,NEFT CR/B,,10,120,Transfer\n'
                '2026-01-03,NEFT CR/C,,10,130,Transfer\n'
                '2026-01-04,NEFT CR/D,,10,140,Transfer\n'
                '2026-01-05,NEFT CR/E,,10,150,Transfer\n'
                '2026-01-01,NEFT CR/F,,10,500,Transfer\n'
                '2026-01-02,NEFT CR/G,,10,510,Transfer\n'
                '2026-01-03,NEFT CR/H,,10,521,Transfer\n')
        with closing(connect(':memory:')) as db:
            batch = self.import_rows(db, rows)
            records = db.execute('SELECT * FROM record ORDER BY row_number').fetchall()
            self.assertTrue(records[5]['accepted'])
            self.assertIn('balance_mismatch', self.codes(records[7]))
            self.assertIn('chronology_inconsistent', {w['code'] for w in bank_batch_warnings(db, batch)})

    def test_recorded_balance_sequence_and_downstream_corrections(self):
        rows = ('2026-08-02,IMPS DR/A,22347,,2559781,Transfer\n'
                '2026-08-03,NEFT CR/B,,53954,2663735,Transfer\n'
                '2026-08-04,NEFT CR/C,,55551,2719286,Transfer\n')
        with closing(connect(':memory:')) as db:
            batch = self.import_rows(db, rows)
            records = db.execute('SELECT * FROM record ORDER BY row_number').fetchall()
            middle = json.loads(records[1]['issues'])['diagnostics']
            issue = next(item for item in middle if item.get('code') == 'balance_mismatch')
            self.assertEqual(issue['previous_balance'], '2559781.00')
            self.assertEqual(issue['recorded_credit'], '53954.00')
            self.assertIsNone(issue['recorded_debit'])
            self.assertEqual(issue['expected_closing_balance'], '2613735.00')
            self.assertEqual(issue['actual_closing_balance'], '2663735.00')
            self.assertEqual(issue['absolute_discrepancy'], '50000.00')
            self.assertTrue(issue['following_reconciles'])
            self.assertIn('following transaction', issue['message'])
            self.assertTrue(records[2]['accepted'])
            self.assertTrue(correct_bank_record(db, records[1]['id'], {'running_balance': '2613735'}))
            updated = db.execute('SELECT * FROM record ORDER BY row_number').fetchall()
            self.assertTrue(updated[1]['accepted'])
            self.assertIn('balance_mismatch', self.codes(updated[2]))
            next_issue = next(item for item in json.loads(updated[2]['issues'])['diagnostics']
                              if item.get('code') == 'balance_mismatch')
            self.assertEqual(next_issue['absolute_discrepancy'], '50000.00')
            self.assertEqual(self.import_rows(db, rows), batch)
            self.assertIn('balance_mismatch', self.codes(db.execute(
                'SELECT * FROM record WHERE id=?', (records[2]['id'],)).fetchone()))

    def test_multiple_independent_discrepancies_are_not_suppressed(self):
        rows = ('2026-01-01,NEFT CR/A,,10,110,Transfer\n'
                '2026-01-02,NEFT CR/B,,10,130,Transfer\n'
                '2026-01-03,NEFT CR/C,,10,160,Transfer\n'
                '2026-01-04,NEFT CR/D,,10,170,Transfer\n')
        with closing(connect(':memory:')) as db:
            self.import_rows(db, rows)
            records = db.execute('SELECT * FROM record ORDER BY row_number').fetchall()
            self.assertTrue(records[0]['accepted'])
            self.assertIn('balance_mismatch', self.codes(records[1]))
            self.assertIn('balance_mismatch', self.codes(records[2]))
            self.assertTrue(records[3]['accepted'])
            first = next(item for item in json.loads(records[1]['issues'])['diagnostics']
                         if item.get('code') == 'balance_mismatch')
            second = next(item for item in json.loads(records[2]['issues'])['diagnostics']
                          if item.get('code') == 'balance_mismatch')
            self.assertNotIn('following_reconciles', first)
            self.assertTrue(second['following_reconciles'])

    def test_same_day_order_and_missing_balance_are_explained(self):
        rows = ('2026-01-01,NEFT CR/A,,10,,Transfer\n'
                '2026-01-02,NEFT CR/B,,10,130,Transfer\n'
                '2026-01-02,NEFT CR/C,,10,999,Transfer\n'
                '2026-01-03,NEFT CR/D,,10,1009,Transfer\n')
        with closing(connect(':memory:')) as db:
            batch = self.import_rows(db, rows)
            records = db.execute('SELECT * FROM record ORDER BY row_number').fetchall()
            self.assertTrue(all(row['accepted'] for row in records))
            warnings = {item['code'] for item in bank_batch_warnings(db, batch)}
            self.assertIn('opening_balance_unavailable', warnings)
            self.assertIn('same_day_order_uncertain', warnings)

    def test_same_day_group_does_not_create_false_boundary_errors(self):
        rows = ('2026-01-01,NEFT CR/A,,10,100,Transfer\n'
                '2026-01-02,NEFT CR/B,,10,300,Transfer\n'
                '2026-01-02,NEFT CR/C,,10,200,Transfer\n'
                '2026-01-03,NEFT CR/D,,10,500,Transfer\n')
        with closing(connect(':memory:')) as db:
            batch = self.import_rows(db, rows)
            self.assertTrue(all(row['accepted'] for row in db.execute('SELECT accepted FROM record')))
            self.assertIn('same_day_order_uncertain', {w['code'] for w in bank_batch_warnings(db, batch)})

    def test_reimport_revalidates_previous_bank_batches_once(self):
        rows = ('2026-01-01,NEFT CR/A,,100,1100,Transfer\n'
                '2026-01-02,NEFT CR/B,,50,1200,Transfer\n'
                '2026-01-03,NEFT CR/C,,10,1210,Transfer\n')
        with closing(connect(':memory:')) as db:
            with patch('bank_validation.BANK_VALIDATION_VERSION', 1):
                batch = self.import_rows(db, rows)
                row = db.execute('SELECT * FROM record WHERE batch_id=? AND row_number=3', (batch,)).fetchone()
                self.assertTrue(correct_bank_record(db, row['id'], {'credit': '100'}))
            self.assertEqual(self.import_rows(db, rows), batch)
            updated = db.execute('SELECT * FROM record WHERE id=?', (row['id'],)).fetchone()
            self.assertEqual(json.loads(updated['normalized'])['credit'], '100.00')
            self.assertTrue(updated['accepted'])
            audit_count = db.execute('SELECT count(*) FROM audit WHERE batch_id=?', (batch,)).fetchone()[0]
            self.assertEqual(self.import_rows(db, rows), batch)
            self.assertEqual(db.execute('SELECT count(*) FROM audit WHERE batch_id=?', (batch,)).fetchone()[0],
                             audit_count)

    def test_reversal_and_opposite_direction(self):
        mapping = {'transaction_date': 'date', 'description': 'description', 'debit': 'debit', 'credit': 'credit'}
        base = {'date': '2026-01-01', 'debit': '10', 'credit': None}
        reversed_record, errors, _ = normalize({**base, 'description': 'NEFT CR/Reversal'}, mapping, 'bank', 'INR', 'bank')
        self.assertFalse(errors)
        self.assertFalse(any(item.get('code') == 'narration_direction' for item in reversed_record['diagnostics']))
        conflict, errors, _ = normalize({**base, 'description': 'NEFT CR/Customer'}, mapping, 'bank', 'INR', 'bank')
        self.assertFalse(errors)
        self.assertTrue(any(item.get('code') == 'narration_direction' and item['severity'] == 'non-critical'
                            for item in conflict['diagnostics']))

    def test_category_mapping_requires_review(self):
        fields = [dict(field='payment_channel', column=1, confidence='high', reason='Category')]
        result = validate_result({'fields': fields, 'extras': [], 'issues': []}, ['Txn Category'], 'bank')
        self.assertTrue(any('Confirm its meaning' in issue['message'] for issue in result['issues']))

    def test_corrections_revalidate_neighbours_and_persist(self):
        rows = ('2026-01-01,NEFT CR/A,,100,1100,Transfer\n'
                '2026-01-02,NEFT CR/B,,50,1200,UPI\n'
                '2026-01-03,IMPS DR/C,,0,1180,UPI\n')
        with closing(connect(':memory:')) as db:
            batch = self.import_rows(db, rows)
            records = db.execute('SELECT * FROM record ORDER BY row_number').fetchall()
            self.assertIn('50.00', json.loads(records[1]['issues'])['errors'][0])
            self.assertTrue(correct_bank_record(db, records[1]['id'], {'credit': '100'}))
            self.assertTrue(correct_bank_record(db, records[2]['id'], {'debit': '20'}))
            current = db.execute('SELECT * FROM record WHERE id=?', (records[2]['id'],)).fetchone()
            self.assertEqual(json.loads(current['normalized'])['provenance']['debit']['original_value'], '')
            self.assertFalse(correct_bank_record(db, records[2]['id'], {'debit': '21'}))
            self.assertEqual(self.import_rows(db, rows), batch)
            current = db.execute('SELECT * FROM record WHERE id=?', (records[2]['id'],)).fetchone()
            self.assertIn('balance_mismatch', self.codes(current))
            self.assertEqual(json.loads(current['normalized'])['debit'], '21.00')
            self.assertEqual(db.execute("SELECT count(*) FROM audit WHERE event LIKE '%Record corrected%'").fetchone()[0], 3)
            self.assertFalse(correct_bank_record(db, records[1]['id'], {'running_balance': '1201'}))
            current = db.execute('SELECT * FROM record WHERE id=?', (records[2]['id'],)).fetchone()
            self.assertNotIn('balance_mismatch', self.codes(current))

    def test_correction_clears_side_and_validates_dates_and_metadata(self):
        mapping = {'transaction_date': 'date', 'description': 'description', 'debit': 'debit',
                   'credit': 'credit', 'transaction_id': 'id'}
        raw = {'date': '31/13/2026', 'description': '', 'debit': None, 'credit': None, 'id': ''}
        result, errors, _ = normalize(raw, mapping, 'bank', 'INR', 'bank')
        self.assertTrue(any('transaction_date' in error for error in errors))
        self.assertTrue(any(item.get('code') == 'missing_metadata' and item['field'] == 'transaction_id'
                            for item in result['diagnostics']))
        self.assertTrue(any(item.get('code') == 'missing_metadata' and item['field'] == 'description'
                            for item in result['diagnostics']))
        for direction in ('DR', 'CR'):
            record, errors, _ = normalize({**raw, 'description': f'IMPS {direction}/Party'},
                                          mapping, 'bank', 'INR', 'bank')
            self.assertTrue(any(item.get('code') == 'narration_direction' for item in record['diagnostics']))
            self.assertIsNone(record['signed_amount'])
        with closing(connect(':memory:')) as db:
            batch = self.import_rows(db, '2026-01-01,IMPS DR/A,10,10,990,Transfer\n')
            row = db.execute('SELECT * FROM record WHERE batch_id=?', (batch,)).fetchone()
            self.assertTrue(correct_bank_record(db, row['id'], {'credit': ''}))
            record = json.loads(db.execute('SELECT normalized FROM record WHERE id=?', (row['id'],)).fetchone()[0])
            self.assertEqual(record['credit'], None)
            self.assertEqual(record['provenance']['credit']['original_value'], '10')
            with self.assertRaises(ValueError):
                correct_bank_record(db, row['id'], {'transaction_date': '31/13/2026'})

    def test_ambiguous_date_and_missing_identifier_corrections(self):
        content = b'Date,ID,Amount,Narration\n04/05/2026,,10,Customer payment\n'
        mapping = {'transaction_date': '1: Date', 'transaction_id': '2: ID',
                   'signed_amount': '3: Amount', 'description': '4: Narration'}
        with closing(connect(':memory:')) as db:
            batch = import_excel(db, content, 'ambiguous.csv', 'CSV', 1, mapping, 'bank', 'INR', 'bank')
            row = db.execute('SELECT * FROM record WHERE batch_id=?', (batch,)).fetchone()
            self.assertFalse(row['accepted'])
            self.assertIn('missing_metadata', self.codes(row))
            self.assertTrue(correct_bank_record(db, row['id'], {
                'transaction_date': '2026-05-04', 'transaction_id': 'TX-1'}))
            updated = db.execute('SELECT * FROM record WHERE id=?', (row['id'],)).fetchone()
            self.assertNotIn('missing_metadata', self.codes(updated))
            self.assertEqual(json.loads(updated['normalized'])['provenance']['transaction_id']['original_value'], '')

    def test_history_uses_narration_fallback(self):
        from streamlit.testing.v1 import AppTest

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'db.sqlite'
            with closing(connect(path)) as db:
                batch = self.import_rows(db, '2026-01-01,NEFT CR/Acme,,100,1100,Transfer\n')
            with patch('ledger.connect', side_effect=lambda: connect(path)):
                app = AppTest.from_file(str(Path(__file__).with_name('app.py'))).run()
                app.selectbox(key='selected_import').set_value(batch).run()
                self.assertFalse(app.exception)
                table = next(frame.value for frame in app.dataframe
                             if 'Narration' in frame.value.columns)
                self.assertEqual(table.iloc[0]['Narration'], 'NEFT CR/Acme')

    def test_bank_correction_through_streamlit(self):
        from streamlit.testing.v1 import AppTest

        rows = ('2026-01-01,NEFT CR/A,,100,1100,Transfer\n'
                '2026-01-02,IMPS DR/B,,0,1080,Transfer\n')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'db.sqlite'
            with closing(connect(path)) as db:
                batch = self.import_rows(db, rows)
            with patch('ledger.connect', side_effect=lambda: connect(path)):
                app = AppTest.from_file(str(Path(__file__).with_name('app.py'))).run()
                app.selectbox(key='selected_import').set_value(batch).run()
                next(item for item in app.selectbox if item.label == 'Inspect source row').set_value(1).run()
                self.assertFalse(app.exception)
                self.assertTrue(any('Debit original value' in item.value for item in app.caption))
                next(item for item in app.text_input if item.label == 'Debit').set_value('20')
                next(item for item in app.button if item.label == 'Save bank correction').click().run()
                self.assertFalse(app.exception)
            with closing(connect(path)) as db:
                row = db.execute('SELECT * FROM record WHERE batch_id=? AND row_number=3', (batch,)).fetchone()
                self.assertTrue(row['accepted'])
                self.assertEqual(json.loads(row['normalized'])['debit'], '20.00')

    def test_balance_correction_updates_following_row_in_streamlit(self):
        from streamlit.testing.v1 import AppTest

        rows = ('2026-08-02,IMPS DR/A,22347,,2559781,Transfer\n'
                '2026-08-03,NEFT CR/B,,53954,2663735,Transfer\n'
                '2026-08-04,NEFT CR/C,,55551,2719286,Transfer\n')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'db.sqlite'
            with closing(connect(path)) as db:
                batch = self.import_rows(db, rows)
            with patch('ledger.connect', side_effect=lambda: connect(path)):
                app = AppTest.from_file(str(Path(__file__).with_name('app.py'))).run()
                app.selectbox(key='selected_import').set_value(batch).run()
                next(item for item in app.selectbox if item.label == 'Inspect source row').set_value(1).run()
                self.assertTrue(any('following transaction' in item.value for item in app.error))
                next(item for item in app.text_input if item.label == 'Running Balance').set_value('2613735')
                next(item for item in app.button if item.label == 'Save bank correction').click().run()
                next(item for item in app.selectbox if item.label == 'Inspect source row').set_value(2).run()
                self.assertFalse(app.exception)
                self.assertTrue(any('50,000.00' in item.value for item in app.error))
            with closing(connect(path)) as db:
                later = db.execute('SELECT * FROM record WHERE batch_id=? AND row_number=4', (batch,)).fetchone()
                self.assertIn('balance_mismatch', self.codes(later))

    def test_reference_workbooks(self):
        downloads = Path.home() / 'Downloads'
        samples = [
            ('M1_Adversary_Bank_Set_1.xlsx',
             'transaction_date description transaction_id debit credit running_balance value_date payment_channel',
             {11, 33, 44, 57, 84, 98}),
            ('M1_Normal_Bank_Set_1.xlsx',
             'transaction_date value_date description transaction_id debit credit running_balance', set()),
        ]
        for filename, fields, expected in samples:
            path = downloads / filename
            if not path.exists():
                self.skipTest(f'{filename} unavailable')
            content = path.read_bytes()
            book = workbook(content)
            try:
                sheet = book.sheetnames[0]
                headers = table_headers(book, sheet, 1)
                mapping = {field: source_label(index, headers[index - 1])
                           for index, field in enumerate(fields.split(), 1)}
                with closing(connect(':memory:')) as db:
                    batch = import_excel(db, content, filename, sheet, 1, mapping, 'bank', 'INR', 'bank')
                    records = db.execute('SELECT * FROM record WHERE batch_id=?', (batch,)).fetchall()
                    self.assertEqual({row['row_number'] for row in records if not row['accepted']}, expected)
                    original = db.execute('SELECT original FROM batch WHERE id=?', (batch,)).fetchone()[0]
                    self.assertEqual(original, content)
                    self.assertEqual(import_excel(db, content, filename, sheet, 1, mapping,
                                                  'bank', 'INR', 'bank'), batch)
                    if expected:
                        by_number = {row['row_number']: row for row in records}
                        message = ' '.join(json.loads(by_number[84]['issues'])['errors'])
                        self.assertIn('103,954.00', message)
                        self.assertIn('53,954.00', message)
                        self.assertIn('50,000.00', message)
                        issue = next(item for item in json.loads(by_number[84]['issues'])['diagnostics']
                                     if item.get('code') == 'balance_mismatch')
                        self.assertEqual(issue['source_row'], 84)
                        self.assertEqual(issue['transaction_id'], 'UTR26ADV1000083')
                        self.assertEqual(issue['following_row'], 85)
                        self.assertTrue(correct_bank_record(db, by_number[84]['id'], {'credit': '103954'}))
                        self.assertTrue(correct_bank_record(db, by_number[98]['id'], {'debit': '35652'}))
                        self.assertTrue(correct_bank_record(db, by_number[44]['id'], {'transaction_date': '2026-09-12'}))
                        self.assertEqual(import_excel(db, content, filename, sheet, 1, mapping,
                                                      'bank', 'INR', 'bank'), batch)
                        row = db.execute('SELECT accepted, normalized FROM record WHERE id=?',
                                         (by_number[98]['id'],)).fetchone()
                        self.assertTrue(row['accepted'])
                        self.assertEqual(json.loads(row['normalized'])['provenance']['debit']['original_value'], None)
            finally:
                book.close()


if __name__ == '__main__':
    unittest.main()
