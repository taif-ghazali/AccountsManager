import unittest
from pathlib import Path
from ai_mapping import validate_analysis
from mapping import suggest_mapping
from normalization import money
from presentation import mapping_review
import test_classification


class CloseoutTests(unittest.TestCase):
    def test_bank_semantic_mappings(self):
        headers = ['Narrative', 'Internal Remarks', 'Booking Date', 'Money Out', 'Money In',
                   'CCY', 'Payment Rail', 'Bank Transaction ID']
        fields = ['description', 'notes', 'transaction_date', 'debit', 'credit',
                  'currency', 'payment_channel', 'transaction_id']
        mapping, _ = suggest_mapping(headers, [], 'bank')
        self.assertEqual(mapping, {field: f'{i}: {header}' for i, (field, header) in enumerate(zip(fields, headers), 1)})

    def test_informational_observation_does_not_require_review(self):
        value = test_classification.ClassificationTests().result()
        value['issues'] = [dict(field='description', severity='informational', message='Narrative contains references')]
        self.assertFalse(validate_analysis(value, ['Date', 'Amount'])['requires_confirmation'])
        value['issues'][0]['severity'] = 'non-critical'
        self.assertTrue(validate_analysis(value, ['Date', 'Amount'])['requires_confirmation'])

    def test_uncertain_fields_are_explained_and_corrections_marked(self):
        analysis = dict(mapping={'description': '1: Narrative'}, field_confidence={'description': 'low'},
                        notes={'description': 'Two possible descriptions'}, issues=[])
        row = mapping_review(analysis['mapping'], analysis)[0]
        self.assertEqual(row['Review'], 'Needs review')
        self.assertEqual(row['Details'], 'Two possible descriptions')
        corrected = mapping_review({'description': '2: Details'}, analysis)[0]
        self.assertEqual(corrected['Review'], 'User selected')

    def test_utf8_sources_and_currency(self):
        root = Path(__file__).parent
        for filename in ('app.py', 'ai_mapping.py', 'presentation.py', 'normalization.py', 'README.md'):
            source = (root / filename).read_text(encoding='utf-8-sig')
            self.assertNotIn('\u00c3', source, filename)
            self.assertNotIn('\u00c2', source, filename)
        app = (root / 'app.py').read_text(encoding='utf-8')
        self.assertIn("page_title='LedgerLens \u00b7 Imports'", app)
        self.assertEqual(money('\u00a312.50'), '12.50')
