import csv
import json
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from ai_mapping import classify_structure, detect_columns, deterministic_analysis
from ledger import connect, import_excel


class BankImportPipelineTests(unittest.TestCase):
    def test_clear_bank_headers_with_extra_columns_and_debit_credit_normalize(self):
        content = (b'bank_transaction_id,transaction_date,value_date,payer_name,bank_description,remittance_reference,credit_amount,debit_amount,currency,utr,bank_status\n'
                   b'T1,2026-01-02,2026-01-03,Acme,NEFT INV-101,INV-101,125,0,INR,U1,POSTED\n'
                   b'T2,2026-01-03,2026-01-03,Beta,Service payment,REF-2,0,45,INR,U2,POSTED\n')
        rows=list(csv.reader(content.decode().splitlines()));headers=rows[0]
        with patch('ai_mapping.request_completion',side_effect=AssertionError('network not needed')):
            analysis=detect_columns(headers,rows[1:],'auto','','model','CSV',filename='invoice_export.csv')
        self.assertEqual(analysis['kind'],'bank')
        self.assertEqual(analysis['mapping']['credit'],'7: credit_amount')
        self.assertEqual(analysis['mapping']['debit'],'8: debit_amount')
        self.assertEqual(analysis['mapping']['description'],'5: bank_description')
        self.assertNotIn('signed_amount',analysis['mapping'])
        db=connect(':memory:');self.addCleanup(db.close)
        batch=import_excel(db,content,'bank.csv','CSV',1,analysis['mapping'],'bank','INR',None,analysis=analysis)
        records=db.execute('SELECT normalized, accepted FROM record WHERE batch_id=? ORDER BY row_number',(batch,)).fetchall()
        self.assertTrue(all(r['accepted'] for r in records))
        parsed=[json.loads(r['normalized']) for r in records]
        self.assertEqual([Decimal(r['signed_amount']) for r in parsed],[Decimal('125'),Decimal('-45')])
        self.assertEqual(parsed[0]['description'],'NEFT INV-101')

    def test_alias_conventions_and_missing_optional_fields(self):
        headers=['Bank Txn ID','Txn Dt','Value Dt','Remitter Name','Transaction Narration','CR Amt','DR Amt','CCY','irrelevant field']
        result=deterministic_analysis(headers,'auto','data.csv','CSV',allow_partial=True)
        self.assertEqual(result['kind'],'bank')
        self.assertEqual(result['mapping']['payer_name'],'4: Remitter Name')
        self.assertEqual(result['mapping']['credit'],'6: CR Amt')
        self.assertEqual(result['mapping']['debit'],'7: DR Amt')
        self.assertEqual(result['mapping']['description'],'5: Transaction Narration')

    def test_signed_amount_and_conflicting_amount_modes(self):
        headers=['transaction_id','transaction_date','signed_amount','bank_description']
        result=deterministic_analysis(headers,'auto','data.csv','CSV',allow_partial=True)
        self.assertEqual(result['kind'],'bank')
        self.assertEqual(result['mapping']['signed_amount'],'3: signed_amount')
        headers=['transaction_id','transaction_date','signed_amount','credit_amount','debit_amount','bank_description']
        result=deterministic_analysis(headers,'auto','data.csv','CSV',allow_partial=True)
        self.assertEqual(result['kind'],'bank')
        self.assertTrue(result['requires_confirmation'])
        self.assertFalse(any(field in result['mapping'] for field in ('signed_amount','credit','debit')))
        self.assertIn('representations',result['notes']['credit'])

    def test_duplicate_credit_columns_preserve_unambiguous_fields(self):
        headers=['bank_transaction_id','transaction_date','credit_amount','credit amt','bank_description']
        result=deterministic_analysis(headers,'auto','data.csv','CSV',allow_partial=True)
        self.assertEqual(result['kind'],'bank')
        self.assertEqual(result['mapping']['transaction_date'],'2: transaction_date')
        self.assertNotIn('credit',result['mapping'])
        self.assertIn('Multiple',result['notes']['credit'])
        self.assertTrue(result['requires_confirmation'])

    def test_invoice_reference_column_does_not_make_statement(self):
        headers=['invoice_id','customer_name','invoice_date','due_date','invoice_amount','transaction_reference']
        result=deterministic_analysis(headers,'auto','bank_named_file.csv','CSV',allow_partial=True)
        self.assertEqual(result['kind'],'invoice')
        self.assertIsNone(result['invoice_direction'])
        self.assertTrue(result['requires_confirmation'])

    def test_conflicting_document_structure_requires_selection(self):
        headers=['invoice_id','invoice_amount','invoice_date','transaction_date','credit_amount','debit_amount','bank_description']
        self.assertIsNone(classify_structure(headers)[0])
        self.assertIsNone(deterministic_analysis(headers,'auto','bank.csv','CSV',allow_partial=True))

    def test_invalid_or_repeated_ai_fields_retain_valid_local_mapping(self):
        headers=['bank_transaction_id','transaction_date','credit_amount','bank_description','custom']
        def field(name,column): return {'field':name,'column':column,'confidence':'high','reason':'sample'}
        for fields in ([field('unknown_field',5)],[field('transaction_id',1),field('transaction_id',5)]):
            response={'choices':[{'finish_reason':'stop','message':{'content':json.dumps({'fields':fields,'extras':[],'issues':[], 'currency_hint':None,'date_hints':[]})}}]}
            with self.subTest(fields=fields), patch('ai_mapping.request_completion',return_value=response):
                result=detect_columns(headers,[],'bank','key','model','CSV')
            self.assertEqual(result['mapping']['credit'],'3: credit_amount')
            self.assertEqual(result['mapping']['description'],'4: bank_description')
            self.assertTrue(result['requires_confirmation'])
            self.assertTrue(any('AI interpretation failed' in warning for warning in result['warnings']))

    def test_ai_conflict_does_not_override_deterministic_mapping(self):
        headers=['bank_transaction_id','transaction_date','credit_amount','bank_description','custom']
        fields=[{'field':'transaction_date','column':5,'confidence':'high','reason':'claimed date'},
                {'field':'bank_name','column':4,'confidence':'high','reason':'claimed bank'}]
        response={'choices':[{'finish_reason':'stop','message':{'content':json.dumps({'fields':fields,'extras':[],'issues':[], 'currency_hint':None,'date_hints':[]})}}]}
        with patch('ai_mapping.request_completion',return_value=response) as request:
            result=detect_columns(headers,[],'bank','key','model','CSV')
        sent=json.loads(request.call_args.args[0].data)
        sample=json.loads(sent['messages'][1]['content'])
        self.assertEqual(sample['fixed_mappings']['transaction_date'],'2: transaction_date')
        self.assertNotIn('transaction_date',sample['unresolved_fields'])
        self.assertEqual(result['mapping']['transaction_date'],'2: transaction_date')
        self.assertEqual(result['mapping']['description'],'4: bank_description')
        self.assertNotIn('bank_name',result['mapping'])
        self.assertTrue(result['requires_confirmation'])
        self.assertTrue(result['warnings'])

    def test_mapping_review_distinguishes_deterministic_ai_and_user_choices(self):
        from presentation import mapping_review
        analysis={'mapping':{'transaction_id':'1: ID','description':'2: Description','credit':'3: Credit'},
                  'mapping_origins':{'transaction_id':'deterministic','description':'ai','credit':'deterministic'},
                  'notes':{},'issues':[],'field_confidence':{'description':'medium'}}
        rows=mapping_review({'transaction_id':'1: ID','description':'2: Description','credit':'4: User credit'},analysis)
        self.assertEqual([row['Source'] for row in rows],['Deterministic','AI suggested','User selected'])
        self.assertEqual(rows[2]['Review'],'User selected')

    def test_existing_bank_fixture_imports_without_manual_mapping(self):
        path=Path(r'C:\Users\Taif Al Ghazali\Downloads\bank_transactions_import (2).csv')
        if not path.exists(): self.skipTest('Provided expanded V2 bank CSV is unavailable')
        content=path.read_bytes()
        with path.open(encoding='utf-8-sig',newline='') as file:
            rows=list(csv.reader(file))
        analysis=deterministic_analysis(rows[0],'auto',path.name,'CSV',allow_partial=True,rows=rows[1:6])
        self.assertEqual(analysis['kind'],'bank')
        db=connect(':memory:');self.addCleanup(db.close)
        batch=import_excel(db,content,path.name,'CSV',1,analysis['mapping'],'bank','INR',None,analysis=analysis)
        records=db.execute('SELECT normalized,accepted FROM record WHERE batch_id=? ORDER BY row_number',(batch,)).fetchall()
        self.assertEqual(len(records),167)
        self.assertTrue(all(record['accepted'] for record in records))
        for raw,record in zip(rows[1:],records):
            normalized=json.loads(record['normalized'])
            credit=Decimal(raw[6] or '0'); debit=Decimal(raw[7] or '0')
            self.assertEqual(Decimal(normalized['signed_amount']),credit-debit)
            self.assertEqual(normalized['description'],raw[4])
