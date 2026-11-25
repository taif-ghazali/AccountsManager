import unittest
from unittest.mock import patch
from allocation_balances import balances
from allocation_eligibility import automatic_approval
from ai_allocation import run
from ledger import connect
from matching import confirm_allocation_group
from test_allocation_intelligence import AllocationIntelligenceTests


class GroupPolicyTests(AllocationIntelligenceTests):
    test_partial_group_excess_and_rerun_after_reversal = None
    test_consolidated_payment_and_ambiguous_split = None
    test_exceptions_and_user_decisions = None

    def exercise(self, narrations, payer='Acme', second_party='Acme', mode='continue'):
        batches = self.datasets([('INV-101','Acme',100,'2026-01-01','INR'), ('INV-102',second_party,100,'2026-01-01','INR')],
                                [(f'T{n+1}',payer,text,50,'2026-01-02','INR') for n,text in enumerate(narrations)])
        inv, bank = [[r[0] for r in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number',(batch,))] for batch in batches]
        group_db=connect(':memory:');self.addCleanup(group_db.close);self.db.backup(group_db)
        proposals = []
        for j,b in enumerate(bank):
            for i in range(2):
                amount = '30' if (i+j)%2 == 0 else '20'
                proposals.append({'invoice_record_id':inv[i], 'bank_record_id':b, 'reference':f'INV-10{i+1}',
                    'amount':amount,'relationship_type':'partial','evidence':[f'INV-10{i+1}'],
                    'explanation':'reference','confidence':'high','inconsistencies':[],'recommendation':'automatic'})
        entries=[{'invoice_id':p['invoice_record_id'],'bank_id':p['bank_record_id'],'amount':p['amount']} for p in proposals]
        with patch('ai_allocation.model_proposals',return_value=(proposals,{'model':'test','response_id':'r'})):
            outcome=run(self.db,*batches,mode=mode)
        try:
            result=confirm_allocation_group(group_db,entries)
            group_count=len(result)
        except ValueError:
            group_count=0
        return outcome,group_count,batches,group_db

    def test_three_policy_dimensions_are_separate(self):
        self.assertEqual(automatic_approval([],[],[])['approval'],'automatic')
        decision=automatic_approval([],['ambiguous'],[])
        self.assertTrue(decision['financial_eligible'])
        self.assertFalse(decision['evidence_sufficient'])
        self.assertEqual(decision['approval'],'review')
        self.assertFalse(automatic_approval(['excess'],[],[])['financial_eligible'])

    def test_explicit_one_to_many_both_modes_and_paths(self):
        for mode in ('fresh','continue'):
            with self.subTest(mode=mode):
                self.setUp()
                outcome,count,batches,group_db=self.exercise(['INV-101: 30; INV-102: 20'],mode=mode)
                self.assertEqual((len(outcome['executed']),len(outcome['review']),count),(2,0,2))
                for db in (self.db,group_db):
                    self.assertEqual([x['remaining'] for x in balances(db,batches[0])],[70,80])
                    self.assertEqual(balances(db,batches[1])[0]['remaining'],0)

    def test_many_to_many_group_is_atomic_and_balances_match(self):
        outcome,count,batches,group_db=self.exercise(['INV-101: 30; INV-102: 20','INV-101: 20; INV-102: 30'])
        self.assertEqual((len(outcome['executed']),count),(4,4))
        self.assertEqual([x['remaining'] for x in balances(self.db,batches[0])], [x['remaining'] for x in balances(group_db,batches[0])])

    def test_entry_point_rolls_back_whole_group_if_second_write_fails(self):
        import matching
        original = matching.confirm_allocation
        calls = []
        def fail_second(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise ValueError('simulated write failure')
            return original(*args, **kwargs)
        batches = self.datasets([('INV-101','Acme',100,'2026-01-01','INR'),('INV-102','Acme',100,'2026-01-01','INR')],
                                [('T1','Acme','INV-101: 30; INV-102: 20',50,'2026-01-02','INR')])
        ids = [r[0] for r in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number',(batches[0],))]
        bank = self.db.execute('SELECT id FROM record WHERE batch_id=?',(batches[1],)).fetchone()[0]
        proposals = [{'invoice_record_id': inv, 'bank_record_id': bank, 'reference': f'INV-10{i+1}',
                      'amount': str(amount), 'relationship_type': 'partial', 'evidence': [f'INV-10{i+1}'],
                      'explanation': 'reference', 'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}
                     for i,(inv,amount) in enumerate(zip(ids,[30,20]))]
        with patch('ai_allocation.model_proposals', return_value=(proposals, {'model':'test','response_id':'r'})), \
             patch('matching.confirm_allocation', side_effect=fail_second):
            result = run(self.db,*batches)
        self.assertEqual((len(result['executed']),len(result['review'])), (0,2))
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 0)

    def test_continue_honors_rejection_and_fresh_uses_new_scope(self):
        from allocation_intelligence import decide
        batches = self.datasets([('INV-101','Acme',100,'2026-01-01','INR'),('INV-102','Acme',100,'2026-01-01','INR')],
                                [('T1','Acme','INV-101: 30; INV-102: 20',50,'2026-01-02','INR')])
        ids=[r[0] for r in self.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number',(batches[0],))]
        bank=self.db.execute('SELECT id FROM record WHERE batch_id=?',(batches[1],)).fetchone()[0]
        proposals=[{'invoice_record_id': inv, 'bank_record_id': bank, 'reference': f'INV-10{i+1}',
                    'amount': str(amount), 'relationship_type': 'partial', 'evidence': [f'INV-10{i+1}'],
                    'explanation': 'reference', 'confidence': 'medium', 'inconsistencies': [], 'recommendation': 'review'}
                   for i,(inv,amount) in enumerate(zip(ids,[30,20]))]
        meta={'model':'test','response_id':'r'}
        with patch('ai_allocation.model_proposals',return_value=(proposals,meta)):
            self.assertEqual(len(run(self.db,*batches)['review']),2)
            row=self.db.execute("SELECT id FROM allocation_review WHERE invoice_record_id=? AND status='pending'",(ids[0],)).fetchone()
            decide(self.db,row[0],'rejected')
            for p in proposals:
                p.update(confidence='high',recommendation='automatic')
            self.assertEqual(len(run(self.db,*batches,mode='continue')['executed']),0)
            self.assertEqual(len(run(self.db,*batches,mode='fresh')['executed']),2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM allocation WHERE state='confirmed'").fetchone()[0],2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM allocation_review WHERE status='rejected'").fetchone()[0],1)

    def test_ambiguous_or_cross_customer_never_auto_approves(self):
        for text,party in [('INV-101/INV-102','Acme'),('INV-101: 30; INV-102: 20','Other')]:
            with self.subTest(text=text,party=party):
                self.setUp()
                outcome,count,_,_=self.exercise([text],second_party=party)
                self.assertEqual((len(outcome['executed']),count),(0,0))
                self.assertEqual(len(outcome['review']),2)
