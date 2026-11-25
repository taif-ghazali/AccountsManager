"""Offline deterministic benchmark; ground truth is loaded only after reconciliation."""
import argparse
import csv
import json
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from decimal import Decimal
from openpyxl import load_workbook
from ledger import connect, import_excel
from ai_allocation import run


def import_csv(db, path, kind):
    path = Path(path)
    with path.open(encoding='utf-8-sig', newline='') as f:
        headers = next(csv.reader(f))
    def column(name):
        return f'{headers.index(name)+1}: {name}'
    if kind == 'invoice':
        fields = [('invoice_number','invoice_id'),('counterparty','customer_name'),('invoice_date','invoice_date'),('due_date','due_date'),('invoice_amount','invoice_amount'),('currency','currency')]
        direction = 'receivable'
    else:
        ident = 'bank_transaction_id' if 'bank_transaction_id' in headers else 'transaction_id'
        fields = [('transaction_id',ident),('transaction_date','transaction_date'),('value_date','value_date'),('payer_name','payer_name'),('description','bank_description'),('reference','remittance_reference'),('credit','credit_amount'),('debit','debit_amount'),('currency','currency')]
        direction = None
    mapping = {key:column(header) for key,header in fields}
    return import_excel(db,path.read_bytes(),path.name,'CSV',1,mapping,kind,'INR',direction)


def benchmark(invoice_path, bank_path, truth_path, mode):
    db=connect(':memory:')
    try:
        invoice_batch=import_csv(db,invoice_path,'invoice')
        bank_batch=import_csv(db,bank_path,'bank')
        started=perf_counter()
        # No ground truth is opened before reconciliation; the stub makes no
        # inference and therefore does not score AI-assisted outcomes.
        with patch('ai_allocation.model_proposals', return_value=([], {'model':'offline-stub','response_id':'offline'})):
            result=run(db,invoice_batch,bank_batch,mode=mode,deterministic=True)
        elapsed=perf_counter()-started
        allocated=[]
        for row in db.execute("""SELECT a.amount_decimal, i.normalized AS invoice, b.normalized AS bank
                                 FROM allocation a JOIN record i ON i.id=a.invoice_record_id
                                 JOIN record b ON b.id=a.bank_record_id WHERE a.state='confirmed'"""):
            inv=json.loads(row['invoice']); bank=json.loads(row['bank'])
            allocated.append((bank['transaction_id'],inv['invoice_number'],Decimal(row['amount_decimal'])))
        reviewed_bank_ids = {p['bank_record_id'] for p in result['review'] if p.get('bank_record_id')}
        reviewed_transactions = set()
        for record_id in reviewed_bank_ids:
            row = db.execute('SELECT normalized FROM record WHERE id=?', (record_id,)).fetchone()
            if row:
                reviewed_transactions.add(json.loads(row['normalized']).get('transaction_id'))
        book=load_workbook(truth_path,read_only=True,data_only=True)
        try:
            sheet=book['Ground_Truth_Allocations']
            rows=sheet.iter_rows(values_only=True); headers=next(rows)
            expected={}
            for values in rows:
                item=dict(zip(headers,values))
                bank=item.get('bank_transaction_id') or item.get('transaction_id')
                inv=item.get('invoice_id'); amount=item.get('expected_allocation_amount')
                if bank and inv and amount is not None and Decimal(str(amount)) > 0:
                    expected[(str(bank),str(inv))]=Decimal(str(amount))
            tx_rows=book['Transaction_Check'].iter_rows(values_only=True)
            tx_headers=next(tx_rows)
            expected_review=set()
            for values in tx_rows:
                item=dict(zip(tx_headers,values))
                if str(item.get('expected_disposition','')).strip().upper() in ('MANUAL_REVIEW','REVIEW'):
                    expected_review.add(str(item.get('bank_transaction_id') or item.get('transaction_id')))
        finally:
            book.close()
        actual={(b,i):amount for b,i,amount in allocated}
        correct=sum(pair in expected and amount==expected[pair] for pair,amount in actual.items())
        return {'mode':mode,'provider':'offline stub; no AI inference','routing':result['routing'],
                'expected_edges':len(expected),'correct_edges_and_amounts':correct,
                'missing_edges':len(expected.keys()-actual.keys()),'incorrect_edges':len(actual.keys()-expected.keys()),
                'wrong_amounts':sum(pair in expected and amount != expected[pair] for pair,amount in actual.items()),
                'incorrect_automatic_allocations':sum(pair not in expected or amount != expected[pair] for pair,amount in actual.items()),
                'expected_manual_review_transactions':len(expected_review),
                'correctly_routed_to_manual_review':len(expected_review & reviewed_transactions),
                'duplicate_edges':len(allocated)-len(actual),'confirmed_edges':len(allocated),
                'pending_review_transactions_after_run':db.execute("SELECT count(DISTINCT bank_record_id) FROM allocation_review WHERE status='pending'").fetchone()[0],
                'timings':result['timings'],'elapsed_seconds':elapsed}
    finally:
        db.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--invoices',required=True);parser.add_argument('--bank',required=True);parser.add_argument('--truth',required=True)
    args=parser.parse_args()
    for mode in ('fresh','continue'):
        print(json.dumps(benchmark(args.invoices,args.bank,args.truth,mode)))
