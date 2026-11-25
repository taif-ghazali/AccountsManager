import json
import unittest
from unittest.mock import patch
from ai_allocation import run, build_context
from customer_identity import add_alias, revoke_alias, same_customer
from matching import confirm_allocation
from test_allocation_intelligence import AllocationIntelligenceTests


class SafetyIntegrationTests(AllocationIntelligenceTests):
    test_partial_group_excess_and_rerun_after_reversal = None
    test_consolidated_payment_and_ambiguous_split = None
    test_exceptions_and_user_decisions = None

    def run_case(self, narration, reference, third=None, mode='continue'):
        self.setUp()
        db = self.db
        batches = self.datasets([('INV-101','Acme',100,'2026-01-01','INR'), ('INV-102','Acme',100,'2026-01-01','INR')],
                                [('T1','Acme',narration,100,'2026-01-02','INR')])
        inv = db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (batches[0],)).fetchone()[0]
        row = db.execute('SELECT id,normalized,original FROM record WHERE batch_id=?', (batches[1],)).fetchone()
        data = json.loads(row['normalized']); data['reference'] = reference
        original = json.loads(row['original'])
        if third is not None:
            original['Payer Remarks'] = third
        db.execute('UPDATE record SET normalized=?,original=? WHERE id=?', (json.dumps(data),json.dumps(original),row['id'])); db.commit()
        proposal = {'invoice_record_id': inv, 'bank_record_id': row['id'], 'reference': 'INV-101', 'amount': '50',
                    'relationship_type':'partial', 'evidence':['INV-101'], 'explanation':'reference',
                    'confidence':'high','inconsistencies':[],'recommendation':'automatic'}
        with patch('ai_allocation.model_proposals', return_value=([proposal], {'model':'test','response_id':'r'})):
            result = run(db,*batches, mode=mode)
        return result, build_context(db,*batches,30,180)['transactions'][0]

    def test_actual_entry_blocks_conflicting_amounts_and_references(self):
        for narration, reference, third in [
            ('INV-101: 50', 'INV-101: 75', None),
            ('INV-101: 50', 'INV-101: 50', 'INV-101: 75'),
            ('INV-101: 50', 'INV-102: 50', None),
            ('INV-101: 50; INV-102: 50', 'INV-101: 50', None),
            ('INV-101: 50; INV-102', 'INV-101: 50; INV-102', None),
            ('INV-101: USD 50', 'INV-101: INR 50', None)]:
            with self.subTest(narration=narration,reference=reference,third=third):
                result, bank = self.run_case(narration, reference, third)
                self.assertEqual((len(result['executed']),len(result['review'])), (0,1))
                self.assertTrue(bank['evidence_consistency']['problems'])

    def test_fresh_reconciliation_blocks_conflicting_evidence(self):
        result, _ = self.run_case('INV-101: 50', 'INV-101: 75', mode='fresh')
        self.assertEqual((len(result['executed']), len(result['review'])), (0, 1))

    def test_identical_instructions_allow_existing_single_allocation(self):
        result, bank = self.run_case('INV-101: 50','INV-101: 50','INV-101: 50')
        self.assertEqual((len(result['executed']),len(result['review'])),(1,0))
        self.assertFalse(bank['evidence_consistency']['problems'])
        self.assertTrue(any(item['field'] == 'source:Payer Remarks' for item in bank['evidence_consistency']['instructions']))

    def test_alias_revocation_preserves_confirmed_allocation_and_audit(self):
        batches = self.datasets([('INV-101','Apex Industrial Supplies',100,'2026-01-01','INR')],
                                [('T1','Apex Industrial','INV-101',50,'2026-01-02','INR')])
        inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?',(batch,)).fetchone()[0] for batch in batches]
        add_alias(self.db,'Apex Industrial Supplies','Apex Industrial')
        allocation = confirm_allocation(self.db,inv,bank,'50')
        revoke_alias(self.db,'Apex Industrial')
        self.assertFalse(same_customer(self.db,'Apex Industrial Supplies','Apex Industrial'))
        self.assertEqual(self.db.execute('SELECT state FROM allocation WHERE id=?',(allocation,)).fetchone()[0],'confirmed')
        self.assertEqual([r[0] for r in self.db.execute("SELECT action FROM customer_alias_audit WHERE alias_name='Apex Industrial' ORDER BY rowid")], ['added','revoked'])
        with self.assertRaises(ValueError):
            revoke_alias(self.db,'Apex Industrial')
