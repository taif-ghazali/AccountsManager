"""CSV adapter exposing the worksheet interface used by XLSX imports."""
import csv
import io


class CSVSheet:
    def __init__(self, rows):
        self.rows = rows
        self.max_row = len(rows)
        self.max_column = max(map(len, rows), default=0)

    def iter_rows(self, min_row=1, max_row=None, values_only=True):
        for row in self.rows[min_row - 1:max_row]:
            yield tuple(row) + (None,) * (self.max_column - len(row))


class CSVBook:
    sheetnames = ['CSV']

    def __init__(self, content):
        if content.startswith((b'\xff\xfe', b'\xfe\xff')):
            encoding = 'utf-16'
        else:
            encoding = 'utf-8-sig'
        try:
            text = content.decode(encoding)
        except UnicodeDecodeError:
            try:
                text = content.decode('cp1252')
            except UnicodeDecodeError:
                raise ValueError('CSV encoding could not be read. Save the file as UTF-8 CSV.') from None
        if '\x00' in text:
            raise ValueError('CSV contains null bytes. Save the file as UTF-8 or UTF-16 with a byte-order mark.')
        if not text.strip():
            raise ValueError('The CSV file is empty.')
        # Infer from the first populated record when uneven rows prevent Sniffer
        # from finding a consistent dialect across the whole file.
        first = next(line for line in text.splitlines() if line.strip())
        try:
            dialect = csv.Sniffer().sniff(text[:65536], delimiters=',;\t|')
        except csv.Error:
            try:
                dialect = csv.Sniffer().sniff(first, delimiters=',;\t|')
            except csv.Error:
                dialect = csv.excel
        reader = csv.reader(io.StringIO(text, newline=''), dialect, strict=True)
        try:
            rows = list(reader)
        except csv.Error as error:
            raise ValueError(f'CSV parsing failed near line {reader.line_num}. {error}') from None
        self.sheet = CSVSheet(rows)

    def __getitem__(self, name):
        if name != 'CSV':
            raise ValueError('The selected CSV sheet is unavailable.')
        return self.sheet

    def close(self):
        pass
