import json
import io
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from batch_export import export_batch
from ledger import connect, correct_record, import_excel
from mapping import suggest_mapping
from normalization import normalize


class ReconciliationTests(unittest.TestCase):
    mapping = {
        'invoice_number': '1: Invoice Number', 'counterparty': '2: Customer',
        'invoice_amount': '3: Invoice Value', 'gross_amount': '4: Gross Value',
        'reported_paid': '5: Paid So Far', 'reported_outstanding': '6: Open Amount',
    }
    headers = 'Invoice Number,Customer,Invoice Value,Gross Value,Paid So Far,Open Amount\n'

    def ingest(self, db, rows, **kwargs):
        return import_excel(db, (self.headers + rows).encode(), 'test.csv', 'CSV', 1,
                            self.mapping, 'invoice', 'INR', 'receivable', **kwargs)

    def read(self, db, batch_id, row_number=2):
        row = db.execute('SELECT * FROM record WHERE batch_id=? AND row_number=?',
                         (batch_id, row_number)).fetchone()
        return row, json.loads(row['normalized'])

    def codes(self, record):
        return {item.get('code') for item in record['diagnostics']}

    def test_mapping_preserves_distinct_totals(self):
        mapped, _ = suggest_mapping(self.headers.strip().split(','), [], 'invoice')
        self.assertEqual(mapped, self.mapping)
        standalone, _ = suggest_mapping(['Gross Amount'], [], 'invoice')
        self.assertEqual(standalone, {'invoice_amount': '1: Gross Amount'})

    def test_table_basis_stays_fixed_for_exception_and_missing_gross(self):
        rows = ''.join(f'{i},Acme,{i * 100},{i * 120},30,{i * 120 - 30}\n' for i in range(1, 10))
        rows += '10,Acme,1000,1200,50,950\n11,Acme,1100,,50,1050\n'
        with closing(connect(':memory:')) as db:
            batch = self.ingest(db, rows)
            config = json.loads(db.execute('SELECT configuration FROM batch WHERE id=?', (batch,)).fetchone()[0])
            self.assertEqual(config['reconciliation_policy']['evidence']['exclusive_matches'],
                             {'gross_amount': 9, 'invoice_amount': 1})
            self.assertEqual(config['reconciliation_policy']['recommendation']['field'], 'gross_amount')
            self.assertEqual(config['reconciliation_policy']['state'], 'ambiguous')
            _, record = self.read(db, batch)
            self.assertEqual(record['invoice_amount'], '100.00')
            self.assertIsNone(record['reconciliation_basis']['field'])
            self.assertIn('basis_unresolved', self.codes(record))
            with self.assertRaisesRegex(ValueError, 'already imported with different settings'):
                self.ingest(db, rows, reconciliation_field='gross_amount')
        # A separate ledger models choosing the basis at initial import.
        with closing(connect(':memory:')) as db:
            batch = self.ingest(db, rows, reconciliation_field='gross_amount')
            _, record = self.read(db, batch)
            self.assertEqual(record['reconciliation_basis']['field'], 'gross_amount')
            self.assertEqual(record['reconciliation_basis']['source_column'], '4: Gross Value')
            self.assertEqual(record['reconciliation_basis']['value'], '120.00')
            self.assertNotIn('reconciliation_mismatch', self.codes(record))
            _, exception = self.read(db, batch, 11)
            self.assertIn('reconciliation_mismatch', self.codes(exception))
            missing_row, missing = self.read(db, batch, 12)
            self.assertFalse(missing_row['accepted'])
            self.assertIn('basis_unavailable', self.codes(missing))
            self.assertNotIn('reconciliation_mismatch', self.codes(missing))
            correct_record(db, missing_row['id'], {'gross_amount': '1100'})
            fixed_row, fixed = self.read(db, batch, 12)
            self.assertTrue(fixed_row['accepted'])
            self.assertEqual(fixed['reconciliation_basis']['field'], 'gross_amount')
            self.assertEqual(fixed['provenance']['gross_amount']['status'], 'corrected')

    def test_mixed_evidence_needs_confirmation(self):
        rows = '1,Acme,100,120,40,80\n2,Acme,200,240,60,140\n3,Acme,300,360,0,360\n'
        with closing(connect(':memory:')) as db:
            batch = self.ingest(db, rows)
            row, record = self.read(db, batch)
            self.assertEqual(record['reconciliation_basis']['state'], 'ambiguous')
            self.assertEqual(self.codes(record) - {None}, {'basis_unresolved'})
            correct_record(db, row['id'], {}, reconciliation_field='gross_amount')
            _, confirmed = self.read(db, batch)
            self.assertEqual(confirmed['reconciliation_basis']['method'], 'human-confirmed')
            self.assertNotIn('basis_unresolved', self.codes(confirmed))
            event = db.execute('SELECT event FROM audit WHERE event LIKE ?',
                               ('%reconciliation_basis%',)).fetchone()[0]
            self.assertEqual(json.loads(event)['reconciliation_basis']['field'], 'gross_amount')
            correct_record(db, row['id'], {'gross_amount': '121'})
            _, corrected = self.read(db, batch)
            self.assertEqual(corrected['reconciliation_basis']['method'], 'human-confirmed')
            self.assertEqual(corrected['reconciliation_basis']['value'], '121.00')
            self.assertEqual(corrected['provenance']['gross_amount']['original_value'], '120')
            self.assertIn('reconciliation_mismatch', self.codes(corrected))
            self.assertEqual(self.read(db, batch, 3)[1]['reconciliation_basis']['state'], 'ambiguous')

    def test_recommendation_can_be_rejected_and_unbalanced_rows_are_checked(self):
        rows = ''.join(f'{i},Acme,{i * 100},{i * 120},30,{i * 120 - 30}\n' for i in range(1, 10))
        rows += '10,Acme,1000,1200,50,800\n'
        with closing(connect(':memory:')) as db:
            batch = self.ingest(db, rows, reconciliation_field='invoice_amount')
            config = json.loads(db.execute('SELECT configuration FROM batch WHERE id=?', (batch,)).fetchone()[0])
            policy = config['reconciliation_policy']
            self.assertEqual(policy['recommendation']['field'], 'gross_amount')
            self.assertEqual(policy['field'], 'invoice_amount')
            row, record = self.read(db, batch, 11)
            self.assertIn('reconciliation_mismatch', self.codes(record))
            self.assertEqual(record['reconciliation_basis']['scope'], 'batch')
            self.assertTrue(record['reconciliation_basis']['decided_at'])
            correct_record(db, row['id'], {}, reconciliation_field='gross_amount')
            correct_record(db, row['id'], {'reported_paid': '60'})
            basis = self.read(db, batch, 11)[1]['reconciliation_basis']
            self.assertEqual((basis['field'], basis['scope']), ('gross_amount', 'record'))
            self.assertTrue(basis['decided_at'])
            self.assertEqual(self.ingest(db, rows, reconciliation_field='invoice_amount'), batch)
            self.assertEqual(self.read(db, batch, 11)[1]['reconciliation_basis'], basis)

    def test_equal_totals_and_neither_matching_remain_unresolved(self):
        for rows in ('1,Acme,100,100,40,60\n',
                     '1,Acme,100,120,40,50\n2,Acme,200,240,40,50\n3,Acme,300,360,40,50\n'):
            with self.subTest(rows=rows), closing(connect(':memory:')) as db:
                batch = self.ingest(db, rows)
                record = self.read(db, batch)[1]
                self.assertEqual(record['reconciliation_basis']['state'], 'ambiguous')
                self.assertIn('basis_unresolved', self.codes(record))
                self.assertNotIn('reconciliation_mismatch', self.codes(record))

    def test_strong_combined_evidence_selects_and_keeps_mismatches(self):
        rows = ''.join(f'{i},Acme,{i * 100},{i * 120},30,{i * 120 - 30}\n' for i in range(1, 22))
        rows += '22,Acme,2200,2640,50,2150\n23,Acme,2300,2760,50,2500\n'
        with closing(connect(':memory:')) as db:
            batch = self.ingest(db, rows)
            row, record = self.read(db, batch, 24)
            basis = record['reconciliation_basis']
            self.assertEqual((basis['field'], basis['method'], basis['confidence']),
                             ('gross_amount', 'statistically-inferred', 'strong'))
            self.assertEqual(basis['recommendation']['supporting_observations'], 21)
            self.assertEqual(basis['evidence']['neither_count'], 1)
            self.assertIn('reconciliation_mismatch', self.codes(record))
            correct_record(db, row['id'], {'reported_paid': '60'})
            self.assertEqual(self.read(db, batch, 24)[1]['reconciliation_basis']['method'], 'statistically-inferred')
            self.assertEqual(self.ingest(db, rows), batch)

    def test_strong_numbers_with_inconsistent_semantics_need_confirmation(self):
        rows = ''.join(f'{i},Acme,{i * 100},{i * 120},30,{i * 120 - 30}\n' for i in range(1, 24))
        mapping = {**self.mapping, 'gross_amount': '4: Forecast Gross Value'}
        content = (self.headers.replace('Gross Value', 'Forecast Gross Value') + rows).encode()
        with closing(connect(':memory:')) as db:
            batch = import_excel(db, content, 'test.csv', 'CSV', 1, mapping, 'invoice', 'INR', 'receivable')
            basis = self.read(db, batch)[1]['reconciliation_basis']
            self.assertEqual(basis['state'], 'ambiguous')
            self.assertEqual(basis['recommendation']['field'], 'gross_amount')

    def test_mixed_document_types_prevent_automatic_selection(self):
        rows = ''.join(f'{i},Acme,{i * 100},{i * 120},30,{i * 120 - 30},Invoice\n' for i in range(1, 24))
        rows += '24,Acme,2400,2880,30,2850,Credit Note\n'
        mapping = {**self.mapping, 'document_type': '7: Type'}
        content = (self.headers.strip() + ',Type\n' + rows).encode()
        with closing(connect(':memory:')) as db:
            batch = import_excel(db, content, 'test.csv', 'CSV', 1, mapping, 'invoice', 'INR', 'receivable')
            basis = self.read(db, batch)[1]['reconciliation_basis']
            self.assertEqual(basis['state'], 'ambiguous')
            self.assertTrue(basis['evidence']['inconsistent_structure'])

    def test_batch_confirmation_is_persisted_and_idempotent(self):
        with closing(connect(':memory:')) as db:
            rows = '1,Acme,100,120,40,80\n'
            batch = self.ingest(db, rows, reconciliation_field='gross_amount')
            self.assertEqual(self.ingest(db, rows, reconciliation_field='gross_amount'), batch)
            with self.assertRaisesRegex(ValueError, 'mapped invoice total'):
                self.ingest(db, rows, reconciliation_field='reported_paid')
            row, record = self.read(db, batch)
            self.assertEqual(record['reconciliation_basis']['method'], 'human-confirmed')
            exported = json.loads(export_batch(db, batch))
            config = exported['persisted_representation']['batch']['configuration']
            self.assertEqual(config['reconciliation_policy']['field'], 'gross_amount')
            correct_record(db, row['id'], {'reported_outstanding': '80.01'})
            self.assertNotIn('reconciliation_mismatch', self.codes(self.read(db, batch)[1]))

    def test_explicit_subtotal_and_credit_note_use_different_policies(self):
        mapping = {**self.mapping, 'subtotal': '7: Payable Subtotal',
                   'credit_adjusted_amount': '8: Amount After Credits', 'document_type': '9: Type'}
        raw = dict(zip(mapping.values(), ('1', 'Acme', 100, 120, 30, 60, 90, 70, 'Invoice')))
        result = normalize(raw, mapping, 'invoice', 'INR', 'receivable')[0]
        self.assertEqual(result['reconciliation_basis']['field'], 'subtotal')
        self.assertNotIn('reconciliation_mismatch', self.codes(result))
        raw.update({'9: Type': 'Credit Note', '6: Open Amount': 40})
        credit = normalize(raw, mapping, 'invoice', 'INR', 'receivable')[0]
        self.assertEqual(credit['reconciliation_basis']['field'], 'credit_adjusted_amount')
        self.assertNotIn('reconciliation_mismatch', self.codes(credit))

    def test_zero_markers_are_contextual_and_keep_provenance(self):
        for marker in ('NIL', ' nil ', 'ZERO', '0'):
            with self.subTest(marker=marker), closing(connect(':memory:')) as db:
                batch = self.ingest(db, f'{marker},Acme,100,120,{marker},120\n',
                                    reconciliation_field='gross_amount')
                row, record = self.read(db, batch)
                self.assertTrue(row['accepted'])
                self.assertEqual(Decimal(record['reported_paid']), 0)
                self.assertEqual(record['provenance']['reported_paid']['original_value'], marker)
                self.assertEqual(record['invoice_number'], marker.strip())
                if marker != '0':
                    self.assertTrue(any(item['severity'] == 'informational' and 'zero marker' in item['message']
                                        for item in record['diagnostics']))
        with closing(connect(':memory:')) as db:
            batch = self.ingest(db, '1,Acme,NIL,120,0,120\n', reconciliation_field='gross_amount')
            row, _ = self.read(db, batch)
            self.assertFalse(row['accepted'])

    def test_review_and_confirm_basis_in_app(self):
        from streamlit.testing.v1 import AppTest

        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'ledger.sqlite'
            with closing(connect(database)) as db:
                batch = self.ingest(db, '1,Acme,100,120,40,80\n')

            upload = io.BytesIO((self.headers + '2,Acme,125,150,50,100\n').encode())
            upload.name = 'review.csv'
            analysis = {'kind': 'invoice', 'invoice_direction': 'receivable', 'mapping': self.mapping,
                        'notes': {}, 'extras': {}, 'requires_confirmation': False}
            with (patch('ledger.connect', side_effect=lambda: connect(database)),
                  patch('server_config.groq_config', return_value=('test-key', 'test-model')),
                  patch('ai_mapping.detect_columns', return_value=analysis),
                  patch('streamlit.file_uploader', return_value=upload)):
                app = AppTest.from_file(str(Path(__file__).with_name('app.py'))).run()
                self.assertFalse(app.exception)
                self.assertTrue(any('Multiple mapped totals' in item.value for item in app.warning))
                app.selectbox(key='selected_import').set_value(batch).run()
                choice = next(item for item in app.selectbox if item.label == 'Confirm reconciliation basis for this row')
                choice.set_value('gross_amount')
                next(item for item in app.button if item.label == 'Save reconciliation basis').click().run()
                self.assertFalse(app.exception)
            with closing(connect(database)) as db:
                basis = self.read(db, batch)[1]['reconciliation_basis']
                self.assertEqual((basis['method'], basis['field']), ('human-confirmed', 'gross_amount'))

    def test_resolved_import_hides_basis_selector(self):
        from streamlit.testing.v1 import AppTest

        rows = ''.join(f'{i},Acme,{i * 100},{i * 120},30,{i * 120 - 30}\n'
                       for i in range(1, 24))
        upload = io.BytesIO((self.headers + rows).encode())
        upload.name = 'resolved.csv'
        analysis = {'kind': 'invoice', 'invoice_direction': 'receivable', 'mapping': self.mapping,
                    'notes': {}, 'extras': {}, 'requires_confirmation': False}
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'ledger.sqlite'
            with (patch('ledger.connect', side_effect=lambda: connect(database)),
                  patch('server_config.groq_config', return_value=('test-key', 'test-model')),
                  patch('ai_mapping.detect_columns', return_value=analysis),
                  patch('streamlit.file_uploader', return_value=upload)):
                app = AppTest.from_file(str(Path(__file__).with_name('app.py'))).run()
                self.assertFalse(app.exception)
                labels = [item.label for item in app.selectbox]
                self.assertNotIn('Confirm reconciliation basis for this import', labels)
                self.assertTrue(any('Statistically inferred' in item.value for item in app.caption))

    def test_resolved_record_hides_basis_selector(self):
        from streamlit.testing.v1 import AppTest

        rows = ''.join(f'{i},Acme,{i * 100},{i * 120},30,{i * 120 - 30}\n'
                       for i in range(1, 24))
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'ledger.sqlite'
            with closing(connect(database)) as db:
                batch = self.ingest(db, rows)
            with patch('ledger.connect', side_effect=lambda: connect(database)):
                app = AppTest.from_file(str(Path(__file__).with_name('app.py'))).run()
                app.selectbox(key='selected_import').set_value(batch).run()
                self.assertFalse(app.exception)
                self.assertNotIn('Confirm reconciliation basis for this row',
                                 [item.label for item in app.selectbox])


if __name__ == '__main__':
    unittest.main()
