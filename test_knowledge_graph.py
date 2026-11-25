import json
import unittest
import tempfile
from pathlib import Path

from customer_identity import add_alias, revoke_alias
from knowledge_graph import project_graph
from ledger import connect, correct_record, import_excel
from matching import confirm_allocation, deallocate


class GraphProjectionTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)
        self.invoice = import_excel(self.db, b'Invoice,Party,Amount,Date\nINV-101,Acme,100,2026-01-01\n',
            'invoices.csv', 'CSV', 1, {'invoice_number':'1: Invoice', 'counterparty':'2: Party',
            'invoice_amount':'3: Amount', 'invoice_date':'4: Date'}, 'invoice', 'INR', 'receivable')
        self.bank = import_excel(self.db, b'ID,Party,Description,Amount,Date\nT1,Acme,INV-101,100,2026-01-02\n',
            'bank.csv', 'CSV', 1, {'transaction_id':'1: ID', 'payer_name':'2: Party',
            'description':'3: Description', 'signed_amount':'4: Amount', 'transaction_date':'5: Date'}, 'bank', 'INR', None)
        self.inv = self.db.execute('SELECT id FROM record WHERE batch_id=?', (self.invoice,)).fetchone()[0]
        self.tx = self.db.execute('SELECT id FROM record WHERE batch_id=?', (self.bank,)).fetchone()[0]

    def graph(self):
        return project_graph(self.db, self.invoice, self.bank)

    def test_projection_is_reproducible_read_only_and_evidence_backed(self):
        before = self.db.total_changes
        first = self.graph()
        self.assertEqual(first, self.graph())
        self.assertEqual(before, self.db.total_changes)
        edge = next(e for e in first['edges'] if e['type'] == 'reference_candidate')
        self.assertEqual((edge['source'], edge['target']), (self.tx, self.inv))
        self.assertEqual(edge['evidence']['excerpt'], 'INV-101')
        self.assertEqual(edge['evidence']['source']['filename'], 'bank.csv')
        self.assertEqual(edge['classification'], 'discovered_candidate')

    def test_alias_and_reversal_are_reprojected(self):
        add_alias(self.db, 'Acme', 'Acme Ltd')
        self.assertTrue(any(e['classification'] == 'human_alias' for e in self.graph()['edges']))
        revoke_alias(self.db, 'Acme Ltd')
        allocation = confirm_allocation(self.db, self.inv, self.tx, '100')
        deallocate(self.db, allocation, self.tx)
        edge = next(e for e in self.graph()['edges'] if e['type'] == 'allocation')
        self.assertEqual(edge['state'], 'reversed')
        self.assertIsNotNone(edge['evidence'])
        self.assertTrue(any(isinstance(e['event'], dict) and e['event'].get('event') == 'Allocation deallocated'
                            for e in self.graph()['batch_audit_history']))

    def test_correction_rebuilds_candidates(self):
        correct_record(self.db, self.inv, {'invoice_number': 'INV-999'})
        self.assertFalse(any(e['type'] == 'reference_candidate' and e['target'] == self.inv
                             for e in self.graph()['edges']))

    def test_rejected_review_is_visible_and_scoped(self):
        self.db.execute("INSERT INTO allocation_review VALUES (?,?,?,?,?,?,?,?,?)",
                        ('review', self.invoice, self.bank, self.inv, self.tx, 'INV-101', '100', json.dumps(['human rejection']), 'rejected'))
        self.db.commit()
        graph = self.graph()
        self.assertTrue(any(e.get('review_id') == 'review' and e['state'] == 'rejected' for e in graph['edges']))
        self.assertTrue(any(b.get('review_id') == 'review' for b in graph['blockers']))
        self.assertFalse(any(b.get('review_id') == 'review' for b in project_graph(self.db, self.invoice, self.bank, scope_id='fresh')['blockers']))

    def test_invalid_batch_rejected(self):
        with self.assertRaises(ValueError):
            project_graph(self.db, self.bank, self.invoice)

    def test_projection_survives_database_reopen(self):
        expected = self.graph()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'ledger.sqlite'
            copy = connect(path)
            self.db.backup(copy)
            copy.close()
            copy = connect(path)
            try:
                self.assertEqual(expected, project_graph(copy, self.invoice, self.bank))
            finally:
                copy.close()
