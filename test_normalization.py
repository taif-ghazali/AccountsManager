import io
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook

from ledger import connect, import_excel, normalize
from normalization import date_order_evidence, money, parse_date


class NormalizationTests(unittest.TestCase):
    def test_bank_reference_supplies_identifier_without_changing_validation(self):
        mapping = {'transaction_date': 'date', 'signed_amount': 'amount',
                   'transaction_id': 'id', 'reference': 'ref'}
        raw = {'date': '2026-08-04', 'amount': '10', 'id': '', 'ref': ' N202611000000 '}
        record, errors, warnings = normalize(raw, mapping, 'bank', 'INR', 'bank')
        self.assertEqual(record['transaction_id'], 'N202611000000')
        self.assertEqual(record['reference'], 'N202611000000')
        self.assertEqual(record['provenance']['transaction_id']['sources'], ['reference'])
        self.assertEqual(record['provenance']['reference']['original_value'], raw['ref'])
        self.assertFalse(errors)
        self.assertTrue(any(d.get('code') == 'missing_metadata' for d in record['diagnostics']))
        raw['id'] = 'BANK-ID'
        self.assertEqual(normalize(raw, mapping, 'bank', 'INR', 'bank')[0]['transaction_id'], 'BANK-ID')
        raw['id'] = ''
        for marker in ('', 'N/A', 'none', '--'):
            raw['ref'] = marker
            self.assertIsNone(normalize(raw, mapping, 'bank', 'INR', 'bank')[0]['transaction_id'])
        invoice = normalize({'ref': 'REF', 'amount': '10'},
                            {'reference': 'ref', 'invoice_amount': 'amount'},
                            'invoice', 'INR', 'receivable')[0]
        self.assertNotIn('transaction_id', invoice)

    def test_bank_direction_and_precision_for_each_amount_representation(self):
        amount = '123456789012345678901234567890.01'
        examples = [
            ({'signed_amount': '-' + amount}, '-' + amount, 'outflow'),
            ({'credit': amount, 'debit': '0.000'}, amount + '0', 'inflow'),
            ({'unsigned_amount': amount, 'transaction_type': 'DR'}, '-' + amount, 'outflow'),
            ({'signed_amount': '0'}, '0.00', None),
            ({}, None, None),
        ]
        for values, signed, direction in examples:
            with self.subTest(values=values):
                raw = {'transaction_date': '2026-10-01', **values}
                record, _, _ = normalize(raw, {field: field for field in raw}, 'bank', 'GBP', 'bank')
                self.assertEqual(record['signed_amount'], signed)
                self.assertEqual(record['transaction_direction'], direction)
                if direction is not None:
                    self.assertEqual(record['provenance']['transaction_direction']['sources'], ['signed_amount'])

    def test_minimal_invoice_is_quiet_and_unknown_balances_are_null(self):
        record, errors, warnings = normalize({'name': 'Acme', 'amt': '500'}, {'counterparty': 'name', 'invoice_amount': 'amt'}, 'invoice', 'GBP', 'receivable')
        self.assertEqual((errors, warnings), ([], []))
        self.assertIsNone(record['reported_paid'])
        self.assertIsNone(record['reported_outstanding'])
        self.assertIsNone(record['invoice_date'])
        self.assertEqual(record['availability']['invoice_date'], 'unavailable')
        self.assertTrue(all(d['severity'] == 'informational' for d in record['diagnostics']))

    def test_rich_record_notes_and_provenance(self):
        raw = {'id': 'A', 'amt': '£1,200.50', 'tax': '200.50', 'note': 'Pays under trading name', 'desc': 'October maintenance', 'due': '31/10/2026', 'ccy': '£', 'po': 'PO-9'}
        mapping = {'invoice_number': 'id', 'invoice_amount': 'amt', 'tax_amount': 'tax', 'notes': 'note', 'description': 'desc', 'due_date': 'due', 'currency': 'ccy', 'purchase_order': 'po'}
        record, errors, warnings = normalize(raw, mapping, 'invoice', None, 'receivable')
        self.assertEqual((errors, warnings), ([], []))
        self.assertEqual(record['currency'], 'GBP')
        self.assertEqual(record['invoice_amount'], '1200.50')
        self.assertEqual(record['due_date'], '2026-10-31')
        self.assertEqual(record['notes'], raw['note'])
        self.assertEqual(record['description'], raw['desc'])
        self.assertEqual(record['provenance']['invoice_amount']['original_value'], '£1,200.50')

    def test_invalid_optional_date_is_preserved_without_blocking(self):
        record, errors, _ = normalize({'id': 'A', 'amt': 10, 'due': '03/04/2026'}, {'invoice_number': 'id', 'invoice_amount': 'amt', 'due_date': 'due'}, 'invoice', 'GBP', 'receivable')
        self.assertFalse(errors)
        self.assertIsNone(record['due_date'])
        self.assertEqual(record['provenance']['due_date']['status'], 'invalid')
        self.assertTrue(any(d['severity'] == 'non-critical' for d in record['diagnostics']))

    def test_critical_amount_date_and_currency(self):
        _, errors, _ = normalize({'id': 'A', 'amt': 'USD 500', 'ccy': 'GBP'},
                                 {'invoice_number': 'id', 'invoice_amount': 'amt', 'currency': 'ccy'},
                                 'invoice', 'GBP', 'receivable')
        self.assertTrue(any('conflicts' in e for e in errors))
        _, errors, _ = normalize({'amt': 'broken', 'date': '03/04/2026'}, {'signed_amount': 'amt', 'transaction_date': 'date'}, 'bank', 'GBP', 'bank')
        self.assertEqual(len(errors), 2)

    def test_money_formats(self):
        self.assertEqual(money('50,000'), '50000.00')
        self.assertEqual(money('1,00,000'), '100000.00')
        self.assertEqual(money('EUR 1.234,56'), '1234.56')
        self.assertEqual(money('(£25.50)'), '-25.50')
        self.assertEqual(money('₹1,25,000.50'), '125000.50')
        self.assertEqual(money('- INR 79,019.00'), '-79019.00')
        self.assertEqual(money('1 234,5678'), '1234.5678')
        with self.assertRaises(ValueError):
            money('12,34,5')
        for malformed in ('1 2', '1₹2', '', '1E99999999', '12,34,567.5.0'):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                money(malformed)

    def test_dates_respect_excel_values_and_require_evidence_for_numeric_ambiguity(self):
        for value in ('05 Aug 2026', '05-Aug-2026', '2026-08-05', datetime(2026, 8, 5, 12)):
            self.assertEqual(parse_date(value), '2026-08-05')
        for value in ('05/08/2026', '05-08-2026', '05.08.2026'):
            self.assertEqual(parse_date(value, 'day_first'), '2026-08-05')
            with self.assertRaises(ValueError):
                parse_date(value)
        self.assertEqual(parse_date('08/25/2026', 'day_first'), '2026-08-25')
        with self.assertRaises(ValueError):
            parse_date('31/02/2026', 'day_first')

    def test_date_resolution_uses_explicit_column_evidence(self):
        self.assertEqual(date_order_evidence('14/10/2026'), 'day_first')
        self.assertIsNone(date_order_evidence('03/04/2026'))
        record, errors, _ = normalize({'date': '03/04/2026', 'amt': '50'},
            {'transaction_date': 'date', 'signed_amount': 'amt'}, 'bank', 'GBP', 'bank',
            date_orders={'transaction_date': 'day_first'})
        self.assertEqual(record['transaction_date'], '2026-04-03')
        self.assertFalse(errors)
        self.assertIn('basis', record['provenance']['transaction_date'])

    def test_import_preserves_extras_and_only_isolates_bad_row(self):
        book = Workbook()
        sheet = book.active
        sheet.append(['Customer', 'Gross', 'Internal Note', 'Custom metadata'])
        sheet.append(['Acme', 500, 'Use trading name', 'blue'])
        sheet.append(['Acme', 500, 'Use trading name', 'blue'])
        sheet.append(['Beta', 'broken', None, 'retain me'])
        content = io.BytesIO()
        book.save(content)
        with tempfile.TemporaryDirectory() as directory:
            db = connect(Path(directory) / 'test.sqlite')
            try:
                import_excel(db, content.getvalue(), 'input.xlsx', 'Sheet', 1,
                             {'counterparty': '1: Customer', 'invoice_amount': '2: Gross', 'notes': '3: Internal Note'}, 'invoice', 'GBP', 'receivable')
                rows = db.execute('SELECT * FROM record ORDER BY row_number').fetchall()
                self.assertEqual([r['accepted'] for r in rows], [1, 1, 0])
                first = json.loads(rows[0]['normalized'])
                self.assertIsNone(first['reported_paid'])
                self.assertEqual(first['extra_fields']['4: Custom metadata']['value'], 'blue')
                self.assertEqual(first['source']['row'], 2)
                self.assertEqual(json.loads(rows[0]['issues'])['warnings'], [])
                self.assertTrue(any('duplicate' in d['message'] for d in json.loads(rows[1]['issues'])['diagnostics']))
                self.assertEqual(json.loads(rows[2]['original'])['4: Custom metadata'], 'retain me')
            finally:
                db.close()

class AutomaticDateTests(unittest.TestCase):
    def test_two_digit_year_and_timestamps(self):
        for value in ('11-08-26', '11/08/2026 14:30:59', '11.08.26 14:30'):
            self.assertEqual(parse_date(value, 'day_first'), '2026-08-11')
        self.assertEqual(date_order_evidence('25-08-26'), 'day_first')
        self.assertEqual(parse_date('2026-08-11T23:30:00+05:30'), '2026-08-11')
        with self.assertRaises(ValueError):
            parse_date('11/08/2026 25:30', 'day_first')
        with self.assertRaises(ValueError):
            parse_date('11-08-26')

    def test_serial_dates_respect_workbook_epoch(self):
        from openpyxl.utils.datetime import WINDOWS_EPOCH, MAC_EPOCH, to_excel
        expected = datetime(2026, 8, 11, 12)
        for epoch in (WINDOWS_EPOCH, MAC_EPOCH):
            self.assertEqual(parse_date(to_excel(expected, epoch), excel_epoch=epoch), '2026-08-11')
        with self.assertRaises(ValueError):
            parse_date(60, excel_epoch=WINDOWS_EPOCH)
        with self.assertRaises(ValueError):
            parse_date(46000)

    def test_late_evidence_resolves_entire_column(self):
        from ledger import inspect_table_dates
        book = Workbook()
        sheet = book.active
        sheet.append(['Date'])
        for _ in range(30):
            sheet.append(['11-08-26'])
        sheet.append(['25-08-26'])
        _, evidence = inspect_table_dates(sheet, 1, {'invoice_date': '1: Date'})
        self.assertEqual(evidence['invoice_date']['inferred'], 'day_first')
        self.assertEqual(evidence['invoice_date']['invalid'], 0)

class ConsistentAmountTests(unittest.TestCase):
    def test_numeric_and_text_amounts_share_scale(self):
        from decimal import Decimal
        for value in (157378, 157378.0, '157378', '157378.0', '157,378.00'):
            self.assertEqual(money(value), '157378.00')
        for value in ('123456789012345678901234567890.0010', '-0.0001'):
            self.assertEqual(Decimal(money(value)), Decimal(value))
            self.assertEqual(money(value), value)
