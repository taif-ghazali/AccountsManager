import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ledger import connect, import_excel
from streamlit.testing.v1 import AppTest


class WorkbenchTests(unittest.TestCase):
    def test_select_imports_and_persist_match(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'ledger.sqlite'
            with closing(connect(database)) as db:
                invoices = import_excel(db, b'Invoice,Customer,Amount,Date\nINV-101,Acme Ltd,100,2026-01-01\n', 'invoices.csv', 'CSV', 1,
                                        {'invoice_number': '1: Invoice', 'counterparty': '2: Customer', 'invoice_amount': '3: Amount', 'invoice_date': '4: Date'}, 'invoice', 'INR', 'receivable')
                bank = import_excel(db, b'ID,Description,Amount,Date\nTX1,INV101,100,2026-01-02\n', 'bank.csv', 'CSV', 1,
                                    {'transaction_id': '1: ID', 'description': '2: Description', 'signed_amount': '3: Amount', 'transaction_date': '4: Date'}, 'bank', 'INR', None)
            with patch('ledger.connect', side_effect=lambda: connect(database)), \
                 patch.dict('os.environ', {'LEDGERLENS_REVIEWERS': '[{"iss":"https://issuer.test","sub":"reviewer-1"}]'}), \
                 patch('review_authorization._session_claims', return_value={'iss': 'https://issuer.test', 'sub': 'reviewer-1'}):
                app = AppTest.from_file(str(Path(__file__).with_name('app.py'))).run()
                app.radio[0].set_value('Reconciliation Workbench').run()
                self.assertFalse(app.exception)
                self.assertEqual([item.value for item in app.selectbox], [None, None])
                next(item for item in app.selectbox if item.label == 'Invoice register').set_value(invoices).run()
                next(item for item in app.selectbox if item.label == 'Bank statement').set_value(bank).run()
                self.assertFalse(app.exception)
                self.assertFalse(any(item.label == 'Execute reconciliation' for item in app.button))
                with closing(connect(database)) as db:
                    invoice = db.execute('SELECT id FROM record WHERE batch_id=?', (invoices,)).fetchone()[0]
                    payment = db.execute('SELECT id FROM record WHERE batch_id=?', (bank,)).fetchone()[0]
                from matching import confirm_allocation
                with closing(connect(database)) as db:
                    confirm_allocation(db, invoice, payment, '100')
                app.run()
                self.assertFalse(app.exception)
                self.assertTrue(any('Invoice row 2' in item.label for item in app.expander))
                next(item for item in app.button if item.label == 'Deallocate').click().run()
                self.assertFalse(app.exception)
                self.assertTrue(any('Release the existing allocation' in item.value for item in app.warning))
                next(item for item in app.button if item.label == 'Confirm deallocation').click().run()
                self.assertFalse(app.exception)
                self.assertTrue(any('1 unambiguous candidate pairs' in item.value for item in app.caption))
                self.assertFalse(any(item.label == 'Deallocate' for item in app.button))
            with closing(connect(database)) as db:
                evidence = db.execute('SELECT evidence FROM allocation_evidence').fetchone()
                self.assertEqual(json.loads(evidence['evidence'])['version'], 3)
                self.assertEqual(db.execute('SELECT state FROM allocation').fetchone()[0], 'reversed')


    def test_experimental_routing_enabled_for_both_workbench_buttons(self):
        for button_label in ('Continue reconciliation', 'Start fresh reconciliation'):
            with self.subTest(button=button_label), tempfile.TemporaryDirectory() as directory:
                database = Path(directory) / 'ledger.sqlite'
                with closing(connect(database)) as db:
                    invoices = import_excel(db, b'Invoice,Customer,Amount,Date\nINV-101,Acme,100,2026-01-01\n', 'invoices.csv', 'CSV', 1,
                        {'invoice_number':'1: Invoice','counterparty':'2: Customer','invoice_amount':'3: Amount','invoice_date':'4: Date'}, 'invoice','INR','receivable')
                    bank = import_excel(db, b'ID,Customer,Description,Amount,Date\nTX1,Acme,INV-101,40,2026-01-02\n', 'bank.csv', 'CSV', 1,
                        {'transaction_id':'1: ID','payer_name':'2: Customer','description':'3: Description','signed_amount':'4: Amount','transaction_date':'5: Date'}, 'bank','INR',None)
                with patch('ledger.connect', side_effect=lambda: connect(database)), \
                     patch('workbench.ai_config', return_value=('openrouter','key','nvidia/nemotron-test')), \
                     patch('ai_allocation.ai_config', return_value=('openrouter','key','nvidia/nemotron-test')), \
                     patch('ai_allocation.model_proposals', side_effect=AssertionError('unexpected provider call')):
                    app = AppTest.from_file(str(Path(__file__).with_name('app.py'))).run()
                    app.radio[0].set_value('Reconciliation Workbench').run()
                    next(item for item in app.selectbox if item.label == 'Invoice register').set_value(invoices).run()
                    next(item for item in app.selectbox if item.label == 'Bank statement').set_value(bank).run()
                    switch = next(item for item in app.checkbox if item.label == 'Deterministic reference routing')
                    self.assertFalse(switch.disabled)
                    self.assertTrue(switch.value)
                    next(item for item in app.button if item.label == button_label).click().run()
                    self.assertFalse(app.exception)
                    self.assertTrue(any('Confirmed 1 allocations' in item.value for item in app.success))
                    metrics = {item.label: item.value for item in app.metric}
                    self.assertEqual(metrics['Deterministically resolved transactions'], '1')
                    self.assertEqual(metrics['Transactions sent to AI fallback'], '0')
                    self.assertEqual(metrics['Allocation relationships created'], '1')
                    self.assertTrue(any('Allocations created in this run' in item.value for item in app.markdown))
                    table = next(item.value for item in app.dataframe if 'Invoice remaining' in item.value.columns)
                    self.assertEqual(table.iloc[0]['Invoice'], 'INV-101')
                    self.assertEqual(table.iloc[0]['Transaction'], 'TX1')
                    self.assertEqual(table.iloc[0]['Allocated'], '40.00')
                    self.assertEqual(table.iloc[0]['Invoice remaining'], '60.00')
                    self.assertEqual(table.iloc[0]['Transaction remaining'], '0.00')
                with closing(connect(database)) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM allocation WHERE state='confirmed'").fetchone()[0],1)

    def test_deterministic_routing_runs_offline_without_api_key(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'ledger.sqlite'
            with closing(connect(database)) as db:
                invoices = import_excel(db, b'Invoice,Customer,Amount,Date\nINV-101,Acme,100,2026-01-01\nINV-202,Beta,100,2026-01-01\n', 'i.csv', 'CSV', 1,
                    {'invoice_number':'1: Invoice','counterparty':'2: Customer','invoice_amount':'3: Amount','invoice_date':'4: Date'}, 'invoice','INR','receivable')
                bank = import_excel(db, b'ID,Customer,Description,Amount,Date\nTX1,Acme,INV-101,40,2026-01-02\nTX2,Other,INV-202,50,2026-01-02\n', 'b.csv', 'CSV', 1,
                    {'transaction_id':'1: ID','payer_name':'2: Customer','description':'3: Description','signed_amount':'4: Amount','transaction_date':'5: Date'}, 'bank','INR',None)
            with patch('ledger.connect', side_effect=lambda: connect(database)), \
                 patch('workbench.ai_config', return_value=('groq','','openai/gpt-oss-120b')), \
                 patch('ai_allocation.ai_config', return_value=('groq','','openai/gpt-oss-120b')):
                app = AppTest.from_file(str(Path(__file__).with_name('app.py'))).run()
                app.radio[0].set_value('Reconciliation Workbench').run()
                next(item for item in app.selectbox if item.label == 'Invoice register').set_value(invoices).run()
                next(item for item in app.selectbox if item.label == 'Bank statement').set_value(bank).run()
                self.assertTrue(all(not item.disabled for item in app.button if item.label in ('Continue reconciliation','Start fresh reconciliation')))
                next(item for item in app.button if item.label == 'Continue reconciliation').click().run()
                self.assertFalse(app.exception)
                metrics = {item.label: item.value for item in app.metric}
                self.assertEqual(metrics['Deterministically resolved transactions'], '1')
                self.assertEqual(metrics['Transactions sent to AI fallback'], '0')
                self.assertEqual(metrics['Transactions requiring review'], '1')
                next(item for item in app.checkbox if item.label == 'Deterministic reference routing').uncheck().run()
                self.assertTrue(all(item.disabled for item in app.button if item.label in ('Continue reconciliation','Start fresh reconciliation')))

    def test_settlement_summary_and_allocation_references_follow_reversal(self):
        from test_allocation_intelligence import AllocationIntelligenceTests
        from allocation_balances import balances
        from matching import confirm_allocation, deallocate
        from workbench import invoice_references_by_payment, settlement_counts, SETTLEMENT_BADGES
        fixture = AllocationIntelligenceTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        db = fixture.db
        invoices, bank = fixture.datasets(
            [('INV-1', 'Acme', 100, '2026-01-01', 'INR'), ('INV-2', 'Acme', 100, '2026-01-01', 'INR'),
             ('INV-3', 'Acme', 100, '2026-01-01', 'INR')],
            [('T1', 'Acme', 'payment', 150, '2026-01-02', 'INR'), ('T2', 'Acme', 'other', 50, '2026-01-02', 'INR')])
        inv = [r[0] for r in db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (invoices,))]
        payments = [r[0] for r in db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (bank,))]
        a = confirm_allocation(db, inv[0], payments[0], '100')
        b = confirm_allocation(db, inv[1], payments[0], '50')
        items = balances(db, invoices)
        self.assertEqual([SETTLEMENT_BADGES[i['settlement_status']] for i in items],
                         ['🟢 Settled', '🟡 Partially settled', '🔴 Unsettled'])
        counts = settlement_counts(items)
        self.assertEqual([counts[k] for k in ('settled', 'partially settled', 'unsettled')], [1, 1, 1])
        refs = invoice_references_by_payment(db, bank)
        self.assertEqual(refs[payments[0]], ['INV-1', 'INV-2'])
        self.assertNotIn(payments[1], refs)
        deallocate(db, a, inv[0])
        self.assertEqual(invoice_references_by_payment(db, bank)[payments[0]], ['INV-2'])
        self.assertEqual(settlement_counts(balances(db, invoices))['unsettled'], 2)
        self.assertEqual(balances(db, bank)[0]['remaining'], 100)



if __name__ == '__main__':
    unittest.main()
