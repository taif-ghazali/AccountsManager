import csv,json,time
from pathlib import Path
from decimal import Decimal
from unittest.mock import patch
from ledger import connect
from benchmark_shadow import _import
from ai_allocation import run
p=Path('LedgerLens_V2_Bigger_Badder_Better'); db=connect(':memory:')
i=_import(db,p/'invoices.csv','invoice'); b=_import(db,p/'bank_transactions.csv','bank')
t=time.monotonic()
with patch('ai_allocation.model_proposals',side_effect=AssertionError('provider must not be called')), patch('staged_orchestration.configured_provider',side_effect=ValueError('offline benchmark')):
 result=run(db,i,b,deterministic=True)
elapsed=time.monotonic()-t
actual={}
for r in db.execute("SELECT a.amount_decimal,i.normalized AS invoice,b.normalized AS bank FROM allocation a JOIN record i ON i.id=a.invoice_record_id JOIN record b ON b.id=a.bank_record_id WHERE a.state='confirmed'"):
 iv,bv=json.loads(r['invoice']),json.loads(r['bank']); actual[(bv['transaction_id'],iv['invoice_number'])]=Decimal(r['amount_decimal'])
with (p/'ground_truth_allocations.csv').open(encoding='utf-8-sig',newline='') as f: truth={(r['transaction_id'],r['invoice_id']):Decimal(r['allocation_amount']) for r in csv.DictReader(f)}
correct=sum(truth.get(k)==v for k,v in actual.items())
print(json.dumps({'correct':correct,'incorrect':len(actual)-correct,'missed':len(truth)-correct,'truth_pairs':len(truth),'review_transactions':db.execute("SELECT count(DISTINCT bank_record_id) FROM allocation_review WHERE status='pending'").fetchone()[0],'elapsed_seconds':elapsed,'routing':result['routing']}))
