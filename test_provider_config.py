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


if __name__ == '__main__':
    unittest.main()
