import pandas as pd
from pathlib import Path
R=Path(__file__).resolve().parent
i=pd.read_csv(R/"invoices.csv"); t=pd.read_csv(R/"bank_transactions.csv")
a=pd.read_csv(R/"ground_truth_allocations.csv"); gi=pd.read_csv(R/"ground_truth_invoices.csv")
gt=pd.read_csv(R/"ground_truth_transactions.csv"); s=pd.read_csv(R/"scenario_catalog.csv")
assert i.invoice_id.is_unique and t.transaction_id.is_unique
assert not a.duplicated(["transaction_id","invoice_id"]).any()
isum=a.groupby("invoice_id").allocation_amount.sum(); tsum=a.groupby("transaction_id").allocation_amount.sum()
assert (isum<=i.set_index("invoice_id").invoice_amount.loc[isum.index]+.005).all()
assert (tsum<=t.set_index("transaction_id").credit_amount.loc[tsum.index]+.005).all()
assert (gi.invoice_id.map(isum).fillna(0).round(2)==gi.expected_allocated_amount.round(2)).all()
assert (gt.transaction_id.map(tsum).fillna(0).round(2)==gt.expected_allocated_amount.round(2)).all()
assert len(i)==500 and len(t)==700 and len(s)>=400
dups=t[t.duplicate_of_transaction_id.fillna("")!=""]
assert all((t.loc[t.transaction_id==r.duplicate_of_transaction_id,"utr"].iloc[0] == r.utr) for _,r in dups.iterrows())
print("PASS",len(i),"invoices",len(t),"transactions",len(s),"scenarios",len(a),"allocation edges")
