import unittest
from unittest.mock import patch
from customer_identity import add_alias, same_customer
from ai_allocation import run
from test_allocation_intelligence import AllocationIntelligenceTests


class CustomerIdentityTests(AllocationIntelligenceTests):
    test_partial_group_excess_and_rerun_after_reversal = None
    test_consolidated_payment_and_ambiguous_split = None
    test_exceptions_and_user_decisions = None

    def test_only_explicit_aliases_match_and_conflicts_are_rejected(self):
        self.assertFalse(same_customer(self.db, 'Apex Industrial Supplies', 'Apex Industrial'))
        add_alias(self.db, 'Apex Industrial Supplies', 'Apex Industrial')
        add_alias(self.db, 'Apex Industrial Supplies', 'APEX IND. SUPPLIES')
        self.assertTrue(same_customer(self.db, 'Apex Industrial Supplies', 'Apex Industrial'))
        self.assertTrue(same_customer(self.db, 'Apex Industrial', 'APEX IND. SUPPLIES'))
        with self.assertRaises(ValueError):
            add_alias(self.db, 'Other Company', 'Apex Industrial')
        self.assertFalse(same_customer(self.db, 'Other Company', 'Apex Industrial'))

    def test_explicit_alias_is_used_by_existing_ai_safeguard(self):
        batches = self.datasets([('INV-2401', 'Apex Industrial Supplies', 100, '2026-01-01', 'INR')],
                                [('T1', 'Apex Industrial', 'INV-2401', 40, '2026-01-02', 'INR')])
        inv, payment = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        p = {'invoice_record_id': inv, 'bank_record_id': payment, 'reference': 'INV-2401', 'amount': '40',
             'relationship_type': 'partial', 'evidence': ['INV-2401'], 'explanation': 'reference',
             'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}
        add_alias(self.db, 'Apex Industrial Supplies', 'Apex Industrial')
        with patch('ai_allocation.model_proposals', return_value=([p], {'model': 'test', 'response_id': 'r'})):
            result = run(self.db, *batches)
        self.assertEqual(len(result['executed']), 1)
