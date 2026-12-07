import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from streamlit.testing.v1 import AppTest

from ledger import connect, import_excel


class AppTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.database = Path(directory) / 'test.sqlite'
        self.enterContext(patch('ledger.connect', side_effect=lambda: connect(self.database)))
        self.enterContext(patch('server_config._settings', return_value={}))
        self.enterContext(patch('server_config.groq_config', return_value=('test-key', 'test-model')))
        book = Workbook()
        book.active.title = 'Accounts Payable'
        book.active.append(['Invoice', 'Total'])
        for _ in range(22):
            book.active.append([None, ' '])
        for i in range(6):
            book.active.append([f'DOC-{i}', str(i)])
        self.content = io.BytesIO()
        book.save(self.content)
        book.close()

    def app(self):
        result = AppTest.from_file(str(Path(__file__).with_name('app.py'))).run()
        self.assertFalse(result.exception)
        return result

    def find(self, elements, label):
        return next(element for element in elements if element.label == label)

    def test_delete_selected_import_with_confirmation(self):
        db = connect(self.database)
        batch = import_excel(db, self.content.getvalue(), 'existing.xlsx', 'Accounts Payable', 1,
                             {'invoice_number': '1: Invoice', 'invoice_amount': '2: Total'},
                             'invoice', 'GBP', 'payable')
        db.close()
        app = self.app()
        app.selectbox(key='selected_import').set_value(batch).run()
        app.button(key='delete-selected-import').click().run()
        self.assertFalse(app.exception)
        self.assertTrue(any('existing.xlsx' in item.value for item in app.markdown))
        # AppTest reruns the full script on a dialog click, while the browser
        # reruns the open dialog fragment. Keep it open for that one rerun so
        # the real confirmation handler receives the simulated button click.
        import streamlit as st
        button = st.button
        def keep_dialog_open(*args, **kwargs):
            clicked = button(*args, **kwargs)
            return clicked or kwargs.get('key') == 'delete-selected-import'
        with patch('streamlit.button', side_effect=keep_dialog_open):
            self.find(app.button, 'Permanently delete import').click().run()
        self.assertFalse(app.exception)
        self.assertTrue(any('Deleted import' in item.value for item in app.success))
        self.assertTrue(any('Upload a workbook' in item.value for item in app.info))
        db = connect(self.database)
        self.assertIsNone(db.execute('SELECT 1 FROM batch WHERE id=?', (batch,)).fetchone())
        db.close()
        app.run()
        self.assertFalse(app.exception)
        self.assertFalse(app.selectbox)

    def test_history_starts_unselected_and_opens_older_import(self):
        db = connect(self.database)
        try:
            args = (self.content.getvalue(), 'existing.xlsx', 'Accounts Payable', 1,
                    {'invoice_number': '1: Invoice', 'invoice_amount': '2: Total'}, 'invoice', 'GBP')
            older = import_excel(db, *args, 'payable')
            # A second history entry must be a distinct source; the ledger
            # intentionally rejects reimporting the same sheet with new settings.
            second_book = load_workbook(io.BytesIO(self.content.getvalue()))
            second_book.active['A24'] = 'DOC-NEW'
            second_bytes = io.BytesIO()
            second_book.save(second_bytes)
            second_book.close()
            newer = import_excel(db, second_bytes.getvalue(), 'newer.xlsx', 'Accounts Payable', 1,
                                 {'invoice_number': '1: Invoice', 'invoice_amount': '2: Total'},
                                 'invoice', 'GBP', 'receivable')
        finally:
            db.close()
        app = self.app()
        self.assertIsNone(app.selectbox(key='selected_import').value)
        self.assertFalse(app.metric)
        app.selectbox(key='selected_import').set_value(older).run()
        self.assertFalse(app.exception)
        self.assertEqual(app.selectbox(key='selected_import').value, older)
        self.assertEqual(app.metric[1].value, '6')
        app.selectbox(key='selected_import').set_value(newer).run()
        self.assertEqual(app.selectbox(key='selected_import').value, newer)
        app.selectbox(key='selected_import').set_value(None).run()
        self.assertFalse(app.metric)
        self.assertFalse(app.exception)
        db = connect(self.database)
        try:
            self.assertEqual(db.execute('SELECT count(*) FROM batch').fetchone()[0], 2)
        finally:
            db.close()
        self.assertIsNone(self.app().selectbox(key='selected_import').value)

    def test_upload_samples_beyond_preview_caches_analysis_and_selects_new_import(self):
        analysis = {'mapping': {'invoice_number': '1: Invoice', 'invoice_amount': '2: Total'},
                    'notes': {}, 'extras': {}, 'model': 'test-model', 'kind': 'invoice',
                    'invoice_direction': 'payable', 'requires_confirmation': False}
        upload = (self.content.getvalue(), 'new.xlsx')
        # AppTest in the supported Streamlit range does not always have
        # a file-uploader simulation. Inject the workbook at that boundary.
        with patch('streamlit.file_uploader', return_value=None) as uploader:
            app = self.app()
            content = io.BytesIO(upload[0])
            content.name = upload[1]
            uploader.return_value = content
            with patch('ai_mapping.detect_columns', return_value=analysis) as detect:
                app.run()
                calls = detect.call_args.args
                self.assertEqual(list(calls[1]), [(f'DOC-{i}', str(i)) for i in range(6)])
                self.assertEqual(detect.call_args.kwargs['metadata'][0]['row_number'], 24)
                direction = self.find(app.selectbox, 'Invoice direction')
                self.assertEqual(direction.value, 'payable')
                direction.set_value('receivable').run()
                self.find(app.selectbox, 'Confirm fallback currency').set_value('GBP').run()
                detect.assert_called_once()
                self.find(app.button, 'Analyze again').click().run()
                self.assertEqual(detect.call_count, 2)
                for checkbox in app.checkbox:
                    if not checkbox.value:
                        checkbox.check().run()
                self.find(app.button, 'Confirm mappings and import').click().run()
                self.assertFalse(app.exception)
                self.assertFalse(app.error)
                self.assertEqual(app.metric[1].value, '6')
                batch = app.selectbox(key='selected_import').value
                self.assertIsNotNone(batch)
                db = connect(self.database)
                try:
                    config = db.execute('SELECT configuration FROM batch WHERE id=?', (batch,)).fetchone()[0]
                    self.assertIn('"direction": "receivable"', config)
                finally:
                    db.close()

    def test_manual_mapping_is_available_without_groq_and_blocks_reused_columns(self):
        upload = io.BytesIO(self.content.getvalue())
        upload.name = 'manual.xlsx'
        with patch('streamlit.file_uploader', return_value=upload):
            with patch('server_config.groq_config', return_value=('', 'test-model')):
                app = self.app()
                self.find(app.selectbox, 'Record type').set_value('invoice').run()
                self.find(app.selectbox, 'Invoice Number').set_value('1: Invoice').run()
                self.find(app.selectbox, 'Invoice Amount').set_value('1: Invoice').run()
                self.find(app.selectbox, 'Confirm fallback currency').set_value('GBP').run()
                self.find(app.selectbox, 'Invoice direction').set_value('payable').run()
                self.assertTrue(self.find(app.button, 'Confirm mappings and import').disabled)
                self.find(app.selectbox, 'Invoice Amount').set_value('2: Total').run()
                for checkbox in app.checkbox:
                    if not checkbox.value:
                        checkbox.check().run()
                self.find(app.button, 'Confirm mappings and import').click().run()
                self.assertFalse(app.exception)
                self.assertFalse(app.error)
                self.assertEqual(app.metric[1].value, '6')

    def test_bank_classification_override_and_optional_mapping(self):
        upload = io.BytesIO(self.content.getvalue())
        upload.name = 'bank.xlsx'
        analysis = {'mapping': {'transaction_date': '1: Invoice', 'signed_amount': '2: Total'},
                    'notes': {}, 'extras': {}, 'kind': 'bank', 'invoice_direction': None,
                    'document_type': 'bank_statement', 'requires_confirmation': False}
        with patch('streamlit.file_uploader', return_value=upload):
            with patch('ai_mapping.detect_columns', return_value=analysis) as detect:
                app = self.app()
                self.assertEqual(self.find(app.selectbox, 'Record type').value, 'bank')
                self.assertNotIn('Invoice direction', [item.label for item in app.selectbox])
                self.assertLess(len(app.selectbox), 10)
                self.find(app.multiselect, 'Add mappings').set_value(['reference']).run()
                self.assertIn('Reference', [item.label for item in app.selectbox])
                self.find(app.selectbox, 'Record type').set_value('invoice').run()
                self.assertEqual(self.find(app.selectbox, 'Invoice Amount').value, '2: Total')
                self.assertNotIn('Signed Amount', [item.label for item in app.selectbox])
                detect.assert_called_once()
                self.assertFalse(app.exception)

    def test_clear_bank_import_is_detected_and_normalized_without_ai(self):
        upload = io.BytesIO(b'bank_transaction_id,transaction_date,value_date,payer_name,bank_description,remittance_reference,credit_amount,debit_amount,currency\nT1,2026-01-02,2026-01-02,Acme,NEFT INV-1,INV-1,125,0,INR\nT2,2026-01-03,2026-01-03,Beta,Service payment,REF-2,0,45,INR\n')
        upload.name='bank.csv'
        with patch('streamlit.file_uploader', return_value=upload), \
             patch('ai_mapping.detect_columns', side_effect=AssertionError('network should not be used')):
            app=self.app()
            self.assertEqual(self.find(app.selectbox, 'Record type').value,'bank')
            self.assertEqual(self.find(app.selectbox, 'Credit').value,'7: credit_amount')
            self.assertEqual(self.find(app.selectbox, 'Debit').value,'8: debit_amount')
            self.assertEqual(self.find(app.selectbox, 'Description').value,'5: bank_description')
            self.find(app.checkbox, 'I have confirmed the header row').check().run()
            for checkbox in app.checkbox:
                if not checkbox.value:
                    checkbox.check().run()
            self.find(app.button, 'Confirm mappings and import').click().run()
            self.assertFalse(app.exception)
            self.assertTrue(any('2 records are ready' in item.value for item in app.success))
        import json
        db=connect(self.database)
        try:
            rows=db.execute('SELECT normalized FROM record ORDER BY row_number').fetchall()
            self.assertEqual([json.loads(row[0])['signed_amount'] for row in rows],['125.00','-45.00'])
        finally:
            db.close()

    def test_hybrid_mapping_runs_through_import_screen(self):
        import json
        upload=io.BytesIO(b'transaction_id,transaction_date,credit_amount,debit_amount,Wire memo,Bank token,currency\nT1,2026-01-02,125,0,NEFT Acme,UTR-X,INR\nT2,2026-01-03,0,45,Fee payment,UTR-Y,INR\n')
        upload.name='statement.csv'
        body={'id':'r','model':'test-model','choices':[{'finish_reason':'stop','message':{'content':json.dumps({
            'mappings':[{'field':'description','column':5,'confidence':'high','evidence':'Wire memo contains NEFT Acme','resolution_status':'resolved'},
                        {'field':'reference','column':6,'confidence':'high','evidence':'Bank token contains UTR-X','resolution_status':'resolved'}],
            'direction':{'value':None,'confidence':'low','evidence':'Bank statement','resolution_status':'unresolved'}})}}]}
        with patch('streamlit.file_uploader',return_value=upload), patch('ai_mapping.request_completion',return_value=body) as request:
            app=self.app()
            self.assertEqual(self.find(app.selectbox,'Record type').value,'bank')
            self.assertEqual(self.find(app.selectbox,'Credit').value,'3: credit_amount')
            self.assertEqual(self.find(app.selectbox,'Description').value,'5: Wire memo')
            self.assertEqual(self.find(app.selectbox,'Reference').value,'6: Bank token')
            self.assertEqual(request.call_count,1)
            self.assertTrue(any('Deterministic: 5' in item.value and 'AI: 2' in item.value for item in app.caption))
            for checkbox in app.checkbox:
                if not checkbox.value:
                    checkbox.check().run()
            self.find(app.button,'Confirm mappings and import').click().run()
            self.assertFalse(app.exception)
        db=connect(self.database)
        try:
            rows=db.execute('SELECT normalized FROM record ORDER BY row_number').fetchall()
            values=[json.loads(row[0]) for row in rows]
            self.assertEqual([row['signed_amount'] for row in values],['125.00','-45.00'])
            self.assertEqual(values[0]['description'],'NEFT Acme')
            self.assertEqual(values[0]['reference'],'UTR-X')
        finally:
            db.close()

    def test_medium_confidence_mapping_requires_review_in_import_screen(self):
        import json
        upload=io.BytesIO(b'transaction_id,transaction_date,credit_amount,debit_amount,Wire memo,currency\nT1,2026-01-02,125,0,NEFT Acme,INR\n')
        upload.name='statement.csv'
        value={'mappings':[{'field':'description','column':5,'confidence':'medium','evidence':'Wire memo contains NEFT Acme','resolution_status':'resolved'}],
               'direction':{'value':None,'confidence':'low','evidence':'Bank statement','resolution_status':'unresolved'}}
        body={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(value)}}]}
        with patch('streamlit.file_uploader',return_value=upload),patch('ai_mapping.request_completion',return_value=body):
            app=self.app()
            self.assertEqual(self.find(app.selectbox,'Description').value,'5: Wire memo')
            review=self.find(app.checkbox,'I have reviewed the document type and uncertain mappings')
            self.assertFalse(review.value)
            self.assertTrue(self.find(app.button,'Confirm mappings and import').disabled)
            for checkbox in app.checkbox:
                if not checkbox.value: checkbox.check().run()
            self.assertFalse(self.find(app.button,'Confirm mappings and import').disabled)

    def test_invoice_direction_and_candidate_are_interpreted_in_import_screen(self):
        import json
        upload=io.BytesIO(b'invoice_id,invoice_amount,invoice_date,customer_name,Ref or PO,currency\nINV-1,100,2026-01-01,Acme,PO-782,INR\n')
        upload.name='ledger.csv'
        value={'mappings':[{'field':'purchase_order','column':5,'confidence':'high','evidence':'Ref or PO contains PO-782','resolution_status':'resolved'}],
               'direction':{'value':'receivable','confidence':'high','evidence':'customer_name identifies a customer','resolution_status':'resolved'}}
        body={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(value)}}]}
        with patch('streamlit.file_uploader',return_value=upload),patch('ai_mapping.request_completion',return_value=body):
            app=self.app()
        self.assertEqual(self.find(app.selectbox,'Record type').value,'invoice')
        self.assertEqual(self.find(app.selectbox,'Invoice direction').value,'receivable')
        self.assertEqual(self.find(app.selectbox,'Purchase Order').value,'5: Ref or PO')
        self.assertEqual(self.find(app.selectbox,'Invoice Amount').value,'2: invoice_amount')

    def test_hybrid_provider_failure_preserves_import_screen_mappings(self):
        upload=io.BytesIO(b'transaction_id,transaction_date,credit_amount,debit_amount,Wire memo\nT1,2026-01-02,125,0,NEFT Acme\n')
        upload.name='statement.csv'
        with patch('streamlit.file_uploader',return_value=upload), patch('ai_mapping.request_completion',side_effect=ValueError('provider unavailable')):
            app=self.app()
        self.assertEqual(self.find(app.selectbox,'Record type').value,'bank')
        self.assertEqual(self.find(app.selectbox,'Credit').value,'3: credit_amount')
        self.assertEqual(self.find(app.selectbox,'Debit').value,'4: debit_amount')
        self.assertTrue(any('deterministic mappings were retained' in item.value for item in app.warning))

    def test_mapping_review_shows_flagged_field_and_clean_text(self):
        upload = io.BytesIO(self.content.getvalue())
        upload.name = 'review.xlsx'
        analysis = {'mapping': {'transaction_date': '1: Invoice', 'description': '2: Total'},
                    'notes': {'description': 'Two candidate description columns'},
                    'field_confidence': {'description': 'low'}, 'extras': {},
                    'issues': [{'field': 'description', 'severity': 'non-critical', 'message': 'Check narrative column'}],
                    'kind': 'bank', 'invoice_direction': None, 'document_type': 'bank_statement',
                    'requires_confirmation': True}
        with patch('streamlit.file_uploader', return_value=upload):
            with patch('ai_mapping.detect_columns', return_value=analysis):
                app = self.app()
                self.assertTrue(any('Description' in item.value and 'Check narrative column' in item.value for item in app.warning))
                review = next(item.value for item in app.dataframe if 'Review' in item.value.columns)
                flagged = review[review['LedgerLens field'] == 'Description'].iloc[0]
                self.assertEqual(flagged['Review'], 'Needs review')
                self.assertTrue(any(item.label == 'Raw analysis' for item in app.expander))
                for item in app.caption:
                    self.assertNotIn('\u00c3', item.value)
                    self.assertNotIn('\u00c2', item.value)

    def test_csv_upload_partial_import(self):
        upload = io.BytesIO(b'Invoice,Total,CCY\nA,10,GBP\nB,broken,GBP\n')
        upload.name = 'sales.csv'
        analysis = {'mapping': {'invoice_number': '1: Invoice', 'invoice_amount': '2: Total', 'currency': '3: CCY'},
                    'notes': {}, 'extras': {}, 'kind': 'invoice', 'invoice_direction': 'receivable',
                    'requires_confirmation': False}
        with patch('streamlit.file_uploader', return_value=upload):
            with patch('ai_mapping.detect_columns', return_value=analysis):
                app = self.app()
                self.assertEqual(self.find(app.selectbox, 'Sheet').value, 'CSV')
                self.find(app.button, 'Confirm mappings and import').click().run()
                self.assertFalse(app.exception)
                self.assertFalse(app.error)
                self.assertEqual(app.metric[1].value, '1')
                self.assertEqual(app.metric[2].value, '1')
                self.assertTrue(any('1 records require attention' in item.value for item in app.warning))

    def test_internal_export_download_uses_selected_persisted_batch(self):
        import json
        db = connect(self.database)
        try:
            batch = import_excel(db, self.content.getvalue(), 'persisted.xlsx', 'Accounts Payable', 1,
                                 {'invoice_number': '1: Invoice', 'invoice_amount': '2: Total'},
                                 'invoice', 'GBP', 'payable')
        finally:
            db.close()
        with patch('streamlit.download_button') as download:
            app = self.app()
            self.assertFalse(any(call.kwargs.get('key') == 'internal-download' for call in download.call_args_list))
            app.selectbox(key='selected_import').set_value(batch).run()
            self.assertFalse(app.exception)
            export = next(call for call in download.call_args_list if call.kwargs.get('key') == 'internal-download')
            document = json.loads(export.args[1])
            self.assertEqual(document['persisted_representation']['batch']['id'], batch)
            self.assertEqual(document['original_source']['filename'], 'persisted.xlsx')
            self.assertEqual(export.kwargs['mime'], 'application/json')

    def test_inferred_currency_and_optional_date_override(self):
        upload = io.BytesIO('Invoice,Total INR,Date,Location\nA,125.75,05/08/2026,Hyderabad\n'.encode())
        upload.name = 'sales.csv'
        analysis = {'mapping': {'invoice_number': '1: Invoice', 'invoice_amount': '2: Total INR',
                               'invoice_date': '3: Date', 'location': '4: Location'},
                    'notes': {}, 'extras': {}, 'kind': 'invoice', 'invoice_direction': 'receivable',
                    'requires_confirmation': False}
        with patch('streamlit.file_uploader', return_value=upload), patch('ai_mapping.detect_columns', return_value=analysis):
            app = self.app()
            self.assertTrue(any('Currency inferred · INR' in item.value for item in app.success))
            self.assertNotIn('Confirm fallback currency', [item.label for item in app.selectbox])
            self.find(app.selectbox, 'Invoice Date convention').set_value('Day first').run()
            self.find(app.button, 'Confirm mappings and import').click().run()
            self.assertFalse(app.error)
        import json
        db = connect(self.database)
        try:
            row = json.loads(db.execute('SELECT normalized FROM record').fetchone()[0])
            self.assertEqual((row['currency'], row['invoice_date'], row['location']), ('INR', '2026-08-05', 'Hyderabad'))
        finally:
            db.close()

    def test_mixed_currency_evidence_requires_deliberate_choice(self):
        upload = io.BytesIO(b'Invoice,Total,CCY\nA,10,GBP\nB,20,USD\nC,30,\n')
        upload.name = 'mixed.csv'
        analysis = {'mapping': {'invoice_number': '1: Invoice', 'invoice_amount': '2: Total', 'currency': '3: CCY'},
                    'notes': {}, 'extras': {}, 'kind': 'invoice', 'invoice_direction': 'receivable',
                    'requires_confirmation': False}
        with patch('streamlit.file_uploader', return_value=upload), patch('ai_mapping.detect_columns', return_value=analysis):
            app = self.app()
            fallback = self.find(app.selectbox, 'Confirm fallback currency')
            self.assertIsNone(fallback.value)
            self.assertTrue(self.find(app.button, 'Confirm mappings and import').disabled)
            fallback.set_value('USD').run()
            self.assertTrue(self.find(app.button, 'Confirm mappings and import').disabled)
            self.find(app.checkbox, 'I have reviewed the conflicting currency evidence').check().run()
            self.find(app.button, 'Confirm mappings and import').click().run()
            self.assertFalse(app.error)
            self.assertEqual(app.metric[1].value, '3')

class BankRecoveryAppTests(AppTests):
    def test_initial_bank_ui_and_ai_failure_fallback(self):
        upload = io.BytesIO(b'Txn Dt,Debit Amt,Credit Amt,Custom\n25/08/2026,0,20,retain\n'.replace(b'\n', bytes([10])))
        upload.name = 'bank.csv'
        with patch('streamlit.file_uploader', return_value=upload), patch('ai_mapping.detect_columns', side_effect=ValueError('Malformed JSON at line 1')):
            app = self.app()
            self.assertEqual(self.find(app.selectbox, 'Record type').value, 'bank')
            self.assertNotIn('Invoice direction', [item.label for item in app.selectbox])
            self.assertEqual(self.find(app.selectbox, 'Debit').value, '2: Debit Amt')
            self.find(app.selectbox, 'Confirm fallback currency').set_value('INR').run()
            self.find(app.checkbox, 'I have reviewed the document type and uncertain mappings').check().run()
            self.find(app.button, 'Confirm mappings and import').click().run()
            self.assertFalse(app.error)
            self.assertEqual(app.metric[1].value, '1')

    def test_provider_failure_does_not_blame_missing_direction(self):
        upload = io.BytesIO(b'Heading,Other\nfoo,bar\n')
        upload.name = 'unknown.csv'
        with patch('streamlit.file_uploader', return_value=upload), patch(
                'ai_mapping.detect_columns', side_effect=ValueError('Groq rejected the structured response format.')):
            app = self.app()
            messages = [item.value for item in app.warning]
            self.assertTrue(any('Groq rejected the structured response format' in message for message in messages))
            self.assertFalse(any('Missing invoice direction' in message for message in messages))
            self.assertIsNone(self.find(app.selectbox, 'Record type').value)
            self.assertTrue(any(item.value == 'Import history' for item in app.subheader))

    def test_builtin_sample_workbook_reconciles_without_ai_key(self):
        from decimal import Decimal
        from ai_allocation import run
        from ai_mapping import detect_columns
        from allocation_balances import balances
        from app import sample
        from ledger import workbook

        content = sample()
        book = workbook(content, 'ledgerlens-sample.xlsx')
        try:
            inv_headers = [c for c in next(book['Sales Invoices'].iter_rows(min_row=1, max_row=1, values_only=True))]
            inv_rows = list(book['Sales Invoices'].iter_rows(min_row=2, values_only=True))
            bank_headers = [c for c in next(book['Bank'].iter_rows(min_row=1, max_row=1, values_only=True))]
            bank_rows = list(book['Bank'].iter_rows(min_row=2, values_only=True))
        finally:
            book.close()

        inv_analysis = detect_columns(inv_headers, inv_rows, 'auto', '', '', 'Sales Invoices', 'ledgerlens-sample.xlsx')
        bank_analysis = detect_columns(bank_headers, bank_rows, 'auto', '', '', 'Bank', 'ledgerlens-sample.xlsx')
        self.assertEqual(inv_analysis['kind'], 'invoice')
        self.assertEqual(inv_analysis['invoice_direction'], 'receivable')
        self.assertEqual(bank_analysis['kind'], 'bank')

        db = connect(self.database)
        try:
            inv_batch = import_excel(db, content, 'ledgerlens-sample.xlsx', 'Sales Invoices', 1,
                                     inv_analysis['mapping'], 'invoice', 'INR', inv_analysis['invoice_direction'])
            bank_batch = import_excel(db, content, 'ledgerlens-sample.xlsx', 'Bank', 1,
                                      bank_analysis['mapping'], 'bank', 'INR', None)
            with patch('ai_allocation.ai_config', return_value=('groq', '', 'openai/gpt-oss-120b')):
                outcome = run(db, inv_batch, bank_batch, deterministic=True)
            # TX-101 (exact), TX-102 (partial), TX-103 (grouped across INV-103 & INV-104) => 4 allocations
            self.assertEqual(len(outcome['executed']), 4)
            self.assertEqual(outcome['routing']['resolved_without_ai'], 3)
            # TX-104 (advance outside 30-day lookback) held for review; INV-106 & TX-105 flagged at import
            self.assertEqual(outcome['routing']['manual_review_transactions'], 1)
            inv_balances = {item['identifier']: item for item in balances(db, inv_batch)}
            self.assertEqual(inv_balances['INV-101']['settlement_status'], 'settled')
            self.assertEqual(inv_balances['INV-102']['settlement_status'], 'partially settled')
            self.assertEqual(inv_balances['INV-102']['remaining'], Decimal('30000.00'))
            self.assertEqual(inv_balances['INV-103']['settlement_status'], 'settled')
            self.assertEqual(inv_balances['INV-104']['settlement_status'], 'settled')
            self.assertEqual(inv_balances['INV-105']['settlement_status'], 'unsettled')
            self.assertNotIn('INV-106', inv_balances)
        finally:
            db.close()
