import io
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook

from batch_export import export_batch
from ledger import connect, import_excel


class ExportTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'test.sqlite'
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        content = b'ID,Amount,Extra\nA,123456789012345678901.0010,\nA,123456789012345678901.0010,\nB,broken,keep\n\n'
        self.batch = import_excel(self.db, content, 'input.csv', 'CSV', 1,
                                  {'invoice_number': '1: ID', 'invoice_amount': '2: Amount'},
                                  'invoice', 'GBP', 'receivable',
                                  analysis={'mapping': {'invoice_number': '1: ID'}, 'api_key': 'never-export-this'})

    def test_export_precision_nulls_originals_duplicates_and_no_mutation(self):
        before = list(self.db.iterdump())
        data = export_batch(self.db, self.batch)
        document = json.loads(data)
        self.assertNotIn(b'never-export-this', data)
        self.assertEqual(list(self.db.iterdump()), before)
        source = document['original_source']
        self.assertEqual(source['filename'], 'input.csv')
        self.assertEqual(source['rows'][0]['cells']['3: Extra'], '')
        rows = document['normalized_representation']['records']
        self.assertEqual(rows[0]['values']['invoice_amount'], '123456789012345678901.0010')
        self.assertIsNone(rows[0]['values']['reported_paid'])
        self.assertTrue(any('duplicate' in item['message'] for item in rows[1]['validation']['diagnostics']))
        self.assertFalse(rows[2]['accepted'])
        self.assertEqual(rows[3]['values'], {})
        persisted = document['persisted_representation']
        actual = self.db.execute('SELECT * FROM record WHERE batch_id=? ORDER BY row_number', (self.batch,)).fetchall()
        self.assertEqual(persisted['records'], [dict(row) for row in actual])
        self.assertEqual(len(persisted['audit']), 1)
        self.assertEqual(persisted['allocations'], [])
        self.assertNotIn('original', persisted['batch'])

    def test_reopened_database_and_workspace_isolation(self):
        other = connect(self.path)
        try:
            self.assertEqual(export_batch(other, self.batch), export_batch(self.db, self.batch))
            with self.assertRaises(ValueError):
                export_batch(other, self.batch, 'other-workspace')
            with self.assertRaises(ValueError):
                export_batch(other, 'missing')
            self.assertFalse(other.in_transaction)
        finally:
            other.close()

    def test_export_inference_context_and_original_workbook(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'Invoices'
        sheet.append(['ID', 'Invoice Total (₹)', 'Date', 'Location', 'Branch Location', 'Custom'])
        sheet.append(['A', '₹1,25,000.50', '21/08/2026', 'Hyderabad', 'South', 'retain me'])
        sheet.append(['B', 390, '05/08/2026', 'Pune', None, None])
        sheet.append(['C', 55, datetime(2026, 8, 8), None, 'West', None])
        output = io.BytesIO()
        workbook.save(output)
        content = output.getvalue()
        mapping = {'invoice_number': '1: ID', 'invoice_amount': '2: Invoice Total (₹)', 'invoice_date': '3: Date',
                   'location': '4: Location', 'branch': '5: Branch Location'}
        analysis = {'extras': {'6: Custom': 'Test metadata'}, 'date_hints': {}}
        batch = import_excel(self.db, content, 'invoices.xlsx', 'Invoices', 1, mapping, 'invoice',
                             None, 'receivable', analysis=analysis)
        self.assertEqual(self.db.execute('SELECT original FROM batch WHERE id=?', (batch,)).fetchone()[0],
                         content)
        export = json.loads(export_batch(self.db, batch))
        config = export['persisted_representation']['batch']['configuration']
        self.assertEqual(config['currency_evidence']['inferred'], 'INR')
        self.assertEqual(config['date_orders'], {'invoice_date': 'day_first'})
        self.assertEqual(config['analysis']['date_hints'], {})
        source = export['original_source']['rows']
        self.assertEqual(source[1]['row_number'], 3)
        self.assertEqual(source[1]['cells']['3: Date'], '05/08/2026')
        records = export['normalized_representation']['records']
        self.assertTrue(all(record['accepted'] for record in records))
        a, b, c = (record['values'] for record in records)
        self.assertEqual(a['invoice_amount'], '125000.50')
        self.assertEqual(a['provenance']['invoice_amount']['original_value'], '₹1,25,000.50')
        self.assertEqual((a['location'], a['branch'], a['place_of_supply']), ('Hyderabad', 'South', None))
        self.assertEqual(a['extra_fields']['6: Custom'], {'value': 'retain me', 'meaning': 'Test metadata'})
        self.assertEqual((b['invoice_date'], b['currency'], b['branch']), ('2026-08-05', 'INR', None))
        self.assertEqual(c['invoice_date'], '2026-08-08')

    def test_actual_allocation_relationship(self):
        bank = import_excel(self.db, b'Date,Amount\n2026-11-01,12.50', 'bank.csv', 'CSV', 1,
                            {'transaction_date': '1: Date', 'signed_amount': '2: Amount'},
                            'bank', 'GBP', 'bank')
        invoice_id = self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (self.batch,)).fetchone()[0]
        bank_id = self.db.execute('SELECT id FROM record WHERE batch_id=?', (bank,)).fetchone()[0]
        self.db.execute('INSERT INTO allocation VALUES (?,?,?,?,?,?,?)',
                        ('allocation-test', 'local', invoice_id, bank_id, '12.50', 'GBP', 'proposed'))
        self.db.commit()
        result = json.loads(export_batch(self.db, self.batch))
        allocation = result['persisted_representation']['allocations'][0]
        self.assertEqual(allocation['bank_record_id'], bank_id)
        self.assertEqual(allocation['invoice_record_id'], invoice_id)
        self.assertEqual(allocation['amount_decimal'], '12.50')
