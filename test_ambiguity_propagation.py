import json
import unittest
from unittest.mock import patch
from ai_allocation import run
from allocation_balances import balances
from matching import confirm_allocation_group
from test_allocation_intelligence import AllocationIntelligenceTests


class AmbiguityPropagationTests(AllocationIntelligenceTests):
    test_partial_group_excess_and_rerun_after_reversal = None
    test_consolidated_payment_and_ambiguous_split = None
    test_exceptions_and_user_decisions = None

    def create(self, invoice_count, payments):
        batches = self.datasets([(f'INV-{101+i}','Acme',100,'2026-01-01','INR') for i in range(invoice_count)],
                                [(f'T{i+1}','Acme',desc,amount,'2026-01-02','INR') for i,(desc,amount) in enumerate(payments)])
        inv, bank = [[r[0] for r in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number',(batch,))] for batch in batches]
        return batches, inv, bank

    def pending(self, batches, bank_id):
        self.db.execute('INSERT INTO allocation_review VALUES (?,?,?,?,?,?,?,?,?)',
                        ('pending-id',batches[0],batches[1],None,bank_id,'Unresolved payment',None,json.dumps(['Unresolved reference']),'pending'))
        self.db.commit()

    def execute(self, batches, mode='continue', proposals=None):
        with patch('ai_allocation.model_proposals',return_value=(proposals or [],{'model':'offline','response_id':'r'})):
            return run(self.db,*batches,mode=mode,deterministic=True)

    def test_independent_invoices_not_blocked_by_unreferenced_customer_payment(self):
        batches,_,_=self.create(2,[('INV-101',40),('INV-102',50),('general credit',20)])
        result=self.execute(batches)
        self.assertEqual((len(result['executed']),result['routing']['resolved_without_ai']),(2,2))
        self.assertEqual([x['remaining'] for x in balances(self.db,batches[0])],[60,50])
        self.assertEqual([x['remaining'] for x in balances(self.db,batches[1])],[0,0,20])

    def test_unreferenced_payment_blocks_unique_invoice_when_capacity_competes(self):
        batches,_,_=self.create(1,[('INV-101',60),('general credit',60)])
        result=self.execute(batches)
        self.assertEqual(len(result['executed']),0)
        self.assertEqual(balances(self.db,batches[0])[0]['remaining'],100)

    def test_ai_cannot_choose_winner_when_two_payments_compete(self):
        batches,inv,bank=self.create(1,[('INV-101',60),('INV-101',60)])
        proposal={'invoice_record_id':inv[0],'bank_record_id':bank[0],'reference':'INV-101','amount':'60',
                  'relationship_type':'partial','evidence':['INV-101'],'explanation':'reference',
                  'confidence':'high','inconsistencies':[],'recommendation':'automatic'}
        result=self.execute(batches,proposals=[proposal])
        self.assertEqual(len(result['executed']),0)
        self.assertTrue(result['review'])
        self.assertEqual(balances(self.db,batches[0])[0]['remaining'],100)

    def test_unique_invoice_with_sufficient_capacity_is_independent(self):
        batches,_,_=self.create(1,[('INV-101',40),('general credit',30)])
        result=self.execute(batches)
        self.assertEqual(len(result['executed']),1)
        self.assertEqual(balances(self.db,batches[0])[0]['remaining'],60)

    def test_incomplete_consolidation_holds_shared_invoice_only(self):
        batches,_,_=self.create(3,[('INV-101',40),('INV-103',50),('INV-101/INV-102',30)])
        result=self.execute(batches)
        self.assertEqual(len(result['executed']),1)
        self.assertEqual([x['remaining'] for x in balances(self.db,batches[0])],[100,100,50])
        self.assertEqual(len(result['review']),2)

    def test_pending_transaction_blocks_reuse_in_continue_but_not_fresh(self):
        for mode in ('continue','fresh'):
            with self.subTest(mode=mode):
                self.setUp()
                batches,_,bank=self.create(1,[('INV-101',40)])
                self.pending(batches,bank[0])
                result=self.execute(batches,mode)
                self.assertEqual(len(result['executed']),0 if mode=='continue' else 1)
                self.assertEqual(balances(self.db,batches[0])[0]['remaining'],100 if mode=='continue' else 60)

    def test_pending_transaction_blocks_connected_group_but_not_independent_group(self):
        batches,inv,bank=self.create(3,[('INV-101',40),('INV-103',50),('INV-101/INV-102',30)])
        self.pending(batches,bank[2])
        with self.assertRaisesRegex(ValueError,'dependent transaction'):
            confirm_allocation_group(self.db,[{'invoice_id':inv[0],'bank_id':bank[0],'amount':'40'}])
        self.assertEqual(len(confirm_allocation_group(self.db,[{'invoice_id':inv[2],'bank_id':bank[1],'amount':'50'}])),1)
        self.assertEqual([x['remaining'] for x in balances(self.db,batches[0])],[100,100,50])

    def test_ai_cannot_auto_allocate_transaction_with_pending_unresolved_review(self):
        batches,inv,bank=self.create(1,[('INV-101',40)])
        self.pending(batches,bank[0])
        p={'invoice_record_id':inv[0],'bank_record_id':bank[0],'reference':'INV-101','amount':'40',
           'relationship_type':'partial','evidence':['INV-101'],'explanation':'reference',
           'confidence':'high','inconsistencies':[],'recommendation':'automatic'}
        result=self.execute(batches,proposals=[p])
        self.assertEqual(len(result['executed']),0)
        self.assertTrue(result['review'])
        self.assertEqual(balances(self.db,batches[0])[0]['remaining'],100)

    def test_ai_cannot_override_another_pending_dependent_payment(self):
        batches,inv,bank=self.create(2,[('INV-101',40),('INV-101/INV-102',30)])
        self.pending(batches,bank[1])
        p={'invoice_record_id':inv[0],'bank_record_id':bank[0],'reference':'INV-101','amount':'40',
           'relationship_type':'partial','evidence':['INV-101'],'explanation':'reference',
           'confidence':'high','inconsistencies':[],'recommendation':'automatic'}
        result=self.execute(batches,proposals=[p])
        self.assertEqual(len(result['executed']),0)
        self.assertTrue(any(item.get('bank_record_id')==bank[0] for item in result['review']))
        self.assertEqual([x['remaining'] for x in balances(self.db,batches[0])],[100,100])

    def test_ai_cannot_auto_allocate_unreferenced_payment(self):
        batches,inv,bank=self.create(1,[('general credit',40)])
        p={'invoice_record_id':inv[0],'bank_record_id':bank[0],'reference':'INV-101','amount':'40',
           'relationship_type':'partial','evidence':['general credit'],'explanation':'payment',
           'confidence':'high','inconsistencies':[],'recommendation':'automatic'}
        result=self.execute(batches,proposals=[p])
        self.assertEqual((len(result['executed']),len(result['review'])),(0,1))
        self.assertEqual(balances(self.db,batches[0])[0]['remaining'],100)
