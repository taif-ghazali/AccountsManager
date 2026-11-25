import io
import json
import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook

from ledger import connect, import_excel
from allocation_balances import balances
from normalization import normalize


class ImportTests(unittest.TestCase):
    def test_bank_payer_and_narration_survive_import_and_allocation_balances(self):
        book = Workbook()
        sheet = book.active
        sheet.append(['transaction_id', 'transaction_date', 'payer_name', 'bank_description', 'credit_amount', 'currency'])
        parties = ['Apex Industrial Supplies', 'BluePeak Components', 'Apex Industrial Supplies',
                   'Apex Industrial Supplies', 'Cedar Systems', 'BluePeak Components',
                   'Apex Industrial Supplies', 'BluePeak Components']
        narrations = ['NEFT/APEX/INV-2401/ADV1', 'NEFT/BLUEPEAK/INV-2403/PART1',
                      'NEFT/APEX/INV-2401/PART2', 'NEFT/APEX/INV-2402/PART1',
                      'RTGS/CEDAR/INV-2404', 'NEFT/BLUEPEAK/INV-2403/PART2',
                      'NEFT/APEX/INV-2401/FINAL', 'NEFT/BLUEPEAK/INV-2406/PART1']
        for index, (party, narration) in enumerate(zip(parties, narrations)):
            sheet.append([f'TXN-{8001 + index}', '2026-11-05', party, narration, 40000, 'INR'])
        output = io.BytesIO()
        book.save(output)
        db = connect(':memory:')
        self.addCleanup(db.close)
        mapping = {'transaction_id': '1: transaction_id', 'transaction_date': '2: transaction_date',
                   'payer_name': '3: payer_name', 'description': '4: bank_description',
                   'credit': '5: credit_amount', 'currency': '6: currency'}
        batch = import_excel(db, output.getvalue(), 'bank.xlsx', 'Sheet', 1, mapping, 'bank', 'INR', None)
        rows = db.execute('SELECT normalized, accepted FROM record WHERE batch_id=? ORDER BY row_number', (batch,)).fetchall()
        self.assertEqual(len(rows), 8)
        for row, party, narration in zip(rows, parties, narrations):
            record = json.loads(row['normalized'])
            self.assertTrue(row['accepted'])
            self.assertEqual((record['counterparty'], record['narration']), (party, narration))
            self.assertEqual((record['payer_name'], record['description']), (party, narration))
        self.assertEqual([item['counterparty'] for item in balances(db, batch)], parties)

    def test_explicit_bank_counterparty_takes_precedence_and_invoice_is_unchanged(self):
        raw = {'party': 'Structured party', 'payer': 'Payer', 'desc': 'Narrative', 'amount': '10', 'date': '2026-01-01'}
        mapping = {'counterparty': 'party', 'payer_name': 'payer', 'description': 'desc',
                   'signed_amount': 'amount', 'transaction_date': 'date'}
        bank, _, _ = normalize(raw, mapping, 'bank', 'INR', None)
        self.assertEqual((bank['counterparty'], bank['payer_name'], bank['narration']), ('Structured party', 'Payer', 'Narrative'))
        invoice, _, _ = normalize(raw, {'counterparty': 'party', 'payer_name': 'payer', 'invoice_amount': 'amount'}, 'invoice', 'INR', 'receivable')
        self.assertEqual(invoice['counterparty'], 'Structured party')
        self.assertNotIn('narration', invoice)

    def test_traceability_rejection_precision_and_retry(self):
        book = Workbook()
        sheet = book.active
        sheet.append(['Number', 'Amount', 'Extra'])
        sheet.append(['A', '123456789012345.67', 'keep this'])
        sheet.append(['B', 'broken', 'also keep'])
        output = io.BytesIO()
        book.save(output)
        with tempfile.TemporaryDirectory() as directory:
            db = connect(Path(directory) / 'test.sqlite')
            args = (db, output.getvalue(), 'input.xlsx', 'Sheet', 1, {'invoice_number': '1: Number', 'invoice_amount': '2: Amount'}, 'invoice', 'INR', 'receivable')
            batch = import_excel(*args)
            self.assertEqual(import_excel(*args), batch)
            rows = db.execute('SELECT * FROM record ORDER BY row_number').fetchall()
            self.assertEqual(len(rows), 2)
            normalized = json.loads(rows[0]['normalized'])
            self.assertEqual(normalized['invoice_amount'], '123456789012345.67')
            self.assertEqual(normalized['direction'], 'receivable')
            self.assertEqual(normalized['provenance']['direction']['source'], 'import direction')
            self.assertEqual(normalized['provenance']['invoice_amount']['original_value'], '123456789012345.67')
            self.assertEqual(normalized['source']['row'], 2)
            self.assertEqual(normalized['source']['batch_id'], batch)
            self.assertEqual(json.loads(rows[0]['original'])['3: Extra'], 'keep this')
            self.assertEqual(rows[1]['accepted'], 0)
            self.assertEqual(db.execute('SELECT original FROM batch').fetchone()[0], output.getvalue())
            self.assertEqual(db.execute('SELECT count(*) FROM audit').fetchone()[0], 1)
            configuration = json.loads(db.execute('SELECT configuration FROM batch').fetchone()[0])
            self.assertEqual(configuration['direction'], 'receivable')
            bad_mapping = {'counterparty': '1: Number', 'invoice_number': '1: Number'}
            with self.assertRaisesRegex(ValueError, 'only be assigned to one'):
                import_excel(*args[:5], bad_mapping, *args[6:])
            self.assertEqual(db.execute('SELECT count(*) FROM batch').fetchone()[0], 1)
            db.close()


if __name__ == '__main__':
    unittest.main()
