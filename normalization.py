"""Normalize available facts and escalate only consequential unresolved issues."""
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from bank_validation import direction_issue, narration_signal
from reconciliation import PAYMENT_FIELDS, TOLERANCE, difference, record_basis
from record_schema import FIELDS, INVOICE_DIRECTIONS, INVOICE_IDENTITY_FIELDS, MONEY_FIELDS

SCHEMA_VERSION = 10
BANK_SCHEMA_VERSION = 14
PAYMENT_ZERO_MARKERS = {'NIL', 'ZERO'}
CURRENCY_ALIASES = {'£': 'GBP', '€': 'EUR', '₹': 'INR', 'US$': 'USD', 'A$': 'AUD', 'C$': 'CAD'}
CURRENCY_CODES = 'GBP|USD|EUR|INR|AED|CAD|AUD|JPY|CHF|CNY|NZD|SGD|HKD|SEK|NOK|DKK|ZAR|BRL|MXN|SAR|KWD|BHD'
CURRENCY_TOKEN = re.compile(
    rf'(?<![A-Z])(?:{CURRENCY_CODES})(?![A-Z])|(?<![A-Z])(?:US\$|A\$|C\$)|[₹€£]'
)
NUMERIC_DATE = re.compile(r'(\d{1,2})([/.-])(\d{1,2})\2(\d{4}|\d{2})')


def currency_code(value):
    text = str(value or '').strip().upper()
    text = CURRENCY_ALIASES.get(text, text)
    if not re.fullmatch('[A-Z]{3}', text):
        raise ValueError('Currency is unavailable or ambiguous')
    return text


def embedded_currency(value):
    text = str(value or '').strip().upper()
    matches = {CURRENCY_ALIASES.get(match, match) for match in CURRENCY_TOKEN.findall(text)}
    if len(matches) > 1:
        raise ValueError('Conflicting currencies in amount')
    return next(iter(matches), None)


def amount_currency(value, number_format=None):
    explicit = embedded_currency(value)
    formatted = embedded_currency(number_format) if isinstance(value, (int, float, Decimal)) else None
    if explicit and formatted and explicit != formatted:
        raise ValueError('Amount text and Excel format specify conflicting currencies')
    return explicit or formatted


def money(value):
    text = str(value).strip().upper().replace('\u00a0', ' ').replace('\u202f', ' ')
    sign = ''
    if text.startswith('(') and text.endswith(')'):
        sign, text = '-', text[1:-1].strip()
    if not sign and text.startswith(('-', '+')):
        sign, text = text[0], text[1:].strip()
    token = rf'(?:{CURRENCY_TOKEN.pattern}|\$)'
    text = re.sub(rf'^(?:{token})|(?:{token})$', '', text).strip()
    if not sign and text.startswith(('-', '+')):
        sign, text = text[0], text[1:].strip()
    if ' ' in text:
        if not re.fullmatch(r'\d{1,3}(?: \d{3})+(?:[.,]\d+)?', text):
            raise ValueError('Invalid space grouping in financial amount')
        text = text.replace(' ', '').replace(',', '.')
    if not re.fullmatch(r'(?:\d[\d,.]*|[.]\d+)(?:E[+-]?\d+)?', text):
        raise ValueError('Invalid financial amount')
    text = sign + text
    if ',' in text and '.' in text:
        if text.rfind(',') > text.rfind('.'):
            if not re.fullmatch(r'[+-]?\d{1,3}(?:\.\d{3})+,\d+', text):
                raise ValueError('Unclear numeric separators')
            text = text.replace('.', '').replace(',', '.')
        elif re.fullmatch(r'[+-]?(?:\d{1,3}(?:,\d{3})+|\d{1,2}(?:,\d{2})+,\d{3})\.\d+', text):
            text = text.replace(',', '')
        else:
            raise ValueError('Unclear numeric separators')
    elif ',' in text:
        if re.fullmatch(r'[+-]?\d+,\d{1,2}', text):
            text = text.replace(',', '.')
        elif re.fullmatch(r'[+-]?\d{1,3}(?:,\d{3})+', text) or re.fullmatch(r'[+-]?\d{1,2}(?:,\d{2})+,\d{3}', text):
            text = text.replace(',', '')
        else:
            raise ValueError('Ambiguous comma separator; clarify the amount format')
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise ValueError('Invalid financial amount') from None
    if not amount.is_finite():
        raise ValueError('Amount must be finite')
    if abs(amount.as_tuple().exponent) > 1000:
        raise ValueError('Financial amount has an unsupported exponent')
    return format(amount, f'.{max(2, -amount.as_tuple().exponent)}f')


def payment_zero_marker(field, value):
    return field in PAYMENT_FIELDS and isinstance(value, str) and value.strip().upper() in PAYMENT_ZERO_MARKERS


def money_for_field(field, value):
    return '0.00' if payment_zero_marker(field, value) else money(value)


def date_text(value):
    text = str(value).strip()
    match = re.fullmatch(r'(.+?)[T ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?', text)
    if match:
        # Validate the time before discarding it.
        time_text = text[len(match[1]) + 1:]
        try:
            from datetime import time
            time.fromisoformat(time_text.replace('Z', '+00:00'))
        except ValueError:
            return text
        return match[1]
    return text


def numeric_date_parts(match):
    first, second, year = map(int, match.group(1, 3, 4))
    if len(match[4]) == 2:
        year += 2000 if year <= 68 else 1900
    return first, second, year


def date_order_evidence(value):
    match = NUMERIC_DATE.fullmatch(date_text(value))
    if not match:
        return None
    first, second, year = numeric_date_parts(match)
    try:
        if first > 12:
            date(year, second, first)
            return 'day_first'
        if second > 12:
            date(year, first, second)
            return 'month_first'
    except ValueError:
        pass
    return None


def ambiguous_date(value):
    match = NUMERIC_DATE.fullmatch(date_text(value))
    if not match:
        return False
    first, second, year = numeric_date_parts(match)
    return year > 0 and 1 <= first <= 12 and 1 <= second <= 12 and first != second


def parse_date(value, order=None, excel_epoch=None):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        if excel_epoch is None:
            raise ValueError('Numeric date requires an Excel workbook date system')
        from openpyxl.utils.datetime import from_excel
        from openpyxl.utils.datetime import WINDOWS_EPOCH
        serial = float(value)
        if not 1 <= serial < 2958466 or (excel_epoch == WINDOWS_EPOCH and 60 <= serial < 61):
            raise ValueError('Invalid Excel serial date')
        try:
            return from_excel(serial, epoch=excel_epoch).date().isoformat()
        except (ValueError, OverflowError, AttributeError):
            raise ValueError('Invalid Excel serial date') from None
    text = date_text(value)
    match = NUMERIC_DATE.fullmatch(text)
    if match and order in ('day_first', 'month_first') and ambiguous_date(text):
        first, second, year = numeric_date_parts(match)
        day, month = (first, second) if order == 'day_first' else (second, first)
        return date(year, month, day).isoformat()
    candidates = set()
    if match:
        first, second, year = numeric_date_parts(match)
        for day, month in ((first, second), (second, first)):
            try:
                candidates.add(date(year, month, day).isoformat())
            except ValueError:
                pass
    for fmt in ('%Y-%m-%d', '%Y/%m/%d', '%d/%m/%Y', '%m/%d/%Y', '%d-%m-%Y', '%m-%d-%Y',
                '%d.%m.%Y', '%m.%d.%Y', '%d %b %Y', '%d %B %Y', '%d-%b-%Y', '%d-%B-%Y',
                '%b %d, %Y', '%B %d, %Y', '%d-%b-%y', '%d %b %y', '%b %d %Y', '%B %d %Y'):
        try:
            candidates.add(datetime.strptime(text, fmt).date().isoformat())
        except ValueError:
            pass
    if len(candidates) != 1:
        raise ValueError('Date is ambiguous or invalid')
    return candidates.pop()


def transaction_direction(signed_amount):
    if signed_amount is None:
        return None
    amount = Decimal(signed_amount)
    if amount == 0:
        return None
    return 'outflow' if amount < 0 else 'inflow'


def normalize(raw, mapping, kind, currency, direction, date_orders=None, formats=None,
              currency_basis=None, date_bases=None, conflicting_currency_headers=None, excel_epoch=None,
              reconciliation_policy=None):
    result = dict.fromkeys(FIELDS[kind])
    result.update(schema_version=BANK_SCHEMA_VERSION if kind == 'bank' else SCHEMA_VERSION,
                  provenance={}, diagnostics=[])
    if kind == 'invoice':
        result['direction'] = direction if direction in INVOICE_DIRECTIONS else None
        if result['direction'] is not None:
            result['provenance']['direction'] = {'status': 'inherited', 'source': 'import direction'}
    errors = []

    def diagnostic(field, severity, message, code=None):
        item = {'field': field, 'severity': severity, 'message': message}
        if code:
            item['code'] = code
        result['diagnostics'].append(item)
        if severity == 'critical':
            errors.append(f'{field}: {message}')

    for field, column in mapping.items():
        value = raw.get(column)
        if value is None or str(value).strip() == '':
            if field == 'transaction_status':
                result['provenance'][field] = {'source_column': column, 'original_value': value, 'status': 'missing'}
            continue
        result['provenance'][field] = {'source_column': column, 'original_value': value, 'status': 'supplied'}
        if column in (formats or {}):
            result['provenance'][field]['excel_number_format'] = formats[column]
        try:
            if field in MONEY_FIELDS:
                normalized = money_for_field(field, value)
            elif field.endswith('_date'):
                normalized = parse_date(value, (date_orders or {}).get(field), excel_epoch=excel_epoch)
                if isinstance(value, (int, float, Decimal)) and excel_epoch is not None:
                    result['provenance'][field]['excel_epoch'] = excel_epoch.isoformat()
                if NUMERIC_DATE.fullmatch(date_text(value)) and len(NUMERIC_DATE.fullmatch(date_text(value))[4]) == 2:
                    result['provenance'][field]['year_policy'] = '00-68 means 2000-2068; 69-99 means 1969-1999'
                if (date_orders or {}).get(field) and ambiguous_date(value):
                    result['provenance'][field]['date_order'] = date_orders[field]
                    result['provenance'][field]['basis'] = (date_bases or {}).get(
                        field, 'Unambiguous dates elsewhere in the same source column')
            elif field == 'transaction_status':
                normalized = ' '.join(str(value).split()).casefold()
                normalized = {'reversal entry': 'reversal', 'reversal transaction': 'reversal',
                              'canceled': 'cancelled'}.get(normalized, normalized)
                if normalized not in ('posted', 'pending', 'reversed', 'reversal', 'cancelled'):
                    raise ValueError('Unsupported source transaction status; allocation requires review.')
            elif field == 'currency':
                normalized = currency_code(value)
            else:
                normalized = ' '.join(str(value).split())
            result[field] = normalized
            if str(value) != normalized:
                result['provenance'][field]['status'] = 'normalized'
                message = ('Explicit payment zero marker normalized to zero'
                           if payment_zero_marker(field, value) else 'Source value normalized')
                diagnostic(field, 'informational', message)
        except (ValueError, InvalidOperation) as error:
            severity = 'critical' if field in MONEY_FIELDS or field in ('currency', 'transaction_date', 'transaction_type') else 'non-critical'
            result['provenance'][field]['status'] = 'invalid'
            diagnostic(field, severity, str(error) if isinstance(error, ValueError) else 'Invalid financial amount')

    row_currencies = {}
    currency_conflict = False
    for field, column in mapping.items():
        if field not in MONEY_FIELDS:
            continue
        try:
            explicit = amount_currency(raw.get(column), (formats or {}).get(column))
            if explicit:
                row_currencies[field] = explicit
        except ValueError as error:
            diagnostic(field, 'critical', str(error))
            currency_conflict = True
    if (result['currency'] is None and not currency_conflict
            and not any(x['field'] == 'currency' for x in result['diagnostics'])):
        try:
            if len(set(row_currencies.values())) > 1:
                raise ValueError('Conflicting currencies in monetary columns')
            if row_currencies:
                result['currency'] = next(iter(row_currencies.values()))
                result['provenance']['currency'] = {'status': 'derived', 'sources': list(row_currencies)}
            else:
                if currency is None:
                    raise ValueError('A currency is required')
                result['currency'] = currency_code(currency)
                result['provenance']['currency'] = {'status': 'inherited', 'source': currency_basis or 'import currency'}
        except ValueError as error:
            diagnostic('currency', 'critical', str(error))
    for field, explicit in row_currencies.items():
        if result['currency'] and explicit != result['currency']:
            diagnostic(field, 'critical', f'Amount currency {explicit} conflicts with record currency {result["currency"]}')
    for field, column in mapping.items():
        header_currency = (conflicting_currency_headers or {}).get(column) if field in MONEY_FIELDS else None
        if header_currency and result[field] is not None and header_currency != result['currency']:
            diagnostic(field, 'critical', f'Column currency {header_currency} conflicts with record currency or is unresolved')

    if kind == 'bank':
        # Mapping fields describe the source; downstream records use canonical
        # party and narration fields. Keep the mapped values for traceability.
        if result.get('counterparty') is None and result.get('payer_name') is not None:
            result['counterparty'] = result['payer_name']
            result['provenance']['counterparty'] = {'status': 'derived', 'sources': ['payer_name']}
        result['narration'] = result.get('description')
        if result['narration'] is not None:
            result['provenance']['narration'] = {'status': 'derived', 'sources': ['description']}
        try:
            modes = int('signed_amount' in mapping) + int(any(f in mapping for f in ('debit', 'credit'))) + int('unsigned_amount' in mapping)
            if modes > 1:
                raise ValueError('Choose one bank amount representation')
            if any(f in mapping for f in ('debit', 'credit')):
                if any(result['provenance'].get(field, {}).get('status') == 'invalid' for field in ('debit', 'credit')):
                    raise ValueError('Correct the invalid debit or credit before deriving the transaction amount')
                if result['debit'] is None and result['credit'] is None:
                    raise ValueError('Debit and credit are both unavailable')
                debit, credit = Decimal(result['debit'] or '0'), Decimal(result['credit'] or '0')
                if debit < 0 or credit < 0 or (debit and credit):
                    raise ValueError('Debit/credit values must be nonnegative with only one nonzero side')
                # Only one side contributes. Widen the result scale without Decimal arithmetic
                # rounding a long source amount to the default context precision.
                signed = debit.copy_negate() if debit else credit
                places = max(0, -debit.as_tuple().exponent, -credit.as_tuple().exponent)
                result['signed_amount'] = format(signed, f'.{places}f')
                result['provenance']['signed_amount'] = {'status': 'derived', 'sources': ['credit', 'debit'], 'operation': 'credit minus debit; blank side contributes zero'}
            elif result['unsigned_amount'] is not None:
                amount = Decimal(result['unsigned_amount'])
                transaction_type = (result['transaction_type'] or '').upper()
                signs = {'DR': -1, 'DEBIT': -1, 'CR': 1, 'CREDIT': 1}
                if amount < 0 or transaction_type not in signs:
                    raise ValueError('Amount/type requires a nonnegative amount and DR/CR or Debit/Credit')
                signed = amount.copy_negate() if amount and signs[transaction_type] < 0 else amount
                result['signed_amount'] = format(signed, 'f')
                result['provenance']['signed_amount'] = {'status': 'derived', 'sources': ['unsigned_amount', 'transaction_type']}
        except ValueError as error:
            diagnostic('signed_amount', 'critical', str(error))
        issue = direction_issue(result)
        if issue:
            signal = narration_signal(result['description'])
            field = ('debit' if signal[1] == 'DR' else 'credit') if any(
                name in mapping for name in ('debit', 'credit')) else 'signed_amount'
            zero_amount = result['signed_amount'] is None or Decimal(result['signed_amount']) == 0
            diagnostic(field, 'critical' if zero_amount else 'non-critical', issue, 'narration_direction')
            if zero_amount:
                result['signed_amount'] = None
                result['provenance'].pop('signed_amount', None)
        result['transaction_direction'] = transaction_direction(result['signed_amount'])
        if result['transaction_direction'] is not None:
            result['provenance']['transaction_direction'] = {'status': 'derived', 'sources': ['signed_amount']}
        for field, severity in (('transaction_id', 'non-critical'), ('description', 'informational')):
            if field in mapping and result[field] is None:
                diagnostic(field, severity, 'Mapped source value is missing', 'missing_metadata')
        # Keep the source reference intact and do not suppress existing diagnostics.
        reference = result['reference']
        if (result['transaction_id'] is None and reference
                and reference.casefold() not in {'n/a', 'na', 'none', 'null', 'nil', '-', '--'}):
            result['transaction_id'] = reference
            result['provenance']['transaction_id'] = {
                'status': 'derived', 'sources': ['reference'],
                'operation': 'bank reference used as transaction identifier'}
    required = ['invoice_amount'] if kind == 'invoice' else ['signed_amount', 'transaction_date']
    for field in required:
        if result[field] is None and not any(x['field'] == field and x['severity'] == 'critical' for x in result['diagnostics']):
            diagnostic(field, 'critical', 'Required value is unavailable')
    if kind == 'invoice' and not any(result.get(f) for f in INVOICE_IDENTITY_FIELDS):
        diagnostic('identity', 'critical', 'An invoice number, reference, counterparty, or external ID is required')
    basis = record_basis(result, mapping, kind, reconciliation_policy)
    result['reconciliation_basis'] = basis
    if kind == 'invoice':
        for field in MONEY_FIELDS.intersection(FIELDS['invoice']):
            if result[field] is not None and Decimal(result[field]) < 0:
                diagnostic(field, 'non-critical', 'Negative financial value requires review')
        critical = {item['field'] for item in result['diagnostics'] if item['severity'] == 'critical'}
        if basis['field'] and basis['state'] == 'unavailable' and basis['field'] not in critical:
            diagnostic(basis['field'], 'critical',
                       'Selected reconciliation basis is missing or invalid', 'basis_unavailable')
            critical.add(basis['field'])
        payments = {field: Decimal(result[field]) for field in PAYMENT_FIELDS
                    if result[field] is not None and field not in critical}
        if payments and not basis['field']:
            diagnostic('reconciliation_basis', 'non-critical',
                       f'Reconciliation could not be established. {basis["rationale"]}', 'basis_unresolved')
        elif payments and basis['state'] == 'selected' and not critical.intersection((basis['field'], 'currency')):
            amount = Decimal(basis['value'])
            for field, value in payments.items():
                if amount >= 0 and difference(amount, value) > TOLERANCE:
                    diagnostic(field, 'non-critical', 'Reported value exceeds the reconciliation basis',
                               'reconciliation_exceeds_basis')
            if len(payments) == len(PAYMENT_FIELDS):
                if difference(amount, *(payments[field] for field in PAYMENT_FIELDS)).copy_abs() > TOLERANCE:
                    diagnostic('reconciliation_basis', 'non-critical',
                               'Reported paid and outstanding do not equal the reconciliation basis',
                               'reconciliation_mismatch')
        if result['invoice_date'] and result['due_date'] and result['due_date'] < result['invoice_date']:
            diagnostic('due_date', 'non-critical', 'Due date precedes invoice date')
    if kind == 'invoice' and result['direction'] is None:
        diagnostic('direction', 'critical', 'Invoice direction is required')
    business_fields = [*FIELDS[kind], 'direction' if kind == 'invoice' else 'transaction_direction']
    result['availability'] = {field: 'available' if result[field] is not None else 'unavailable' for field in business_fields}
    return result, errors, []
