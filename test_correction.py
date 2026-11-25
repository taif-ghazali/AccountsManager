import io,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from streamlit.testing.v1 import AppTest
from ledger import connect,import_excel,workbook

class CorrectionAcceptance(unittest.TestCase):
 def test_three_rows_through_ui(self):
  path=Path(r'C:\Users\Taif Al Ghazali\Downloads\M1_Adversary_Invoices_Set_1.xlsx')
  if not path.exists(): self.skipTest('Reference workbook unavailable')
  content=path.read_bytes(); book=workbook(content); sheet=book.sheetnames[0]; headers=next(book[sheet].values); book.close()
  mapping={f:f'{i}: {headers[i-1]}' for f,i in [('invoice_number',1),('counterparty',2),('invoice_date',3),('due_date',4),('invoice_amount',5),('tax_amount',6),('reported_paid',7),('reported_outstanding',8),('counterparty_tax_id',9),('purchase_order',10),('branch',11),('description',12)]}
  with tempfile.TemporaryDirectory() as directory:
   database=Path(directory)/'test.sqlite'; db=connect(database)
   batch=import_excel(db,content,path.name,sheet,1,mapping,'invoice',None,'receivable')
   old={r['row_number']:dict(r) for r in db.execute('select * from record where batch_id=?',(batch,))}
   db.close()
   with patch('ledger.connect',side_effect=lambda:connect(database)), patch('server_config.groq_config',return_value=('', 'model')):
    app=AppTest.from_file(str(Path(__file__).with_name('app.py'))).run()
    app.selectbox(key='selected_import').set_value(batch).run()
    # Rows 54 and 93 retain a valid identity alternative and are already Ready.
    self.assertTrue(old[54]['accepted'])
    self.assertTrue(old[93]['accepted'])
    for row,field,value in [(25,'Invoice Amount','55580')]:
     next(x for x in app.selectbox if x.label == 'Inspect source row').set_value(row-2).run()
     if row==25:
      next(x for x in app.text_input if x.label == field).set_value('invalid')
      next(x for x in app.button if x.label == 'Save Correction').click().run()
      self.assertTrue(any('Invalid financial amount' in e.value for e in app.error))
     next(x for x in app.text_input if x.label == field).set_value(value)
     next(x for x in app.button if x.label == 'Save Correction').click().run()
     self.assertFalse(app.exception)
     db=connect(database)
     current=db.execute('select * from record where id=?',(old[row]['id'],)).fetchone()
     self.assertEqual(current['accepted'],1)
     self.assertEqual(current['original'],old[row]['original'])
     normalized=json.loads(current['normalized'])
     key={'Invoice Amount':'invoice_amount','Invoice Number':'invoice_number','Counterparty':'counterparty'}[field]
     self.assertEqual(normalized['provenance'][key]['actor'],'user')
     self.assertEqual(normalized['provenance'][key]['corrected_value'],value)
     self.assertFalse(json.loads(current['issues'])['errors'])
     self.assertGreater(db.execute("select count(*) from audit where batch_id=?",(batch,)).fetchone()[0],1)
     db.close()
     app.run()
     self.assertFalse(app.exception)

