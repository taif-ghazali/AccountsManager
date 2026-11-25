"""Inspect currency evidence across every populated row in the selected table."""
from collections import Counter

from normalization import amount_currency, currency_code, embedded_currency, money_for_field
from record_schema import MONEY_FIELDS, populated_row


def inspect_currency(content, sheet, header_row, column, filename=None, mapping=None):
    from ledger import workbook

    book = workbook(content, filename)
    try:
        return inspect_table_currency(book[sheet], header_row, mapping or ({'currency': column} if column else {}))
    finally:
        book.close()


def inspect_table_currency(sheet, header_row, mapping):
    counts, amounts, invalid_amounts = Counter(), Counter(), Counter()
    headers, ambiguous_headers = {}, []
    missing = invalid = needs_fallback = conflicts = 0
    currency_column = mapping.get('currency')
    currency_index = column_index(currency_column) if currency_column else None
    money_columns = {column_index(column): field for field, column in mapping.items() if field in MONEY_FIELDS}
    for column in [*(mapping[field] for field in money_columns.values()), *([currency_column] if currency_column else [])]:
        try:
            code = embedded_currency(column.partition(': ')[2])
            if code:
                headers[column] = code
        except ValueError:
            ambiguous_headers.append(column)
    for cells in sheet.iter_rows(min_row=header_row + 1, values_only=False):
        values = tuple(getattr(cell, 'value', cell) for cell in cells)
        if not populated_row(values):
            continue
        value = values[currency_index] if currency_index is not None and currency_index < len(values) else None
        row_codes = set()
        if value is None or not str(value).strip():
            missing += 1
        else:
            try:
                code = currency_code(value)
                counts[code] += 1
                row_codes.add(code)
            except ValueError:
                invalid += 1
        amount_codes = set()
        unclear = False
        for index, field in money_columns.items():
            if index >= len(cells) or values[index] is None or not str(values[index]).strip():
                continue
            try:
                money_for_field(field, values[index])
            except ValueError:
                invalid_amounts[field] += 1
                continue
            try:
                code = amount_currency(values[index], getattr(cells[index], 'number_format', None))
                if code:
                    amount_codes.add(code)
            except ValueError:
                unclear = True
        amounts.update(amount_codes)
        row_codes.update(amount_codes)
        conflicts += unclear or len(row_codes) > 1
        needs_fallback += not row_codes and not unclear and (value is None or not str(value).strip())

    codes = set(counts) | set(headers.values()) | set(amounts)
    conflicting = len(codes) > 1 or bool(conflicts or ambiguous_headers)
    inferred = next(iter(codes)) if len(codes) == 1 and not conflicting and not invalid else None
    if inferred and counts:
        reason = 'Explicit currency column'
    elif inferred and headers:
        reason = 'Currency specified by ' + ', '.join(headers)
    elif inferred:
        reason = 'Currency shown in monetary values or Excel number formats'
    else:
        reason = None
    ranked = counts.most_common()
    preferred = inferred
    if not preferred and ranked and (len(ranked) == 1 or ranked[0][1] > ranked[1][1]):
        preferred = ranked[0][0]
    return dict(counts=dict(counts), header_currencies=headers, amount_currencies=dict(amounts),
                ambiguous_headers=ambiguous_headers, missing=missing, invalid=invalid, preferred=preferred,
                certain=inferred is not None, inferred=inferred, reason=reason, conflicting=conflicting,
                conflicting_rows=conflicts, needs_fallback=needs_fallback, codes=sorted(codes),
                invalid_amounts=dict(invalid_amounts))


def column_index(column):
    return int(column.split(':', 1)[0]) - 1
