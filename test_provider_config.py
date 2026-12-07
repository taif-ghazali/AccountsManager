import json
import unittest
from unittest.mock import patch

import server_config
from ai_allocation import model_proposals
from ai_mapping import detect_columns


class ProviderConfigTests(unittest.TestCase):
    def test_openrouter_configuration_and_environment_override(self):
        settings = {'AI_PROVIDER': 'openrouter', 'OPENROUTER_API_KEY': 'file-key'}
        with patch('server_config._settings', return_value=settings), patch.dict('os.environ', {'OPENROUTER_API_KEY': 'env-key'}, clear=True):
            provider, key, model = server_config.ai_config()
        self.assertEqual((provider, key, model), ('openrouter', 'env-key', 'nvidia/nemotron-3-ultra-550b-a55b'))

    def test_openrouter_allocation_request_uses_selected_endpoint(self):
        body = {'id': 'response', 'model': 'nvidia/nemotron-3-ultra-550b-a55b',
                'choices': [{'finish_reason': 'stop', 'message': {'content': '{"proposals": []}'}}]}
        with patch('ai_allocation.request_completion', return_value=body) as completion:
            result, metadata = model_proposals({'invoices': [], 'transactions': [], 'date_window': {}, 'previous_decisions': []}, 'example-key',
                                               'nvidia/nemotron-3-ultra-550b-a55b', 'openrouter')
        request = completion.call_args.args[0]
        self.assertEqual(request.full_url, 'https://openrouter.ai/api/v1/chat/completions')
        self.assertEqual(json.loads(request.data)['model'], metadata['model'])
        self.assertEqual(result, [])

    def test_missing_openrouter_key_does_not_fall_back_to_groq(self):
        settings = {'AI_PROVIDER': 'openrouter', 'GROQ_API_KEY': 'groq-key'}
        with patch('server_config._settings', return_value=settings), patch.dict('os.environ', {}, clear=True):
            provider, key, _ = server_config.ai_config()
        self.assertEqual((provider, key), ('openrouter', ''))
        with self.assertRaisesRegex(ValueError, 'configure'):
            model_proposals({}, key, 'model', provider)

    def test_mapping_routes_to_openrouter(self):
        with patch('ai_mapping.deterministic_analysis', return_value=None), \
             patch('ai_mapping.request_completion', return_value={}) as completion, \
             patch('ai_mapping.parse_completion', return_value={'mapping': {}}):
            detect_columns(['Mystery'], [['value']], 'bank', 'example-key', 'model', 'Sheet', provider='openrouter')
        self.assertEqual(completion.call_args.args[0].full_url, 'https://openrouter.ai/api/v1/chat/completions')
        self.assertIn('response_format', json.loads(completion.call_args.args[0].data))

    def test_free_nemotron_mapping_omits_response_format_and_keeps_validation(self):
        valid = {'fields': [{'field': 'transaction_date', 'column': 1, 'confidence': 'high', 'reason': 'Date column'},
                            {'field': 'signed_amount', 'column': 2, 'confidence': 'high', 'reason': 'Amount column'}],
                 'extras': [], 'issues': [], 'currency_hint': None, 'date_hints': []}
        body = {'id': 'r', 'model': 'nvidia/nemotron-3-ultra-550b-a55b:free',
                'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(valid)}}]}
        with patch('ai_mapping.deterministic_analysis', return_value=None), \
             patch('ai_mapping.request_completion', return_value=body) as completion:
            result = detect_columns(['Mystery Date', 'Mystery Val'], [['2026-01-01', '100']], 'bank',
                                    'example-key', 'nvidia/nemotron-3-ultra-550b-a55b:free', 'Sheet', provider='openrouter')
        sent = json.loads(completion.call_args.args[0].data)
        self.assertNotIn('response_format', sent)
        self.assertEqual(result['mapping'], {'transaction_date': '1: Mystery Date', 'signed_amount': '2: Mystery Val'})
        # Groq and other models still receive response_format, and invalid Nemotron responses are still rejected.
        bad = {'id': 'r', 'model': 'nvidia/nemotron-3-ultra-550b-a55b:free',
               'choices': [{'finish_reason': 'stop', 'message': {'content': '{"fields":[]}'}}]}
        with patch('ai_mapping.deterministic_analysis', return_value=None), \
             patch('ai_mapping.request_completion', return_value=bad):
            with self.assertRaises(ValueError):
                detect_columns(['Mystery Date', 'Mystery Val'], [['2026-01-01', '100']], 'bank',
                               'example-key', 'nvidia/nemotron-3-ultra-550b-a55b:free', 'Sheet', provider='openrouter')


if __name__ == '__main__':
    unittest.main()
