import io,tempfile,unittest
from pathlib import Path
from openpyxl import Workbook
from ledger import detect_header_row, connect, import_excel, table_headers
from record_schema import source_label

class HeaderTests(unittest.TestCase):
 def test_row_one_and_preamble(self):
  book=Workbook();sheet=book.active
  sheet.append(['Invoice Number','Customer Name','Invoice Amount'])
  sheet.append(['A','Acme',100])
  self.assertEqual(detect_header_row(sheet)['row'],1)
  book=Workbook();sheet=book.active
  sheet.append(['Report']);sheet.merge_cells('A1:C1');sheet.append(['Export details']);sheet.append([])
  sheet.append(['Invoice Number','Customer Name','Invoice Amount']);sheet.append(['A','Acme',100])
  found=detect_header_row(sheet)
  self.assertEqual((found['row'],found['confidence']),(4,'high'))
 def test_duplicate_blank_and_source_rows(self):
  book=Workbook();sheet=book.active
  sheet.append(['Title']);sheet.append([]);sheet.append([])
  sheet.append(['Invoice Number','Customer Name','Invoice Amount','Customer Name',None])
  sheet.append(['A','Acme',100,'Other','extra'])
  self.assertEqual(detect_header_row(sheet)['row'],4)
  self.assertEqual(source_label(5,None),'5: Unnamed')
  out=io.BytesIO();book.save(out)
  with tempfile.TemporaryDirectory() as d:
   db=connect(Path(d)/'test.sqlite')
   try:
    batch=import_excel(db,out.getvalue(),'test.xlsx','Sheet',4,{'invoice_number':'1: Invoice Number','counterparty':'2: Customer Name','invoice_amount':'3: Invoice Amount'},'invoice','INR','receivable')
    row=db.execute('select row_number,original from record where batch_id=?',(batch,)).fetchone()
    self.assertEqual(row['row_number'],5)
    self.assertIn('4: Customer Name',row['original'])
   finally: db.close()
 def test_ambiguous_candidates_require_review(self):
  book=Workbook();sheet=book.active
  sheet.append(['Invoice Number','Customer Name','Invoice Amount'])
  sheet.append(['Invoice Number','Customer Name','Invoice Amount'])
  sheet.append(['A','Acme',100])
  self.assertEqual(detect_header_row(sheet)['confidence'],'low')
 def test_reference_workbook(self):
  p=Path(r'C:\Users\Taif Al Ghazali\Downloads\M1_Adversary_Invoices_Set_2.xlsx')
  if not p.exists(): self.skipTest('Reference workbook unavailable')
  from ledger import workbook
  book=workbook(p.read_bytes())
  try:
   sheet=book[book.sheetnames[0]]
   self.assertEqual(detect_header_row(sheet)['row'],4)
   self.assertEqual(table_headers(book,sheet.title,4)[0],'Reference / Voucher')
  finally: book.close()


class HeaderUITests(unittest.TestCase):
 def test_override_rebuilds_schema(self):
  from unittest.mock import patch
  from streamlit.testing.v1 import AppTest
  from ledger import connect
  book=Workbook(); sheet=book.active
  sheet.append(['Title']); sheet.append(['Invoice Number','Customer Name','Invoice Amount'])
  sheet.append(['A','Acme',100]); data=io.BytesIO(); book.save(data)
  upload=io.BytesIO(data.getvalue()); upload.name='sample.xlsx'
  with tempfile.TemporaryDirectory() as directory:
   database=Path(directory)/'test.sqlite'
   with patch('ledger.connect',side_effect=lambda: connect(database)), patch('streamlit.file_uploader',return_value=upload), patch('server_config.groq_config',return_value=('', 'test')), patch('server_config._settings',return_value={}):
    app=AppTest.from_file(str(Path(__file__).with_name('app.py'))).run()
    self.assertEqual(app.number_input[0].value,2)
    self.assertTrue(any('2: Customer Name' in list(x.options) for x in app.selectbox))
    app.number_input[0].set_value(1).run()
    self.assertFalse(app.exception)
    next(x for x in app.selectbox if x.label == 'Record type').set_value('invoice').run()
    self.assertTrue(any('1: Title' in list(x.options) for x in app.selectbox))
