import json, tempfile, unittest
from pathlib import Path
from ledger import connect, import_excel, correct_record
from normalization import normalize

class ValidationTests(unittest.TestCase):
 def record(self, **changes):
  raw={'invoice_number':'A', 'counterparty':'Acme', 'invoice_amount':'100', 'reported_paid':'40', 'reported_outstanding':'60'}
  raw.update(changes)
  return normalize(raw,{x:x for x in raw},'invoice','INR','receivable')
 def test_required_and_financial_rules(self):
  for field in ('invoice_amount',):
   result, errors, _ = self.record(**{field:None})
   self.assertTrue(any(field in e for e in errors))
  self.assertFalse(self.record(invoice_number=None)[1])
  self.assertFalse(self.record(counterparty=None)[1])
  self.assertTrue(self.record(invoice_number=None, counterparty=None)[1])
  for value in ('invalid','NaN','Infinity'):
   self.assertTrue(self.record(invoice_amount=value)[1])
  self.assertFalse([x for x in self.record(reported_outstanding='60.01')[0]['diagnostics'] if x['severity']=='non-critical'])
  for values, message in [({'reported_paid':'120'},'exceeds'),({'reported_outstanding':'120'},'exceeds'),({'invoice_amount':'-1'},'Negative'),({'due_date':'2026-01-01','invoice_date':'2026-02-01'},'precedes')]:
   self.assertTrue(any(message in x['message'] for x in self.record(**values)[0]['diagnostics']))
  result, errors, _ = self.record(invoice_amount='₹1,25,000.50')
  self.assertEqual(result['invoice_amount'],'125000.50')
  self.assertFalse(errors)
 def test_duplicate_revalidated_on_correction(self):
  with tempfile.TemporaryDirectory() as folder:
   db=connect(Path(folder)/'db.sqlite')
   try:
    content=b'Number,Name,Total\nA,Acme,100\na,Other,200\n'
    batch=import_excel(db,content,'x.csv','CSV',1,{'invoice_number':'1: Number','counterparty':'2: Name','invoice_amount':'3: Total'},'invoice','INR','receivable')
    rows=db.execute('select * from record where batch_id=? order by row_number',(batch,)).fetchall()
    for row in rows:
     self.assertTrue(any('identifier appears' in d['message'] for d in json.loads(row['issues'])['diagnostics']))
    correct_record(db,rows[1]['id'],{'invoice_number':'B'})
    for row in db.execute('select issues from record where batch_id=?',(batch,)):
     self.assertFalse(any('identifier appears' in d['message'] for d in json.loads(row['issues'])['diagnostics']))
   finally:
    db.close()
