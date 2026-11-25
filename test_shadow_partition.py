import unittest
from unittest.mock import patch

from ledger import import_excel
from shadow_partition import plan_shadow
import test_knowledge_graph


class ShadowPlannerTests(unittest.TestCase):
    setUp = test_knowledge_graph.GraphProjectionTests.setUp

    def test_shared_reference_and_party_stay_together_without_writes_or_calls(self):
        before = self.db.total_changes
        with patch('ai_allocation.model_proposals', side_effect=AssertionError('provider called')):
            plan = plan_shadow(self.db, self.invoice, self.bank)
        self.assertEqual(before, self.db.total_changes)
        self.assertEqual(len(plan['groups']), 1)
        self.assertEqual(set(plan['groups'][0]['record_ids']), {self.inv, self.tx})
        self.assertTrue(any(e['type'] == 'reference_candidate' for e in plan['groups'][0]['dependencies']))
        self.assertGreater(plan['groups'][0]['request_content_characters'], 0)
        self.assertTrue(any('not prove' in message for message in plan['limitations']))

    def test_oversized_component_is_held_intact(self):
        plan = plan_shadow(self.db, self.invoice, self.bank, max_content_chars=1, estimated_token_budget=1)
        self.assertEqual(len(plan['groups']), 1)
        group = plan['groups'][0]
        self.assertEqual(group['partition_status'], 'held')
        self.assertEqual(set(group['record_ids']), {self.inv, self.tx})
        self.assertTrue(any('character budget' in b['reason'] for b in group['blockers']))
        self.assertTrue(any('token budget' in b['reason'] for b in group['blockers']))

    def test_cross_import_reversal_is_a_visible_blocker(self):
        # A matching-account reversal in another import reaches the selected payment.
        original = import_excel(self.db, b'ID,Date,Credit,Debit,Currency,Account,Status,Reverse\nX1,2026-01-02,100,0,INR,A,posted,\n',
            'original.csv', 'CSV', 1, {'transaction_id':'1: ID','transaction_date':'2: Date',
            'credit':'3: Credit','debit':'4: Debit','currency':'5: Currency','bank_account':'6: Account',
            'transaction_status':'7: Status','reverses_transaction_id':'8: Reverse'}, 'bank', 'INR', None)
        import_excel(self.db, b'ID,Date,Credit,Debit,Currency,Account,Status,Reverse\nX2,2026-01-03,0,100,INR,A,reversal,X1\n',
            'reversal.csv', 'CSV', 1, {'transaction_id':'1: ID','transaction_date':'2: Date',
            'credit':'3: Credit','debit':'4: Debit','currency':'5: Currency','bank_account':'6: Account',
            'transaction_status':'7: Status','reverses_transaction_id':'8: Reverse'}, 'bank', 'INR', None)
        plan = plan_shadow(self.db, self.invoice, original)
        self.assertTrue(any('outside selected imports' in b['reason'] for group in plan['groups'] for b in group['blockers']))

    def test_limits_validation(self):
        with self.assertRaises(ValueError):
            plan_shadow(self.db, self.invoice, self.bank, max_content_chars=0)
