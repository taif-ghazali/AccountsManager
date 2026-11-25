import unittest
from datetime import datetime

from mapping import suggest_mapping


class MappingTests(unittest.TestCase):
    def test_common_invoice_headers_and_balance_meaning(self):
        mapping, _ = suggest_mapping(['Inv. #', 'Client', 'Total', 'Amount Due', 'Paid Amount', 'Narration', 'Project'], [], 'invoice')
        self.assertEqual(mapping['invoice_number'], '1: Inv. #')
        self.assertEqual(mapping['invoice_amount'], '3: Total')
        self.assertEqual(mapping['reported_outstanding'], '4: Amount Due')
        self.assertEqual(mapping['description'], '6: Narration')

    def test_ambiguity_is_visible(self):
        mapping, notes = suggest_mapping(['Total', 'Invoice Amount', 'Amount Due'], [], 'invoice')
        self.assertNotIn('invoice_amount', mapping)
        self.assertIn('Multiple', notes['invoice_amount'])
        self.assertEqual(mapping['reported_outstanding'], '3: Amount Due')

    def test_qualifiers_and_context_columns(self):
        headers = ['Branch Location', 'Shipping Address', 'Invoice Total (₹)', 'Location',
                   'Place of Supply', 'Invoice Date (DD/MM/YYYY)']
        mapping, _ = suggest_mapping(headers, [], 'invoice')
        self.assertEqual(mapping, dict(branch='1: Branch Location', shipping_address='2: Shipping Address',
            invoice_amount='3: Invoice Total (₹)', location='4: Location',
            place_of_supply='5: Place of Supply', invoice_date='6: Invoice Date (DD/MM/YYYY)'))

    def test_bank_and_date_evidence(self):
        mapping, _ = suggest_mapping(['Txn ID', None, 'Amount', 'Particulars'], [('T1', datetime(2026, 1, 1), 20, 'Acme')], 'bank')
        self.assertEqual(mapping['transaction_date'], '2: Unnamed')
        self.assertEqual(mapping['signed_amount'], '3: Amount')
        mapping, _ = suggest_mapping(['Value Date', 'Credit', 'Balance'], [], 'bank')
        self.assertNotIn('transaction_date', mapping)
        self.assertNotIn('signed_amount', mapping)
