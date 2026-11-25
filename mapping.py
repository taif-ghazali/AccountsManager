"""Conservative column suggestions with visible evidence."""
import re
from datetime import date, datetime

from normalization import CURRENCY_TOKEN
from record_schema import FIELDS, source_label

ALIASES = {
    'invoice_number': ['invoice no', 'inv no', 'invoice number', 'invoice id', 'bill no', 'bill number', 'document id'],
    'counterparty': ['customer', 'customer name', 'client', 'client name', 'supplier', 'supplier name', 'vendor', 'vendor name', 'payer', 'payee', 'account name'],
    'invoice_amount': ['invoice amount', 'invoice value', 'invoice total', 'bill amount', 'total',
                       'total amount', 'amount', 'grand total', 'net receivable'],
    'gross_amount': ['gross amount', 'gross value', 'gross total', 'total including tax', 'tax inclusive total'],
    'subtotal': ['sub total', 'net subtotal', 'total excluding tax', 'tax exclusive total'],
    'credit_adjusted_amount': ['credit adjusted amount', 'total after credits', 'amount after credits'],
    'reported_paid': ['amount paid', 'paid amount', 'paid to date', 'paid', 'paid so far', 'amount settled'],
    'reported_outstanding': ['amount due', 'outstanding', 'outstanding amount', 'outstanding balance', 'balance due', 'open amount'],
    'invoice_date': ['invoice date', 'bill date', 'document date', 'date'],
    'transaction_id': ['transaction id', 'bank transaction id', 'transaction no', 'txn id', 'txn no', 'transaction number', 'bank transaction no', 'bank txn id', 'bank txn ref', 'transaction reference id'],
    'transaction_date': ['transaction date', 'txn date', 'posting date', 'booking date', 'txn dt', 'post date', 'transaction dt', 'trans date', 'date'],
    'signed_amount': ['signed amount', 'transaction amount', 'txn amount', 'amount'],
    'description': ['description', 'bank description', 'transaction description', 'txn description', 'transaction narration', 'narration', 'narrative', 'particulars', 'details', 'memo'],
    'notes': ['notes', 'annotations', 'internal remarks', 'remarks'],
    'debit': ['debit', 'money out', 'debit amt', 'debit amount', 'dr amount', 'dr amt', 'withdrawal', 'withdrawal amount'],
    'credit': ['credit', 'money in', 'credit amt', 'credit amount', 'cr amount', 'cr amt', 'deposit', 'deposit amount'],
    'value_date': ['value dt', 'val date', 'settlement date'],
    'running_balance': ['balance', 'closing balance', 'running bal'],
    'currency': ['currency', 'ccy'],
    'payment_channel': ['payment channel', 'payment rail'],
    'purchase_order': ['customer po', 'po number'],
    'counterparty_tax_id': ['tax id', 'gstin', 'gst registration no'],
    'branch': ['branch location'],
    'duplicate_of_transaction_id': ['duplicate of transaction id', 'duplicate transaction id'],
    'reverses_transaction_id': ['reverses transaction id', 'reversal of transaction id'],
    'remittance_advice': ['remittance advice', 'payment advice'],
    'transaction_status': ['status', 'transaction status', 'payment status', 'bank status'],
    'payer_name': ['payer name', 'remitter name', 'remitter', 'ordering customer', 'sender name'],
    'reference': ['reference', 'reference no', 'payment reference', 'remittance reference', 'transaction reference', 'txn reference', 'txn ref', 'utr', 'utr no', 'po no', 'purchase order', 'cheque no', 'cheque utr ref', 'bank ref'],
}


def header_key(value):
    text = str(value or '').lower().replace('#', ' no ')
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', text).split())


def matching_header(header):
    text = re.sub(rf'\s*[(\[]?(?:{CURRENCY_TOKEN.pattern})[)\]]?\s*$', '', str(header or '').upper())
    text = re.sub(r'\s*[(\[]?[DM]{1,2}[/.-][DM]{1,2}[/.-]Y{2,4}[)\]]?\s*$', '', text)
    return header_key(text)


def suggest_mapping(headers, rows, kind):
    suggestions = {}
    notes = {}
    for field in FIELDS[kind]:
        aliases = {header_key(field), *ALIASES.get(field, [])}
        candidates = [i for i, header in enumerate(headers) if matching_header(header) in aliases]
        reason = 'Recognized column name'
        if not candidates and field in ('invoice_date', 'transaction_date'):
            candidates = []
            for i, header in enumerate(headers):
                # Value inference only for unnamed columns, so due/value dates retain their meaning.
                if header_key(header):
                    continue
                values = [r[i] for r in rows if i < len(r) and r[i] is not None]
                if values and all(isinstance(v, (date, datetime)) for v in values):
                    candidates.append(i)
            reason = 'Excel date values in an unnamed column; check the meaning'
        if len(candidates) == 1:
            index = candidates[0]
            suggestions[field] = source_label(index + 1, headers[index])
            notes[field] = reason
        elif candidates:
            notes[field] = 'Multiple possible columns; choose the correct one'
    # A source column must never silently serve two distinct canonical fields.
    for column in set(suggestions.values()):
        fields = [field for field, selected in suggestions.items() if selected == column]
        if len(fields) > 1:
            for field in fields:
                suggestions.pop(field)
                notes[field] = 'Source column matches multiple fields; choose its meaning'
    if kind == 'bank':
        modes = [('signed_amount',), ('debit', 'credit'), ('unsigned_amount',)]
        present = [group for group in modes if any(field in suggestions for field in group)]
        if len(present) > 1:
            for group in present:
                for field in group:
                    if field in suggestions:
                        suggestions.pop(field)
                        notes[field] = 'Multiple amount representations; select one'
    if kind == 'invoice' and 'invoice_amount' not in notes and 'gross_amount' in suggestions:
        # A standalone gross total can also be the document's only face amount.
        suggestions['invoice_amount'] = suggestions.pop('gross_amount')
        notes['invoice_amount'] = notes.pop('gross_amount')
    return suggestions, notes


def field_search(fields, query):
    """Match complete search tokens against canonical names and their aliases."""
    terms = header_key(query).split()
    if not terms:
        return list(fields)
    matches = []
    for field in fields:
        phrases = [header_key(field), *(header_key(alias) for alias in ALIASES.get(field, []))]
        if any(all(any(word.startswith(term) for word in phrase.split()) for term in terms) for phrase in phrases):
            matches.append(field)
    return matches
