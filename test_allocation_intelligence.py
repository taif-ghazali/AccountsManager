import json
import unittest
from unittest.mock import patch
from decimal import Decimal
from allocation_balances import balances
from allocation_intelligence import decide, run
from ledger import connect, import_excel
from matching import deallocate


class AllocationIntelligenceTests(unittest.TestCase):
    def setUp(self):
        # Existing decision tests exercise an authorized reviewer session.
        env = patch.dict('os.environ', {'LEDGERLENS_REVIEWERS':'[{"iss":"https://issuer.test","sub":"reviewer-1"}]'})
        env.start(); self.addCleanup(env.stop)
        session = patch('review_authorization._session_claims', return_value={'iss':'https://issuer.test','sub':'reviewer-1'})
        session.start(); self.addCleanup(session.stop)
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)

    def datasets(self, invoices, payments):
        inv = 'ID,Party,Amount,Date,Currency\n' + ''.join(','.join(map(str, r)) + '\n' for r in invoices)
        bank = 'ID,Party,Narration,Amount,Date,Currency\n' + ''.join(','.join(map(str, r)) + '\n' for r in payments)
        im = {'invoice_number': '1: ID', 'counterparty': '2: Party', 'invoice_amount': '3: Amount', 'invoice_date': '4: Date', 'currency': '5: Currency'}
        bm = {'transaction_id': '1: ID', 'payer_name': '2: Party', 'description': '3: Narration', 'signed_amount': '4: Amount', 'transaction_date': '5: Date', 'currency': '6: Currency'}
        return (import_excel(self.db, inv.encode(), 'i.csv', 'CSV', 1, im, 'invoice', 'INR', 'receivable'),
                import_excel(self.db, bank.encode(), 'b.csv', 'CSV', 1, bm, 'bank', 'INR', None))

    def test_partial_group_excess_and_rerun_after_reversal(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR')],
            [('T1', 'Acme', 'INV-2401', 40, '2026-01-02', 'INR'), ('T2', 'Acme', 'INV-2401', 90, '2026-01-03', 'INR')])
        self.assertEqual(len(run(self.db, *batches)['executed']), 2)
        self.assertEqual(balances(self.db, batches[0])[0]['remaining'], Decimal('0'))
        self.assertEqual(balances(self.db, batches[1])[1]['remaining'], Decimal('30'))
        self.assertFalse(run(self.db, *batches)['executed'])
        row = self.db.execute('SELECT * FROM allocation ORDER BY rowid LIMIT 1').fetchone()
        deallocate(self.db, row['id'], row['invoice_record_id'])
        self.assertFalse(run(self.db, *batches)['executed'])

    def test_consolidated_payment_and_ambiguous_split(self):
        inv = [('INV-2401', 'Acme', 40, '2026-01-01', 'INR'), ('INV-2402', 'Acme', 60, '2026-01-01', 'INR')]
        batches = self.datasets(inv, [('T1', 'Acme', 'INV-2401/INV-2402', 100, '2026-01-02', 'INR')])
        self.assertEqual(len(run(self.db, *batches)['executed']), 2)
        self.assertEqual(len(self.db.execute('SELECT * FROM allocation').fetchall()), 2)
        self.setUp()
        batches = self.datasets(inv, [('T1', 'Acme', 'INV-2401/INV-2402', 70, '2026-01-02', 'INR')])
        self.assertEqual(len(run(self.db, *batches)['review']), 2)
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 0)

    def test_exceptions_and_user_decisions(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR')],
            [('T1', 'Other', 'INV-2401', 40, '2027-01-01', 'INR'), ('T2', 'Acme', 'INV-9999', 10, '2026-01-02', 'INR'),
             ('T3', 'Acme', 'INV-2401', 20, '2026-01-02', 'USD'), ('T4', 'Acme', 'INV-2401', -10, '2026-01-02', 'INR')])
        result = run(self.db, *batches)
        self.assertEqual(len(result['review']), 3)
        self.assertEqual(len(result['rejected']), 1)
        reviews = self.db.execute('SELECT * FROM allocation_review ORDER BY rowid').fetchall()
        self.assertIn('Counterparty mismatch', json.loads(reviews[0]['reasons']))
        self.assertIn('Outside configured date window', json.loads(reviews[0]['reasons']))
        decide(self.db, reviews[0]['id'], 'approved', '25')
        with self.assertRaises(ValueError):
            decide(self.db, reviews[2]['id'], 'approved', '20')
        decide(self.db, reviews[1]['id'], 'rejected')
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 1)
        self.assertFalse(run(self.db, *batches)['executed'])


if __name__ == '__main__':
    unittest.main()
