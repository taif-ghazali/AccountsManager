import unittest
from unittest.mock import patch
from ledger import connect, import_excel
from staged_orchestration import orchestrate
from matching import validate_allocation_group


class DistributionTests(unittest.TestCase):
    def case(self, advice, date='2026-01-05', extra=''):
        db=connect(':memory:')
        self.addCleanup(db.close)
        inv=import_excel(db,b'Invoice,Party,Amount,Date\nINV-1001,Acme,60,2026-01-01\nINV-2002,Acme,40,2026-01-01\n','i.csv','CSV',1,
            {'invoice_number':'1: Invoice','counterparty':'2: Party','invoice_amount':'3: Amount','invoice_date':'4: Date'},'invoice','INR','receivable')
        content=f'ID,Party,Description,Amount,Date,Advice\nT1,Acme,INV-1001/INV-2002,100,{date},{advice}\n'+extra
        bank=import_excel(db,content.encode(),'b.csv','CSV',1,{'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description','signed_amount':'4: Amount','transaction_date':'5: Date','remittance_advice':'6: Advice'},'bank','INR',None)
        before=db.total_changes
        result=orchestrate(db,inv,bank)
        self.assertEqual(db.total_changes,before)
        return [o for o in result['outcomes'] if o['outcome']=='deterministic']

    def test_complete_distribution_keeps_source_and_amounts(self):
        advice='INV-2002:40 INR;INV-1001:INR 60'
        result=self.case(advice)
        self.assertEqual(sorted(float(o['amount']) for o in result),[40,60])
        self.assertTrue(all(o['distribution_evidence']['excerpt']==advice for o in result))

    def test_conflicts_remain_unresolved(self):
        for advice in ['INV-1001:100','INV-1001:60 USD;INV-2002:40','INV-1001:60;INV-1001:40']:
            with self.subTest(advice=advice):
                self.assertFalse(self.case(advice))

    def test_date_and_competing_claim(self):
        advice='INV-1001:60;INV-2002:40'
        self.assertFalse(self.case(advice,'2027-01-01'))
        independent = self.case(advice,extra='T2,Acme,INV-1001,60,2026-01-06,\n')
        self.assertEqual([float(o['amount']) for o in independent], [40])
        self.assertTrue(independent[0]['review_required'])
        self.assertEqual(float(independent[0]['unapplied_payment_for_review']), 60)

    def test_partial_advice_keeps_unapplied_amount_for_review(self):
        result = self.case('INV-1001:60;INV-2002:39')
        self.assertEqual(sorted(float(o['amount']) for o in result), [39, 60])
        self.assertTrue(all(o['proposal_only'] and float(o['unapplied_payment_for_review']) == 1 for o in result))
        one = self.case('INV-1001:60')
        self.assertEqual([float(o['amount']) for o in one], [60])
        self.assertEqual(float(one[0]['unapplied_payment_for_review']), 40)

    def test_conflicting_amount_in_another_field_blocks_partial_advice(self):
        db = connect(':memory:')
        self.addCleanup(db.close)
        inv = import_excel(db, b'Invoice,Party,Amount,Date\nINV-1001,Acme,60,2026-01-01\nINV-2002,Acme,40,2026-01-01\n', 'i.csv', 'CSV', 1,
            {'invoice_number':'1: Invoice','counterparty':'2: Party','invoice_amount':'3: Amount','invoice_date':'4: Date'}, 'invoice','INR','receivable')
        bank = import_excel(db, b'ID,Party,Description,Amount,Date,Advice\nT1,Acme,INV-1001:60/INV-2002:40,100,2026-01-02,INV-1001:60\n', 'b.csv', 'CSV', 1,
            {'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description','signed_amount':'4: Amount','transaction_date':'5: Date','remittance_advice':'6: Advice'}, 'bank','INR',None)
        result = orchestrate(db, inv, bank)
        self.assertFalse([o for o in result['outcomes'] if o['outcome'] == 'deterministic'])

    def test_aggregate_path_generates_joint_proposals(self):
        db = connect(':memory:')
        self.addCleanup(db.close)
        inv = import_excel(db, b'Invoice,Party,Amount,Date\nINV-1001,Acme,60,2026-01-01\nINV-2002,Acme,40,2026-01-01\n', 'i.csv', 'CSV', 1,
            {'invoice_number':'1: Invoice','counterparty':'2: Party','invoice_amount':'3: Amount','invoice_date':'4: Date'}, 'invoice', 'INR', 'receivable')
        bank = import_excel(db, b'ID,Party,Description,Amount,Date,Advice\nT1,Acme,INV-1001/INV-2002,50,2026-01-02,INV-1001:30;INV-2002:20\nT2,Acme,INV-1001/INV-2002,50,2026-01-03,INV-1001:30;INV-2002:20\n', 'b.csv', 'CSV', 1,
            {'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description','signed_amount':'4: Amount','transaction_date':'5: Date','remittance_advice':'6: Advice'}, 'bank', 'INR', None)
        with patch('staged_orchestration.plan_routes', return_value={'edges': []}):
            result = orchestrate(db, inv, bank)
        proposed = [o for o in result['outcomes'] if o['outcome'] == 'deterministic']
        self.assertEqual(sorted(o['amount'] for o in proposed), ['20', '20', '30', '30'])

    def test_partial_and_complete_advice_share_capacity_without_reusing_it(self):
        db = connect(':memory:')
        self.addCleanup(db.close)
        inv = import_excel(db, b'Invoice,Party,Amount,Date\nINV-1001,Acme,60,2026-01-01\nINV-2002,Acme,40,2026-01-01\n', 'i.csv', 'CSV', 1,
            {'invoice_number':'1: Invoice','counterparty':'2: Party','invoice_amount':'3: Amount','invoice_date':'4: Date'}, 'invoice','INR','receivable')
        content = (b'ID,Party,Description,Amount,Date,Advice\n'
                   b'T1,Acme,INV-1001/INV-2002,30,2026-01-02,INV-1001:30\n'
                   b'T2,Acme,INV-1001/INV-2002,50,2026-01-03,INV-1001:30;INV-2002:20\n'
                   b'T3,Acme,INV-1001/INV-2002,20,2026-01-04,INV-2002:20\n')
        bank = import_excel(db, content, 'b.csv', 'CSV', 1,
            {'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description','signed_amount':'4: Amount','transaction_date':'5: Date','remittance_advice':'6: Advice'}, 'bank','INR',None)
        before = db.total_changes
        result = orchestrate(db, inv, bank)
        self.assertEqual(db.total_changes, before)
        self.assertEqual(sorted(float(o['amount']) for o in result['outcomes'] if o['outcome'] == 'deterministic'), [20, 20, 30, 30])
        self.assertTrue(any(e['handling'] == 'assigned_to_other_advice_items' for e in result['itemized_advice_evaluations']))
        proposal = next(o for o in result['outcomes'] if o.get('proposal_only'))
        with self.assertRaisesRegex(ValueError, 'complete explicit distribution'):
            validate_allocation_group(db, [{'invoice_id': proposal['invoice_record_id'],
                                            'bank_id': proposal['bank_record_id'],
                                            'amount': proposal['amount']}], 30, 180, result['scope_id'])
        self.assertEqual(db.total_changes, before)
