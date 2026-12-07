"""Offline M3 example: python demo_staged_orchestration.py"""
import json
from ledger import connect, import_excel
from staged_orchestration import orchestrate


def stub(request, *, timeout):
    context = json.loads(request['messages'][1]['content'])
    invoice, bank = context['invoices'][0], context['transactions'][0]
    reference = invoice['invoice_number']
    return {'proposals': [{'invoice_record_id':invoice['record_id'], 'bank_record_id':bank['record_id'],
        'reference':reference, 'amount':'100', 'relationship_type':'reference', 'evidence':[reference],
        'explanation':'The transaction contains the invoice reference; payer identity needs review.',
        'confidence':'medium', 'inconsistencies':['Different payer'], 'recommendation':'review'}]}


def main():
    db = connect(':memory:')
    try:
        invoice = import_excel(db, b'Invoice,Party,Amount,Date\nINV-101,Acme,100,2026-01-01\n', 'invoice.csv', 'CSV', 1,
            {'invoice_number':'1: Invoice','counterparty':'2: Party','invoice_amount':'3: Amount','invoice_date':'4: Date'}, 'invoice','INR','receivable')
        for party in ('Acme', 'Beta'):
            bank = import_excel(db, f'ID,Party,Description,Amount,Date\nT-{party},{party},INV-101,100,2026-01-02\n'.encode(),
                f'{party}.csv', 'CSV', 1, {'transaction_id':'1: ID','payer_name':'2: Party','description':'3: Description',
                'signed_amount':'4: Amount','transaction_date':'5: Date'}, 'bank','INR',None)
            report = orchestrate(db, invoice, bank, provider=stub)
            print(party, json.dumps([{k:v for k,v in o.items() if k in ('outcome','stage','reason','review_required','review_reasons')}
                                     for o in report['outcomes']]))
        print('Committed allocations:', db.execute('SELECT COUNT(*) FROM allocation').fetchone()[0])
    finally:
        db.close()


if __name__ == '__main__':
    main()
