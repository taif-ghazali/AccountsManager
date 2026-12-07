import json
import unittest
from contextlib import closing
from ledger import connect, import_excel, correct_record
from matching import inspect, execute, allocations, deallocate


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)

    def ingest(self, invoices, banks):
        imap = {'invoice_number': '1: Invoice', 'counterparty': '2: Customer', 'invoice_amount': '3: Amount', 'invoice_date': '4: Date'}
        bmap = {'transaction_id': '1: ID', 'description': '2: Description', 'signed_amount': '3: Amount', 'transaction_date': '4: Date'}
        inv = import_excel(self.db, ('Invoice,Customer,Amount,Date\n' + invoices).encode(), 'invoices.csv', 'CSV', 1, imap, 'invoice', 'INR', 'receivable')
        bank = import_excel(self.db, ('ID,Description,Amount,Date\n' + banks).encode(), 'bank.csv', 'CSV', 1, bmap, 'bank', 'INR', None)
        return inv, bank

    def test_persist_evidence_and_preserve_records(self):
        inv, bank = self.ingest('INV-101,Acme Ltd,25000,2026-01-01\n', 'TX1,ACME INV101 PAYMENT,25000,2026-01-02\n')
        before = [tuple(r) for r in self.db.execute('SELECT * FROM record ORDER BY id')]
        result = execute(self.db, inv, bank)
        self.assertEqual(len(result['matches']), 1)
        saved = allocations(self.db, inv, bank)
        self.assertEqual(len(saved), 1)
        self.assertIn('Exact amount', json.loads(saved[0]['evidence'])['rules'])
        self.assertEqual(before, [tuple(r) for r in self.db.execute('SELECT * FROM record ORDER BY id')])
        self.assertEqual(len(execute(self.db, inv, bank)['matches']), 0)
        with self.assertRaisesRegex(ValueError, 'Allocated'):
            correct_record(self.db, saved[0]['invoice_record_id'], {'invoice_amount': '1'})

    def test_deallocation_restores_both_sides_and_preserves_history(self):
        inv, bank = self.ingest('INV-101,Acme,100,2026-01-01\nINV-102,Beta,200,2026-01-01\n',
                                'TX1,INV101,100,2026-01-02\nTX2,INV102,200,2026-01-02\n')
        execute(self.db, inv, bank)
        saved = allocations(self.db, inv, bank)
        before = [tuple(row) for row in self.db.execute('SELECT * FROM record ORDER BY id')]
        target, other = saved
        with self.assertRaises(ValueError):
            deallocate(self.db, target['id'], other['invoice_record_id'])
        deallocate(self.db, target['id'], target['bank_record_id'])
        self.assertEqual(before, [tuple(row) for row in self.db.execute('SELECT * FROM record ORDER BY id')])
        self.assertEqual([row['id'] for row in allocations(self.db, inv, bank)], [other['id']])
        self.assertEqual(self.db.execute('SELECT state FROM allocation WHERE id=?', (target['id'],)).fetchone()[0], 'reversed')
        self.assertEqual(self.db.execute('SELECT evidence FROM allocation_evidence WHERE allocation_id=?', (target['id'],)).fetchone()[0], target['evidence'])
        result = inspect(self.db, inv, bank)
        self.assertEqual(len(result['matches']), 1)
        self.assertEqual(result['matches'][0]['invoice']['id'], target['invoice_record_id'])
        events = [json.loads(row[0]) for row in self.db.execute("SELECT event FROM audit WHERE event LIKE '%Allocation deallocated%'")]
        self.assertEqual(len(events), 2)
        self.assertTrue(all(event['allocation_id'] == target['id'] and event['previous_state'] == 'confirmed' for event in events))
        with self.assertRaises(ValueError):
            deallocate(self.db, target['id'], target['invoice_record_id'])

    def test_ambiguity_and_insufficient_evidence(self):
        inv, bank = self.ingest('INV-101,Acme Ltd,100,2026-01-01\nINV-102,Acme Ltd,100,2026-01-01\nINV-103,Gamma,200,2026-01-01\n', 'TX1,Acme Ltd payment,100,2026-01-02\nTX2,UPI transfer,200,2026-01-02\n')
        result = inspect(self.db, inv, bank)
        self.assertEqual(len(result['matches']), 0)
        self.assertEqual(len(result['ambiguous']), 2)
        self.assertEqual(len(result['unmatched_invoices']), 3)

    def test_no_reference_substring_or_wrong_sign_amount(self):
        inv, bank = self.ingest('INV-101,Acme Ltd,100,2026-01-01\n', 'TX1,INV1019,100,2026-01-02\nTX2,INV101,-100,2026-01-02\nTX3,INV101,101,2026-01-02\n')
        self.assertEqual(inspect(self.db, inv, bank)['matches'], [])

    def test_counterparty_and_duplicate_bank_competition(self):
        inv, bank = self.ingest('INV-101,Acme Ltd,100,2026-01-01\n', 'TX1,Acme Ltd payment,100,2026-01-02\nTX2,Acme Ltd payment,100,2026-01-03\n')
        result = inspect(self.db, inv, bank)
        self.assertEqual(len(result['ambiguous']), 2)
        self.assertEqual(result['matches'], [])

    def test_currency_date_and_reported_payment_block_matching(self):
        inv, bank = self.ingest('INV-101,Acme Ltd,100,2026-01-02\n', 'TX1,INV101,100,2025-11-01\n')
        self.assertEqual(inspect(self.db, inv, bank)['matches'], [])
        row = self.db.execute('SELECT id, normalized FROM record WHERE batch_id=?', (bank,)).fetchone()
        data = json.loads(row['normalized'])
        data['transaction_date'] = '2026-01-03'
        data['currency'] = 'USD'
        self.db.execute('UPDATE record SET normalized=? WHERE id=?', (json.dumps(data), row['id']))
        self.db.commit()
        self.assertEqual(inspect(self.db, inv, bank)['matches'], [])
        row = self.db.execute('SELECT id, normalized FROM record WHERE batch_id=?', (inv,)).fetchone()
        data = json.loads(row['normalized'])
        data['reported_paid'] = '10'
        self.db.execute('UPDATE record SET normalized=? WHERE id=?', (json.dumps(data), row['id']))
        self.db.commit()
        data = json.loads(self.db.execute('SELECT normalized FROM record WHERE batch_id=?', (bank,)).fetchone()[0])
        data['currency'] = 'INR'
        self.db.execute('UPDATE record SET normalized=? WHERE batch_id=?', (json.dumps(data), bank))
        self.db.commit()
        self.assertIn('cutoff', inspect(self.db, inv, bank)['conflicts'][0]['reason'])

    def test_advance_window_and_value_date(self):
        inv, bank = self.ingest('INV-101,Acme Ltd,100,2026-01-20\n', 'TX1,INV101,100,2026-01-01\n')
        self.assertEqual(len(inspect(self.db, inv, bank)['matches']), 1)
        self.assertFalse(inspect(self.db, inv, bank, lookback=10)['matches'])
        row = self.db.execute('SELECT id, normalized FROM record WHERE batch_id=?', (bank,)).fetchone()
        data = json.loads(row['normalized'])
        data['value_date'] = '2026-01-15'
        self.db.execute('UPDATE record SET normalized=? WHERE id=?', (json.dumps(data), row['id']))
        self.db.commit()
        self.assertEqual(len(inspect(self.db, inv, bank, lookback=10)['matches']), 1)

    def test_reported_paid_with_cutoff_and_counterparty_conflict(self):
        inv, bank = self.ingest('INV-101,Acme Ltd,100,2026-01-01\n', 'TX1,INV101,100,2026-01-02\n')
        row = self.db.execute('SELECT id, normalized FROM record WHERE batch_id=?', (inv,)).fetchone()
        data = json.loads(row['normalized'])
        data.update(reported_paid='100', reported_outstanding='0', balance_as_of_date='2026-01-03')
        self.db.execute('UPDATE record SET normalized=? WHERE id=?', (json.dumps(data), row['id']))
        self.db.commit()
        self.assertEqual(len(inspect(self.db, inv, bank)['matches']), 1)
        row = self.db.execute('SELECT id, normalized FROM record WHERE batch_id=?', (bank,)).fetchone()
        data = json.loads(row['normalized'])
        data['counterparty'] = 'Other Ltd'
        self.db.execute('UPDATE record SET normalized=? WHERE id=?', (json.dumps(data), row['id']))
        self.db.commit()
        self.assertEqual(inspect(self.db, inv, bank)['conflicts'][0]['reason'], 'Structured counterparties differ')

    def test_external_identity_is_ready_and_matches(self):
        mapping = {'external_id': '1: External ID', 'invoice_amount': '2: Amount', 'invoice_date': '3: Date'}
        inv = import_excel(self.db, b'External ID,Amount,Date\nEXT-123,100,2026-01-01\n', 'external.csv', 'CSV', 1, mapping, 'invoice', 'INR', 'receivable')
        _, bank = self.ingest('INV-1,Acme,50,2026-01-01\n', 'TX1,EXT123 payment,100,2026-01-02\n')
        self.assertEqual(len(inspect(self.db, inv, bank)['matches']), 1)

    def test_labelled_invoice_conflict_blocks_counterparty_match(self):
        inv, bank = self.ingest('INV-101,Acme Ltd,100,2026-01-01\n', 'TX1,Acme Ltd invoice no INV-999,100,2026-01-02\n')
        result = inspect(self.db, inv, bank)
        self.assertFalse(result['matches'])
        self.assertIn('different invoice', result['conflicts'][0]['reason'])

    def test_unpaid_partially_settled_and_fully_settled_classification(self):
        from decimal import Decimal
        from matching import confirm_allocation
        inv, bank = self.ingest(
            'INV-101,Acme,100,2026-01-01\nINV-102,Beta,100,2026-01-01\nINV-103,Gamma,100,2026-01-01\n',
            'TX1,INV101,100,2026-01-02\nTX2,INV102,40,2026-01-02\nTX3,INV102,60,2026-01-03\n',
        )
        inv_ids = [r[0] for r in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (inv,))]
        bank_ids = [r[0] for r in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (bank,))]
        confirm_allocation(self.db, inv_ids[0], bank_ids[0], '100')
        confirm_allocation(self.db, inv_ids[1], bank_ids[1], '40')
        result = inspect(self.db, inv, bank)
        ineligible_ids = {item['id']: item['reasons'] for item in result['ineligible']}
        self.assertIn(inv_ids[0], ineligible_ids)
        self.assertIn('Already allocated', ineligible_ids[inv_ids[0]])
        self.assertNotIn(inv_ids[1], ineligible_ids)
        self.assertNotIn(inv_ids[2], ineligible_ids)
        eligible_inv = {item['id']: item for item in result['eligible']['invoice']}
        self.assertEqual(eligible_inv[inv_ids[1]]['settlement_status'], 'partially settled')
        self.assertEqual(eligible_inv[inv_ids[1]]['amount'], Decimal('60.00'))
        self.assertEqual(eligible_inv[inv_ids[2]]['settlement_status'], 'unsettled')
        self.assertEqual(eligible_inv[inv_ids[2]]['amount'], Decimal('100.00'))
        self.assertEqual(len(result['matches']), 1)
        self.assertEqual((result['matches'][0]['invoice']['id'], result['matches'][0]['bank']['id']), (inv_ids[1], bank_ids[2]))


if __name__ == '__main__':
    unittest.main()
