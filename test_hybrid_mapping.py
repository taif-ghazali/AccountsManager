import json
import unittest
from unittest.mock import patch
from ai_mapping import detect_columns


def response(mappings=(), direction=None):
    direction=direction or {'value':None,'confidence':'low','evidence':'Insufficient evidence','resolution_status':'unresolved'}
    return {'id':'r','model':'test-model','choices':[{'finish_reason':'stop','message':{'content':json.dumps({'mappings':list(mappings),'direction':direction})}}]}


def mapping(field,column,confidence='high',status='resolved',evidence='Column values identify the field'):
    return {'field':field,'column':column,'confidence':confidence,'evidence':evidence,'resolution_status':status}


class HybridMappingTests(unittest.TestCase):
    def test_fully_recognized_invoice_uses_no_provider(self):
        headers=['invoice_id','invoice_amount','invoice_date','customer_name']
        with patch('ai_mapping.request_completion',side_effect=AssertionError('unexpected model call')):
            result=detect_columns(headers,[['INV-1',100,'2026-01-01','Acme']],'auto','key','model','Sales')
        self.assertEqual(result['kind'],'invoice')
        self.assertEqual(result['invoice_direction'],'receivable')
        self.assertEqual(result['model'],None)

    def test_invoice_ambiguous_reference_and_direction_use_only_candidates(self):
        headers=['invoice_id','invoice_amount','invoice_date','customer_name','Ref or PO']
        rows=[['INV-1','100','2026-01-01','Acme','PO-782']]
        direction={'value':'receivable','confidence':'high','evidence':'Customer column and sales invoice context','resolution_status':'resolved'}
        with patch('ai_mapping.request_completion',return_value=response([mapping('purchase_order',5,evidence='Ref or PO has values PO-782')],direction)) as request:
            result=detect_columns(headers,rows,'auto','key','model','Invoices',filename='ledger.csv')
        sent=json.loads(request.call_args.args[0].data)
        sample=json.loads(sent['messages'][1]['content'])
        self.assertEqual([x['column'] for x in sample['candidate_columns']],[5])
        self.assertEqual(sample['candidate_columns'][0]['examples'],['PO-782'])
        self.assertEqual(sample['fixed_mappings']['invoice_amount'],'2: invoice_amount')
        self.assertNotIn('invoice_amount',sample['unresolved_fields'])
        self.assertEqual(result['mapping']['purchase_order'],'5: Ref or PO')
        self.assertEqual(result['mapping_origins']['purchase_order'],'ai')
        self.assertEqual(result['invoice_direction'],'receivable')
        self.assertEqual(result['mapping_summary']['deterministic'],4)
        self.assertEqual(result['mapping_summary']['ai_resolved'],1)

    def test_insufficient_direction_remains_unresolved(self):
        headers=['invoice_id','invoice_amount','invoice_date','customer_name']
        with patch('ai_mapping.request_completion',return_value=response()):
            result=detect_columns(headers,[['INV-1',100,'2026-01-01','Acme']],'auto','key','model','Invoices')
        self.assertIsNone(result['invoice_direction'])
        self.assertTrue(result['requires_confirmation'])
        self.assertEqual(result['direction_suggestion']['resolution_status'],'unresolved')

    def test_unsupported_or_conflicting_ai_direction_requires_user(self):
        headers=['invoice_id','invoice_amount','invoice_date','customer_name']
        direction={'value':'payable','confidence':'high','evidence':'Supplier invoice','resolution_status':'resolved'}
        with patch('ai_mapping.request_completion',return_value=response(direction=direction)):
            result=detect_columns(headers,[['INV-1',100,'2026-01-01','Acme']],'auto','key','model','Invoices')
        self.assertIsNone(result['invoice_direction'])
        self.assertTrue(result['requires_confirmation'])
        self.assertTrue(any('corroborated' in warning for warning in result['warnings']))

    def test_recognized_bank_needs_no_provider(self):
        headers=['transaction_id','transaction_date','credit_amount','debit_amount','bank_description']
        with patch('ai_mapping.request_completion',side_effect=AssertionError('unexpected model call')):
            result=detect_columns(headers,[],'auto','key','model','Bank')
        self.assertEqual(result['kind'],'bank')
        self.assertEqual(result['mapping']['credit'],'3: credit_amount')
        self.assertEqual(result['mapping']['debit'],'4: debit_amount')

    def test_ai_maps_unusual_bank_columns_and_keeps_credit_debit(self):
        headers=['transaction_id','transaction_date','credit_amount','debit_amount','Wire memo','Bank token']
        rows=[['T1','2026-01-01',100,0,'Transfer for Acme','UTR-X']]
        proposals=[mapping('description',5,evidence='Wire memo contains Transfer for Acme'),mapping('reference',6,evidence='Bank token contains UTR-X')]
        with patch('ai_mapping.request_completion',return_value=response(proposals)) as request:
            result=detect_columns(headers,rows,'auto','key','model','Bank')
        sample=json.loads(json.loads(request.call_args.args[0].data)['messages'][1]['content'])
        self.assertEqual([x['column'] for x in sample['candidate_columns']],[5,6])
        self.assertEqual(result['mapping']['credit'],'3: credit_amount')
        self.assertEqual(result['mapping']['debit'],'4: debit_amount')
        self.assertEqual(result['mapping']['description'],'5: Wire memo')
        self.assertEqual(result['mapping']['reference'],'6: Bank token')

    def test_medium_requires_confirmation_and_low_is_not_mapped(self):
        headers=['transaction_id','transaction_date','credit_amount','debit_amount','Wire memo','Bank token']
        proposals=[mapping('description',5,'medium'),mapping('reference',6,'low')]
        with patch('ai_mapping.request_completion',return_value=response(proposals)):
            result=detect_columns(headers,[],'auto','key','model','Bank')
        self.assertEqual(result['mapping']['description'],'5: Wire memo')
        self.assertNotIn('reference',result['mapping'])
        self.assertIn('manual review',result['notes']['reference'])
        self.assertTrue(result['requires_confirmation'])

    def test_invalid_response_and_provider_failure_preserve_local_mapping(self):
        headers=['transaction_id','transaction_date','credit_amount','debit_amount','Wire memo']
        for body in (response([mapping('invented',5)]), response([mapping('transaction_date',5)]), response([mapping('description',5),mapping('reference',5)]), response([mapping('description',5),mapping('description',5)])):
            with self.subTest(body=body),patch('ai_mapping.request_completion',return_value=body):
                result=detect_columns(headers,[],'auto','key','model','Bank')
            self.assertEqual(result['mapping']['credit'],'3: credit_amount')
            self.assertEqual(result['mapping']['debit'],'4: debit_amount')
            self.assertTrue(result['requires_confirmation'])
            self.assertTrue(result['warnings'])
        with patch('ai_mapping.request_completion',side_effect=ValueError('offline')):
            result=detect_columns(headers,[],'auto','key','model','Bank')
        self.assertEqual(result['mapping']['credit'],'3: credit_amount')
        self.assertTrue(any('offline' in x for x in result['warnings']))

    def test_high_confidence_unverified_evidence_is_not_automapped(self):
        headers=['transaction_id','transaction_date','credit_amount','debit_amount','Wire memo']
        with patch('ai_mapping.request_completion',return_value=response([mapping('description',5,evidence='I know this is a narrative')])):
            result=detect_columns(headers,[['T1','2026-01-02',10,0,'Transfer']],'auto','key','model','Bank')
        self.assertNotIn('description',result['mapping'])
        self.assertTrue(result['requires_confirmation'])
        self.assertIn('could not be verified',result['notes']['description'])

    def test_hybrid_input_is_bounded_and_schema_validated(self):
        headers=['transaction_id','transaction_date','credit_amount','debit_amount','Wire memo']
        with patch('ai_mapping.request_completion',return_value=response([mapping('description',99)])):
            result=detect_columns(headers,[],'auto','key','model','Bank')
        self.assertNotIn('description',result['mapping'])
        self.assertTrue(result['warnings'])
