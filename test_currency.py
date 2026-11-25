import io
import unittest
from openpyxl import Workbook

from currency_detection import inspect_currency
from ledger import normalize


class CurrencyTests(unittest.TestCase):
    def inspect(self, values):
        book = Workbook()
        book.active.append(['Invoice', 'Currency'])
        for index, value in enumerate(values):
            book.active.append([f'INV-{index}', value])
        output = io.BytesIO()
        book.save(output)
        return inspect_currency(output.getvalue(), 'Sheet', 1, '2: Currency')

    def test_consistent_gbp(self):
        result = self.inspect(['GBP', ' gbp ', 'GBP'])
        self.assertTrue(result['certain'])
        self.assertEqual(result['preferred'], 'GBP')

    def test_discrepancy_beyond_preview(self):
        result = self.inspect(['GBP'] * 25 + ['USD', None, '?'])
        self.assertFalse(result['certain'])
        self.assertEqual(result['preferred'], 'GBP')
        self.assertEqual(result['missing'], 1)
        self.assertEqual(result['invalid'], 1)

    def test_no_guess_for_tie_or_missing(self):
        self.assertIsNone(self.inspect(['GBP', 'USD'])['preferred'])
        self.assertIsNone(self.inspect([None])['preferred'])

    def test_fallback_preserves_explicit_currency(self):
        mapping = {'invoice_number': 'id', 'invoice_amount': 'total', 'currency': 'ccy'}
        raw = {'id': 'A', 'total': '10', 'ccy': 'USD'}
        result, _, _ = normalize(raw, mapping, 'invoice', 'GBP', 'receivable')
        self.assertEqual(result['currency'], 'USD')
        raw['ccy'] = None
        result, _, _ = normalize(raw, mapping, 'invoice', 'GBP', 'receivable')
        self.assertEqual(result['currency'], 'GBP')

    def inspect_amounts(self, header, rows, number_format=None):
        book = Workbook()
        book.active.append(['Invoice', header, 'CCY'])
        for index, (amount, currency) in enumerate(rows, 2):
            book.active.append([f'INV-{index}', amount, currency])
        if number_format:
            book.active['B2'].number_format = number_format
        output = io.BytesIO()
        book.save(output)
        return inspect_currency(output.getvalue(), 'Sheet', 1, '3: CCY',
                                mapping={'invoice_amount': f'2: {header}', 'currency': '3: CCY'})

    def test_document_evidence_from_headers_cells_formats_and_explicit_rows(self):
        for header, rows, number_format, expected in [
            ('Net Receivable INR', [(10, None)], None, 'INR'),
            ('Invoice Total (₹)', [(10, None)], None, 'INR'),
            ('Invoice Total', [('₹10', None), (20, None)], None, 'INR'),
            ('Invoice Total', [(10, None), (20, None)], '[$€-407]#,##0.00', 'EUR'),
            ('Invoice Total', [(10, 'CAD'), (20, None)], None, 'CAD'),
        ]:
            with self.subTest(header=header, rows=rows):
                result = self.inspect_amounts(header, rows, number_format)
                self.assertEqual(result['inferred'], expected)
                self.assertTrue(result['reason'])

    def test_conflicting_and_ambiguous_currencies_are_never_inferred(self):
        result = self.inspect_amounts('Total USD', [(10, None)] * 28 + [('₹10', 'INR')])
        self.assertTrue(result['conflicting'])
        self.assertEqual(result['codes'], ['INR', 'USD'])
        self.assertIsNone(result['inferred'])
        self.assertIsNone(self.inspect_amounts('Total', [('$10', None)])['inferred'])
        self.assertIsNone(self.inspect_amounts('Total', [('INR invalid', None), (10, None)])['inferred'])

    def test_amount_currency_precedes_fallback(self):
        result, errors, _ = normalize({'id': 'A', 'amount': 'USD 10', 'customer': 'Acme'},
                                     {'invoice_number': 'id', 'invoice_amount': 'amount', 'counterparty': 'customer'},
                                     'invoice', 'GBP', 'receivable')
        self.assertEqual(result['currency'], 'USD')
        self.assertFalse(errors)
