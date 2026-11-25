"""Canonical fields shared by AI mapping, normalization, and record inspection."""
COMMON = ['external_id', 'counterparty', 'counterparty_account', 'counterparty_tax_id',
          'currency', 'description', 'notes', 'payment_instructions', 'reference',
          'purchase_order', 'project', 'contract', 'payer_name', 'location', 'branch']
FIELDS = {
    'invoice': ['invoice_number', 'document_type', 'invoice_amount', 'gross_amount', 'subtotal',
                'credit_adjusted_amount', 'tax_amount',
                'discount_amount', 'reported_paid', 'reported_outstanding', 'invoice_date',
                'due_date', 'balance_as_of_date', 'payment_terms', 'related_invoice', 'place_of_supply',
                'shipping_address'] + COMMON,
    'bank': ['transaction_id', 'transaction_date', 'value_date', 'signed_amount', 'debit',
             'credit', 'unsigned_amount', 'transaction_type', 'transaction_status', 'duplicate_of_transaction_id', 'reverses_transaction_id', 'remittance_advice', 'bank_account', 'bank_name',
             'running_balance', 'fee_amount', 'payment_channel'] + COMMON,
}
INVOICE_TOTAL_FIELDS = ('invoice_amount', 'gross_amount', 'subtotal', 'credit_adjusted_amount')
MONEY_FIELDS = {*INVOICE_TOTAL_FIELDS, 'tax_amount', 'discount_amount', 'reported_paid',
                'reported_outstanding', 'signed_amount', 'debit', 'credit', 'unsigned_amount',
                'running_balance', 'fee_amount'}
INVOICE_DIRECTIONS = ('receivable', 'payable')
INVOICE_IDENTITY_FIELDS = ('invoice_number', 'reference', 'counterparty', 'external_id')
GROUPS = {
    'Identity and parties': ['invoice_number', 'transaction_id', 'external_id', 'document_type',
                            'direction', 'transaction_direction', 'counterparty', 'counterparty_account', 'counterparty_tax_id',
                            'payer_name', 'bank_account', 'bank_name'],
    'Amounts and currency': ['currency', *INVOICE_TOTAL_FIELDS, 'tax_amount', 'discount_amount',
                            'reported_paid', 'reported_outstanding', 'signed_amount', 'debit', 'credit',
                            'unsigned_amount', 'running_balance', 'fee_amount'],
    'Dates and terms': ['invoice_date', 'due_date', 'balance_as_of_date', 'transaction_date',
                       'value_date', 'payment_terms'],
    'References and context': ['description', 'notes', 'payment_instructions', 'reference',
                               'purchase_order', 'project', 'contract', 'related_invoice',
                               'transaction_type', 'transaction_status', 'duplicate_of_transaction_id', 'reverses_transaction_id', 'remittance_advice', 'payment_channel', 'location', 'branch',
                               'place_of_supply', 'shipping_address'],
}


def source_label(position, header):
    name = 'Unnamed' if header is None or header == '' else header
    return f'{position}: {name}'


def populated_row(values):
    return any(value is not None and str(value).strip() for value in values)


def validate_source_mapping(mapping, kind, labels):
    if any(field not in FIELDS[kind] for field in mapping):
        raise ValueError('The mapping contains an unknown canonical field.')
    if any(column not in labels for column in mapping.values()):
        raise ValueError('The mapping references a column outside the selected header.')
    if len(set(mapping.values())) != len(mapping):
        raise ValueError('A source column can only be assigned to one canonical field.')

    if kind == 'bank':
        modes = int('signed_amount' in mapping) + int(any(field in mapping for field in ('debit', 'credit'))) + int('unsigned_amount' in mapping)
        if modes > 1:
            raise ValueError('Choose one bank amount representation.')


def bank_status_allows_allocation(record):
    """Apply source-status policy without inventing a status for missing values."""
    status = record.get('transaction_status')
    if status is not None and str(status).strip():
        return str(status).strip().casefold() == 'posted'
    provenance = record.get('provenance') or {}
    detail = provenance.get('transaction_status') or {}
    if detail.get('status') == 'corrected':
        source = detail.get('corrected_value')
    else:
        source = detail.get('original_value')
    return source is None or not str(source).strip()
