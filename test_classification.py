import unittest
from ai_mapping import validate_analysis, mapping_cache_key
from presentation import display_value, validation_message


class ClassificationTests(unittest.TestCase):
    def result(self, document='bank_statement'):
        invoice = document != 'bank_statement'
        fields = ('invoice_number', 'invoice_amount') if invoice else ('transaction_date', 'signed_amount')
        return dict(document_type=document, invoice_direction={'sales_invoice': 'receivable', 'purchase_invoice': 'payable'}.get(document),
                    confidence='high', reason='Content evidence', requires_confirmation=False,
                    fields=[dict(field=field, column=i, confidence='high', reason='Header identifies field') for i, field in enumerate(fields, 1)],
                    extras=[], issues=[])

    def test_supported_types_and_directions(self):
        for document, kind in [('bank_statement', 'bank'), ('sales_invoice', 'invoice'), ('purchase_invoice', 'invoice')]:
            result = validate_analysis(self.result(document), ['Date', 'Amount'])
            self.assertEqual(result['kind'], kind)
            self.assertFalse(result['requires_confirmation'])

    def test_ambiguity_and_unknown(self):
        value = self.result('invoice')
        self.assertTrue(validate_analysis(value, ['ID', 'Total'])['requires_confirmation'])
        value.update(document_type='unknown', fields=[])
        self.assertIsNone(validate_analysis(value, ['A', 'B'])['kind'])
        value = self.result()
        value.update(confidence='low', reason='Filename suggests invoices but cells look like bank data')
        self.assertTrue(validate_analysis(value, ['A', 'B'])['requires_confirmation'])

    def test_invalid_and_contradictory_classifications(self):
        for changes in ({'document_type': 'unsupported'}, {'invoice_direction': 'payable'},
                        {'confidence': 0.99}, {'requires_confirmation': 'false'}):
            value = self.result()
            value.update(changes)
            with self.assertRaises(ValueError):
                validate_analysis(value, ['A', 'B'])
        value = self.result('sales_invoice')
        value['invoice_direction'] = 'payable'
        with self.assertRaises(ValueError):
            validate_analysis(value, ['A', 'B'])

    def test_filename_invalidates_cache(self):
        args = (b'bytes', 'Sheet', 1, 'auto', 'model')
        self.assertNotEqual(mapping_cache_key(*args, 'Sales.xlsx'), mapping_cache_key(*args, 'Bank.xlsx'))

    def test_precision_and_readable_dates(self):
        self.assertEqual(display_value('invoice_amount', '123456789012345678901.0010'), '123,456,789,012,345,678,901.0010')
        self.assertEqual(display_value('invoice_date', '2026-10-01'), '01 Oct 2026')
        self.assertEqual(display_value('reported_paid', None), '')

    def test_actionable_validation(self):
        for severity in ('critical', 'non-critical'):
            message = validation_message(dict(field='invoice_amount', severity=severity, message='Invalid amount'))
            self.assertIn('Correct the field', message)
            self.assertIn('financial totals', message)
        self.assertEqual(validation_message(dict(field='currency', severity='informational', message='Normalized')),
                         'Currency · Normalized')
