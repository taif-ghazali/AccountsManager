import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from benchmark import read_manifest, run_benchmark


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / 'synthetic.csv'
        self.source.write_bytes(b'ID,Amount\nA,123456789012345678901.01\nB,bad\n')
        self.manifest = self.root / 'manifest.json'
        self.case = dict(id='synthetic', file='synthetic.csv', sheet='CSV', header_row=1,
                         kind='invoice', currency='GBP', direction='receivable',
                         mapping={'invoice_number': '1: ID', 'invoice_amount': '2: Amount'},
                         verified_by='unit-test fixture', verified_at='2026-11-14',
                         expected={'row_count': 2, 'accepted_count': 1, 'rows': [
                             {'row_number': 2, 'accepted': True, 'values': {'invoice_amount': '123456789012345678901.01', 'reported_paid': None}},
                             {'row_number': 3, 'accepted': False, 'values': {'invoice_amount': None}}]})
        self.save()

    def save(self):
        self.manifest.write_text(json.dumps({'version': 1, 'cases': [self.case]}), encoding='utf-8')

    def test_import_mode_reads_external_inputs_without_changing_them(self):
        before = {p: p.read_bytes() for p in (self.source, self.manifest)}
        with patch('benchmark.detect_columns', side_effect=AssertionError('Unexpected AI call')):
            report = run_benchmark(self.manifest)
        self.assertEqual(report['summary'], {'passed': 1, 'failed': 0, 'error': 0})
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.assertEqual(set(self.root.iterdir()), set(before))

    def test_unverified_expectations_rejected(self):
        self.case['verified_by'] = ''
        self.save()
        with self.assertRaises(ValueError):
            read_manifest(self.manifest)

    def test_mismatch_and_missing_source_are_distinct(self):
        self.case['expected']['accepted_count'] = 2
        self.save()
        self.assertEqual(run_benchmark(self.manifest)['cases'][0]['status'], 'failed')
        self.source.unlink()
        self.assertEqual(run_benchmark(self.manifest)['cases'][0]['status'], 'error')

    def test_mocked_ai_uses_prediction_without_correcting_from_ground_truth(self):
        analysis = {'kind': 'invoice', 'invoice_direction': 'receivable',
                    'mapping': {'invoice_number': '1: ID'}, 'usage': {'total_tokens': 123},
                    'requires_confirmation': True}
        with patch('benchmark.groq_config', return_value=('synthetic-key', 'test-model')):
            with patch('benchmark.detect_columns', return_value=analysis) as analyze:
                report = run_benchmark(self.manifest, 'ai')
        self.assertEqual(report['cases'][0]['status'], 'failed')
        mapping_check = next(item for item in report['cases'][0]['checks'] if item['name'] == 'mapping')
        self.assertFalse(mapping_check['passed'])
        self.assertNotIn('expected', analyze.call_args.kwargs)
        self.assertNotIn('verified_by', analyze.call_args.kwargs)
        self.assertEqual(report['cases'][0]['usage']['total_tokens'], 123)

    def test_digest_mismatch_prevents_evaluation(self):
        self.case['sha256'] = 'wrong'
        self.save()
        result = run_benchmark(self.manifest)['cases'][0]
        self.assertEqual(result['status'], 'error')
        self.assertEqual(result['checks'], [])
