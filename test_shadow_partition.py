import unittest
from pathlib import Path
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

    def cases(self, invoices, transactions):
        invoice = import_excel(self.db, ('Invoice,Party,Amount,Date\n' + invoices).encode(), 'case-invoices.csv', 'CSV', 1,
            {'invoice_number':'1: Invoice','counterparty':'2: Party','invoice_amount':'3: Amount','invoice_date':'4: Date'},
            'invoice', 'INR', 'receivable')
        bank = import_excel(self.db, ('ID,Party,Description,Amount,Date,Advice\n' + transactions).encode(), 'case-bank.csv', 'CSV', 1,
            {'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description','signed_amount':'4: Amount',
             'transaction_date':'5: Date','remittance_advice':'6: Advice'}, 'bank', 'INR', None)
        return plan_shadow(self.db, invoice, bank)

    def test_incidental_fuzzy_retained_but_not_a_dependency(self):
        p = self.cases('INV-001,Acme,100,2026-01-01\nINV-002,Beta,100,2026-01-01\n',
                       'T1,Acme,INV-001,100,2026-01-02,\n')
        self.assertTrue(any(e['type'] == 'reference_candidate' and e['evidence']['match'] == 'fuzzy' for e in p['graph']['edges']))
        self.assertTrue(any(d['type'] == 'reference_candidate' and d['decision'] == 'EXCLUDE' and 'Incidental' in d['reason'] for d in p['dependency_decisions']))
        self.assertEqual(sorted(len(g['record_ids']) for g in p['groups']), [1,2])

    def test_independent_advice_claim_holds_competing_candidates(self):
        p = self.cases('INV-001,Acme,100,2026-01-01\nINV-002,Beta,100,2026-01-01\n',
                       'T1,Acme,INV-001,100,2026-01-02,INV-002\n')
        self.assertEqual(len(p['groups']), 1)
        self.assertEqual(p['groups'][0]['partition_status'], 'held')
        self.assertTrue(any(e.get('independent_advice_claim') for e in p['graph']['edges']))

    def test_numeric_inference_and_cross_customer_exact_are_held(self):
        p = self.cases('INV-1234,Acme,100,2026-01-01\n', 'T1234,Beta,unreferenced,100,2026-01-02,\n')
        self.assertTrue(any(d['type'] == 'reference_candidate' and d['decision'] == 'HOLD' for d in p['dependency_decisions']))
        p = self.cases('INV-1235,Acme,100,2026-01-01\n', 'T8,Beta,INV-1235,100,2026-01-02,\n')
        self.assertEqual(p['groups'][0]['partition_status'], 'held')
        self.assertTrue(any(e['type'] == 'reference_candidate' and e['category'] == 'conditional' for e in p['graph']['edges']))

    def test_many_to_many_and_shared_capacity_stay_together(self):
        p = self.cases('INV-101,Acme,100,2026-01-01\nINV-102,Acme,100,2026-01-01\n',
                       'T1,Acme,INV-101/INV-102,150,2026-01-02,\nT2,Acme,INV-101/INV-102,150,2026-01-03,\n')
        self.assertEqual([len(g['record_ids']) for g in p['groups']], [4])
        self.assertTrue(any('capacity' in b['reason'] for b in p['groups'][0]['blockers']))

    def test_partial_and_advance_payments_share_invoice(self):
        p = self.cases('INV-111,Acme,100,2026-01-15\n',
                       'T1,Acme,INV-111,40,2026-01-01,\nT2,Acme,INV-111,60,2026-02-01,\n')
        self.assertEqual([len(g['record_ids']) for g in p['groups']], [3])
        self.assertEqual(sum(d['decision'] == 'INCLUDE' and d['type'] == 'reference_candidate' for d in p['dependency_decisions']), 2)

    def test_all_relationships_have_one_of_two_categories_and_reasons(self):
        p = plan_shadow(self.db, self.invoice, self.bank)
        self.assertTrue(all(e['category'] in ('strong','conditional') for e in p['graph']['edges']))
        self.assertTrue(all(d['decision'] in ('INCLUDE','EXCLUDE','HOLD') and d['reason'] for d in p['dependency_decisions']))

    def test_duplicate_invoice_identifiers_and_duplicate_transactions_are_held(self):
        p = self.cases('INV-111,Acme,100,2026-01-01\nINV-111,Acme,100,2026-01-01\n',
                       'T1,Acme,INV-111,30,2026-01-02,\nT1,Acme,INV-111,30,2026-01-03,\n')
        self.assertTrue(any('Colliding invoice' in b['reason'] for g in p['groups'] for b in g['blockers']))
        self.assertTrue(any(d['type'] == 'shared_transaction_identifier' and d['decision'] == 'HOLD' for d in p['dependency_decisions']))

    def test_unrecognized_advice_blocks_reference_precedence(self):
        p = self.cases('INV-111,Acme,100,2026-01-01\nINV-112,Beta,100,2026-01-01\n',
                       'T1,Acme,INV-111,100,2026-01-02,INV-999\n')
        self.assertTrue(any('Unrecognized invoice references in remittance advice' in b['reason'] for b in p['graph']['blockers']))
        self.assertTrue(any(d['type'] == 'reference_candidate' and d['decision'] == 'HOLD' for d in p['dependency_decisions']))

    def test_weak_and_capacity_holds_are_visible_without_transitive_merges(self):
        p = self.cases('INV-001,Acme,100,2026-01-01\nINV-002,Acme,100,2026-01-01\nINV-003,Acme,100,2026-01-01\n',
                       'T1,Acme,unreferenced,100,2026-01-02,\nT2,Acme,unreferenced,100,2026-01-02,\n')
        self.assertEqual([len(g['record_ids']) for g in p['groups']], [1] * 5)
        boundary = p['boundary_dependencies']
        self.assertTrue(any(d['type'] == 'possible_shared_capacity' for d in boundary))
        self.assertTrue(all(d['decision'] == 'HOLD' and not d['connects'] for d in boundary))
        for d in boundary:
            edge = p['graph']['edges'][d['edge_index']]
            self.assertEqual((edge['source'], edge['target'], edge['type']), (d['source'], d['target'], d['type']))
            self.assertEqual(sum(d in g['dependencies'] for g in p['groups']), 2)

    def test_explicit_unverified_claim_is_held_and_connected(self):
        p = self.cases('INV-1235,Acme,100,2026-01-01\n', 'T8,Beta,INV-1235,100,2026-01-02,\n')
        claim = next(d for d in p['dependency_decisions'] if d['type'] == 'reference_candidate' and d['connects'])
        self.assertEqual(claim['decision'], 'HOLD')
        self.assertEqual(len(p['groups']), 1)

    def test_fuzzy_candidate_is_an_inspectable_boundary(self):
        p = self.cases('INV-1235,Acme,100,2026-01-01\nINV-1236,Acme,100,2026-01-01\n',
                       'T8,Beta,INV-1235,100,2026-01-02,\n')
        weak = [d for d in p['boundary_dependencies'] if d['type'] == 'reference_candidate'
                and p['graph']['edges'][d['edge_index']]['evidence']['match'] == 'fuzzy']
        self.assertTrue(weak)
        self.assertEqual(sorted(len(g['record_ids']) for g in p['groups']), [1, 2])

    def test_repeated_planning_is_deterministic(self):
        self.assertEqual(plan_shadow(self.db, self.invoice, self.bank), plan_shadow(self.db, self.invoice, self.bank))

    def test_complete_mapping_preserves_expected_pairs(self):
        from benchmark_shadow import benchmark
        result = benchmark(Path(__file__).parent / 'LedgerLens_V2_Bigger_Badder_Better')
        self.assertEqual(result['expected_pairs'], 730)
        self.assertEqual(result['expected_pairs_discovered'], 730)
        self.assertEqual(result['expected_pairs_in_same_group'], 730)
        self.assertEqual(result['missing_expected_pairs'], [])
        self.assertEqual(result['separated_expected_pairs'], [])
