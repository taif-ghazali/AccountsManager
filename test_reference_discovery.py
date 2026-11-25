import unittest
from unittest.mock import patch
from reference_discovery import ReferenceIndex
from ai_allocation import run, build_context, request_payload
from test_ai_allocation import AIAllocationTests
import json


def invoice(rid, identifier):
    return {'record_id': rid, 'normalized': {'invoice_number': identifier}}


def bank(narration='', **source):
    return {'normalized': {'narration': narration}, 'source_values': source}


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.index = ReferenceIndex([invoice('a', 'AB-12345'), invoice('b', 'AB-12346'),
                                     invoice('c', 'CUST/65432'), invoice('short', 'XYZ-12')])

    def test_exact_normalized_embedded_and_multiple(self):
        found = self.index.discover(bank('long remittance: AB-12345; CUST65432 payment'))
        self.assertEqual({x['invoice_record_id']: x['match'] for x in found if x['invoice_record_id'] in ('a', 'c')},
                         {'a': 'exact', 'c': 'normalized'})

    def test_inferred_prefix_and_fuzzy_are_not_exact(self):
        found = self.index.discover(bank('REFAB12345XYZ'))
        self.assertEqual(next(x for x in found if x['invoice_record_id'] == 'a')['match'], 'inferred')
        found = self.index.discover(bank('AB-12355'))
        self.assertEqual(next(x for x in found if x['invoice_record_id'] == 'a')['match'], 'fuzzy')

    def test_short_numbers_and_unknown_do_not_invent_relationships(self):
        self.assertEqual(self.index.discover(bank('12')), [])
        self.assertEqual(self.index.discover(bank('ZZ-98765')), [])
        self.assertEqual(self.index.unrecognized(bank('AB-99999'))[0]['excerpt'], 'AB-99999')

    def test_collisions_and_source_remarks(self):
        index = ReferenceIndex([invoice('x', 'AC-12345'), invoice('y', 'AC12345')])
        found = index.discover(bank('', **{'Payer Remarks': 'ac-12345'}))
        self.assertEqual({x['invoice_record_id'] for x in found}, {'x', 'y'})
        self.assertTrue(all(x['collision'] for x in found))
        self.assertTrue(all(x['field'] == 'source:Payer Remarks' for x in found))


class DiscoveryIntegrationTests(AIAllocationTests):
    def test_fuzzy_candidate_never_authorizes_automatic_allocation(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-2402', 40, '2026-01-02', 'INR')])
        inv, payment = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        context = build_context(self.db, *batches, 30, 180)
        candidate = context['transactions'][0]['reference_candidates'][0]
        self.assertEqual(candidate['match'], 'fuzzy')
        payload = json.loads(request_payload(context, 'test')['messages'][1]['content'])
        self.assertEqual(payload['transactions'][0]['reference_candidates'][0]['invoice_record_id'], inv)
        p = {'invoice_record_id': inv, 'bank_record_id': payment, 'reference': 'INV-2401', 'amount': '40',
             'relationship_type': 'partial', 'evidence': ['INV-2402'], 'explanation': 'possible typo',
             'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}
        with patch('ai_allocation.model_proposals', return_value=([p], {'model': 'test', 'response_id': 'r'})):
            result = run(self.db, *batches)
        self.assertEqual((len(result['executed']), len(result['review'])), (0, 1))
        self.assertIn('discovery_seconds', result['timings'])

    def test_multi_reference_requires_review_without_distribution(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR'), ('INV-2402', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-2401/INV-2402', 100, '2026-01-02', 'INR')])
        inv = [r[0] for r in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (batches[0],))]
        payment = self.db.execute('SELECT id FROM record WHERE batch_id=?', (batches[1],)).fetchone()[0]
        ps = [{'invoice_record_id': i, 'bank_record_id': payment, 'reference': f'INV-240{n}', 'amount': '50',
               'relationship_type': 'partial', 'evidence': ['INV-2401/INV-2402'], 'explanation': 'payment',
               'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'} for n, i in enumerate(inv, 1)]
        with patch('ai_allocation.model_proposals', return_value=(ps, {'model': 'test', 'response_id': 'r'})):
            result = run(self.db, *batches)
        self.assertEqual((len(result['executed']), len(result['review'])), (0, 2))
