import io
import json
import unittest
import urllib.error
from email.message import Message
from unittest.mock import patch

from openpyxl import Workbook

from ai_mapping import (MAX_RETRIES, detect_columns, mapping_cache_key, validate_interpretation,
                        validate_result, worksheet_context, worksheet_sample)
from ledger import normalize


class AIMappingTests(unittest.TestCase):
    def result(self):
        return {'fields': [
            {'field': 'invoice_number', 'column': 1, 'confidence': 'high', 'reason': 'Document reference'},
            {'field': 'invoice_amount', 'column': 2, 'confidence': 'high', 'reason': 'Gross total'},
        ], 'extras': [{'column': 3, 'meaning': 'Project identifier'}], 'issues': []}

    def response(self):
        body = {'model': 'test-model', 'id': 'test-response',
                'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(
                    dict(self.result(), currency_hint=None, date_hints=[]))}}]}
        return io.BytesIO(json.dumps(body).encode())

    def analyze(self, rows=()):
        return detect_columns(['Doc', 'Gross', 'Doc', None], rows, 'invoice', 'test-key', 'test-model', 'Invoices')

    def test_api_request_and_response(self):
        with patch('urllib.request.urlopen', return_value=self.response()) as request:
            usable = [[f'A{i}', i, None, False] for i in range(100)]
            result = self.analyze([[None, '   ']] * 21 + usable[:2] + [[]] + usable[2:])
            sent = json.loads(request.call_args.args[0].data)
            self.assertEqual(request.call_args.args[0].full_url, 'https://api.groq.com/openai/v1/chat/completions')
            self.assertTrue(sent['response_format']['json_schema']['strict'])
            sample = json.loads(sent['messages'][1]['content'])
            self.assertEqual(sample['headers'], ['Doc', 'Gross', 'Doc', None])
            self.assertEqual(sample['rows'], usable[:5])
            self.assertEqual(len(sample['later_rows']), 3)
            self.assertEqual(sample['later_rows'][-1], usable[-1])
            self.assertIn('invoice', sample['deterministic_predictions'])
            self.assertEqual(result['mapping']['invoice_number'], '1: Doc')
            self.assertEqual(result['extras']['3: Doc'], 'Project identifier')
            self.assertNotIn('reported_paid', result['mapping'])
            self.assertNotIn('direction', result['mapping'])

    def test_invented_and_reused_columns_rejected(self):
        for column in (4, 1, 3, 0, True, None, '2'):
            result = self.result()
            result['fields'][1]['column'] = column
            with self.assertRaises(ValueError):
                validate_result(result, ['Doc', 'Gross', 'Project'], 'invoice')

    def test_worksheet_sample_preserves_coordinates_formats_and_tail(self):
        book = Workbook()
        sheet = book.active
        sheet.append(['Preamble'])
        sheet.append(['Invoice', 'Amount'])
        sheet.append([None, None])
        for index in range(70):
            sheet.append([f'A{index}', index])
        sheet['B4'].number_format = 'â‚¹#,##0.00'
        rows, metadata = worksheet_sample(sheet, 2, 2)
        self.assertEqual(rows[:5], [(f'A{i}', i) for i in range(5)])
        self.assertEqual(rows[-1], ('A69', 69))
        self.assertEqual(metadata[0]['row_number'], 4)
        self.assertEqual(metadata[0]['cells'][2], {'type': 'n', 'number_format': 'â‚¹#,##0.00'})
        self.assertEqual(metadata[-1]['row_number'], 73)

    def test_context_preserves_unnamed_columns_and_late_values(self):
        book = Workbook()
        sheet = book.active
        sheet.append(['Quarterly invoices'])
        sheet.append(['Invoice', None, None])
        sheet.append(['A', None, 'First'])
        sheet.append(['B', 'Later', None])
        headers = ('Invoice', None, None)
        context = worksheet_context(sheet, 2, headers, {'row': 2, 'confidence': 'low'})
        self.assertEqual(context['pre_header_rows'][0]['cells'][0]['value'], 'Quarterly invoices')
        self.assertEqual([(column['index'], column['letter']) for column in context['columns']],
                         [(1, 'A'), (2, 'B'), (3, 'C')])
        self.assertEqual(context['columns'][1]['examples'][0]['value'], 'Later')
        self.assertEqual(context['columns'][2]['examples'][0]['value'], 'First')
        with patch('urllib.request.urlopen', return_value=self.response()) as request:
            detect_columns(['Doc', 'Gross', 'Doc', None], [], 'invoice', 'key', 'model', 'Invoices',
                           sheets=['Invoices', 'Notes'], workbook_context=context)
        payload = json.loads(request.call_args.args[0].data)
        sample = json.loads(payload['messages'][1]['content'])
        self.assertEqual(sample['sheets'], ['Invoices', 'Notes'])
        self.assertEqual(sample['workbook_context'], context)
        self.assertEqual(payload['temperature'], 0)

    def test_mapping_requires_evidence_and_compatible_bank_amounts(self):
        result = self.result()
        result['fields'][0]['reason'] = ' '
        with self.assertRaises(ValueError):
            validate_result(result, ['Doc', 'Gross', 'Project'], 'invoice')
        fields = [dict(field=field, column=i, confidence='high', reason='Header')
                  for i, field in enumerate(('signed_amount', 'debit'), 1)]
        with self.assertRaisesRegex(ValueError, 'one bank amount representation'):
            validate_result(dict(fields=fields, extras=[], issues=[]), ['Amount', 'Debit'], 'bank')
        valid = validate_result(self.result(), ['Doc', 'Gross', 'Project'], 'invoice')
        self.assertEqual(valid['missing_required_fields'], ['counterparty'])

    def test_uncertain_interpretation_is_not_retried(self):
        body = dict(self.result(), currency_hint=None, date_hints=[])
        body['fields'][0]['confidence'] = 'low'
        response = {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(body)}}]}
        with patch('ai_mapping.request_completion', return_value=response) as request:
            result = self.analyze()
        request.assert_called_once()
        self.assertEqual(result['field_confidence']['invoice_number'], 'low')

    def test_interpretation_requires_evidence_and_valid_source_columns(self):
        currency = dict(value='INR', column=2, confidence='high', evidence='Header includes â‚¹')
        date = dict(value='day_first', column=1, confidence='medium', evidence='Date header says DD/MM/YYYY')
        result = validate_interpretation(dict(currency_hint=currency, date_hints=[date]), ['When', 'Net (â‚¹)'])
        self.assertEqual(result['currency_hint']['source_column'], '2: Net (â‚¹)')
        self.assertEqual(result['date_hints']['1: When']['value'], 'day_first')
        for invalid in (dict(date, column=True), dict(date, evidence=' '), dict(date, value='other')):
            with self.assertRaises(ValueError):
                validate_interpretation(dict(currency_hint=currency, date_hints=[invalid]), ['When', 'Net (â‚¹)'])
        with self.assertRaises(ValueError):
            validate_interpretation(dict(currency_hint=None, date_hints=[date, date]), ['When', 'Net (â‚¹)'])

    def test_unknown_and_duplicate_fields_rejected(self):
        for field in ('direction', 'invoice_number'):
            result = self.result()
            result['fields'][1]['field'] = field
            with self.assertRaisesRegex(ValueError, 'unknown or repeated field'):
                validate_result(result, ['Doc', 'Gross', 'Project'], 'invoice')

    def test_malformed_response_rejected(self):
        for payload in ('[', '{"fields":[],"fields":[],"extras":[],"issues":[]}', '{}',
                        '{"fields":[],"extras":[null],"issues":[]}', '{"fields":[],"extras":[],"issues":[42]}'):
            with self.subTest(payload=payload):
                body = {'choices': [{'finish_reason': 'stop', 'message': {'content': payload}}]}
                with patch('urllib.request.urlopen', side_effect=lambda *a, **k: io.BytesIO(json.dumps(body).encode())):
                    with self.assertRaisesRegex(ValueError, 'malformed|validated'):
                        self.analyze()

    def test_incomplete_response_rejected(self):
        with patch('urllib.request.urlopen', side_effect=lambda *a, **k: io.BytesIO(b'{"status":"incomplete"}')):
            with self.assertRaisesRegex(ValueError, 'incomplete'):
                detect_columns(['Doc'], [], 'invoice', 'test-key', 'test-model', 'Sheet')

    def test_empty_known_mapping_is_failure_but_unknown_is_reviewable(self):
        empty = dict(fields=[], extras=[], issues=[], currency_hint=None, date_hints=[])
        body = {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(empty)}}]}
        with patch('ai_mapping.request_completion', return_value=body):
            with self.assertRaisesRegex(ValueError, 'no column mappings'):
                self.analyze()
        unknown = dict(empty, document_type='unknown', invoice_direction=None, confidence='low',
                       reason='Insufficient evidence', requires_confirmation=True)
        body['choices'][0]['message']['content'] = json.dumps(unknown)
        with patch('ai_mapping.request_completion', return_value=body):
            result = detect_columns(['Mystery'], [], 'auto', 'test-key', 'test-model', 'Sheet')
        self.assertIsNone(result['kind'])
        self.assertTrue(result['requires_confirmation'])

    def test_provider_400_is_categorized_without_exposing_content(self):
        cases = [
            ('invalid response_format JSON schema SECRET', 'structured response format'),
            ('max_completion_tokens SECRET', 'output token limit'),
            ('model decommissioned SECRET', 'model is unavailable'),
            ('unexpected SECRET', 'request configuration'),
        ]
        for message, expected in cases:
            with self.subTest(message=message):
                error = self.http_error(400, body={'error': {'message': message}})
                with patch('urllib.request.urlopen', side_effect=error) as request:
                    with self.assertRaises(ValueError) as caught:
                        self.analyze()
                self.assertIn(expected, str(caught.exception))
                self.assertNotIn('SECRET', str(caught.exception))
                request.assert_called_once()

    def http_error(self, status, retry_after=None, body=None):
        headers = Message()
        if retry_after is not None:
            headers['Retry-After'] = retry_after
        return urllib.error.HTTPError('https://api.groq.com', status, 'error', headers,
                                      io.BytesIO(json.dumps(body).encode()))

    @patch('ai_mapping.time.sleep')
    def test_retries_rate_limit_using_header(self, sleep):
        with patch('urllib.request.urlopen', side_effect=[self.http_error(429, '3'), self.response()]) as request:
            self.assertEqual(self.analyze()['response_id'], 'test-response')
        sleep.assert_called_once_with(3)
        self.assertEqual(request.call_count, 2)

    @patch('ai_mapping.time.sleep')
    @patch('ai_mapping.random.uniform', return_value=0.5)
    def test_rate_limit_retries_are_bounded(self, jitter, sleep):
        errors = [self.http_error(429, 'broken') for _ in range(MAX_RETRIES + 1)]
        with patch('urllib.request.urlopen', side_effect=errors) as request:
            with self.assertRaisesRegex(ValueError, 'rate limit persisted'):
                self.analyze()
        self.assertEqual(request.call_count, 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.5, 2.5, 4.5])

    @patch('ai_mapping.time.sleep')
    def test_long_rate_limit_and_nonretryable_errors(self, sleep):
        cases = [(self.http_error(429, '300'), '300 seconds'),
                 (self.http_error(429, body={'error': {'code': 'insufficient_quota'}}), 'billing'),
                 (self.http_error(402), 'billing'),
                 (self.http_error(401), 'API key'),
                 (self.http_error(403), 'permission'),
                 (self.http_error(400), 'configuration'),
                 (urllib.error.URLError('offline'), 'connect')]
        for error, message in cases:
            with self.subTest(message=message):
                with patch('urllib.request.urlopen', side_effect=error) as request:
                    with self.assertRaisesRegex(ValueError, message):
                        self.analyze()
                request.assert_called_once()
        sleep.assert_not_called()

    def test_cache_key_includes_entire_import_context(self):
        original = [b'workbook', 'Sheet', 1, 'invoice', 'test-model']
        key = mapping_cache_key(*original)
        self.assertEqual(key, mapping_cache_key(*original))
        for index, value in enumerate([b'other', 'Other sheet', 2, 'bank', 'other-model']):
            changed = original.copy()
            changed[index] = value
            self.assertNotEqual(key, mapping_cache_key(*changed))
        with patch('ai_mapping.MAPPING_VERSION', 'new version'):
            self.assertNotEqual(key, mapping_cache_key(*original))

    def test_bank_representations_and_conflicts(self):
        result, errors, _ = normalize({'d': '125.25', 'c': None, 'date': '2026-10-01'},
                                     {'debit': 'd', 'credit': 'c', 'transaction_date': 'date'}, 'bank', 'INR', 'bank')
        self.assertEqual(result['signed_amount'], '-125.25')
        self.assertEqual(errors, [])
        result, errors, _ = normalize({'amount': '25', 'type': 'CR', 'date': '2026-10-01'},
                                     {'unsigned_amount': 'amount', 'transaction_type': 'type', 'transaction_date': 'date'}, 'bank', 'INR', 'bank')
        self.assertEqual(result['signed_amount'], '25.00')
        self.assertEqual(errors, [])
        _, errors, _ = normalize({'d': '50', 'c': '20'}, {'debit': 'd', 'credit': 'c'}, 'bank', 'INR', 'bank')
        self.assertTrue(any('one nonzero' in error for error in errors))

class LocalAnalysisTests(unittest.TestCase):
    def test_no_network_for_recognized_sales(self):
        with patch('ai_mapping.request_completion', side_effect=AssertionError('Network called')):
            result = detect_columns(['Invoice Number', 'Invoice Total INR', 'Location'],
                                    [('A', 10, 'Pune')], 'auto', '', 'model', 'Sales')
        self.assertEqual(result['invoice_direction'], 'receivable')
        self.assertEqual(result['usage'], {})

    def test_uncertainty_defers_to_ai(self):
        from ai_mapping import deterministic_analysis
        for headers, sheet in [
            (['Invoice Number', 'Total', 'Invoice Amount'], 'Sales'),
            (['Invoice Number', 'Total', 'Mystery'], 'Sales'),
            (['Invoice Number', 'Total'], 'Sales Purchases'),
            (['Date', 'Amount'], 'Sheet'),
        ]:
            self.assertIsNone(deterministic_analysis(headers, 'auto', '', sheet))

class ReceivablesTests(unittest.TestCase):
    def test_set_three_headers_resolve_without_ai(self):
        headers = ['Bill No', 'Account Name', 'Date', 'Customer PO', 'Grand Total', 'Tax ID', 'Branch', 'Remarks']
        with patch('ai_mapping.request_completion', side_effect=AssertionError('Unexpected AI')):
            result = detect_columns(headers, [], 'auto', '', 'model', 'Receivables')
        self.assertEqual(result['kind'], 'invoice')
        self.assertEqual(result['invoice_direction'], 'receivable')
        self.assertFalse(result['requires_confirmation'])
        self.assertEqual(result['mapping']['counterparty'], '2: Account Name')
        self.assertEqual(result['mapping']['purchase_order'], '4: Customer PO')

class ResponseRecoveryTests(unittest.TestCase):
    def test_fenced_response_and_bounded_retry(self):
        result = dict(AIMappingTests().result(), currency_hint=None, date_hints=[])
        valid = {'choices': [{'finish_reason': 'stop', 'message': {'content': '```json' + chr(10) + json.dumps(result) + chr(10) + '```'}}]}
        bad = {'choices': [{'finish_reason': 'stop', 'message': {'content': '['}}]}
        with patch('ai_mapping.request_completion', side_effect=[bad, valid]) as request:
            AIMappingTests().analyze()
            self.assertEqual(request.call_count, 2)
        with patch('ai_mapping.request_completion', return_value=bad) as request:
            with self.assertRaisesRegex(ValueError, 'line 1, column'):
                AIMappingTests().analyze()
            self.assertEqual(request.call_count, 2)

    def test_partial_bank_mapping_survives_unknown_column(self):
        from ai_mapping import deterministic_analysis
        headers = ['Txn Dt', 'Debit Amt', 'Credit Amt', 'Custom']
        self.assertIsNone(deterministic_analysis(headers, 'auto', '', 'Bank Transactions'))
        result = deterministic_analysis(headers, 'auto', '', 'Bank Transactions', allow_partial=True)
        self.assertEqual(result['kind'], 'bank')
        self.assertEqual(result['mapping']['transaction_date'], '1: Txn Dt')
