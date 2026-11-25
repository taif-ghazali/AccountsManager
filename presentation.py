"""Customer-facing formatting without changing persisted values."""
from datetime import date
from decimal import Decimal, InvalidOperation
from record_schema import MONEY_FIELDS


def field_label(field):
    return field.replace('_', ' ').title().replace(' Id', ' ID')


def mapping_review(mapping, analysis):
    rows = []
    for field, column in mapping.items():
        detected = analysis.get('mapping', {}).get(field) == column
        confidence = analysis.get('field_confidence', {}).get(field)
        issues = [issue['message'] for issue in analysis.get('issues', [])
                  if issue['field'] == field and issue['severity'] != 'informational']
        reason = ' '.join(issues) or analysis.get('notes', {}).get(field, '')
        if not detected:
            review = 'User selected'
        elif issues or confidence == 'low':
            review = 'Needs review'
        elif confidence == 'medium':
            review = 'Suggested'
        elif analysis.get('mapping_origins', {}).get(field) == 'ai' or (analysis.get('model') and field not in analysis.get('mapping_origins', {})):
            review = 'AI suggested'
        else:
            review = 'Automatically resolved'
        origin = analysis.get('mapping_origins', {}).get(field)
        source = ('User selected' if not detected else
                  'AI suggested' if origin == 'ai' or (origin is None and analysis.get('model')) else 'Deterministic')
        rows.append({'LedgerLens field': field_label(field), 'Excel column': column,
                     'Source': source, 'Review': review,
                     'Details': reason if detected else 'Mapping changed by user'})
    return rows


def display_value(field, value):
    if value is None:
        return ''
    if field in MONEY_FIELDS:
        try:
            return format(Decimal(value), ',f')
        except (InvalidOperation, ValueError):
            return str(value)
    if field.endswith('_date'):
        try:
            return date.fromisoformat(value).strftime('%d %b %Y')
        except (ValueError, TypeError):
            return str(value)
    return str(value)


def validation_message(diagnostic):
    field = diagnostic.get('field', 'record')
    label = field_label(field)
    message = diagnostic.get('message', 'Review this value.')
    if diagnostic.get('code') in ('balance_mismatch', 'narration_direction'):
        return f'{label} · {message} Review the original statement and transaction details.'
    if field in MONEY_FIELDS:
        action = 'Check the amount and its currency. Correct the field below when it requires attention.'
        impact = 'A valid amount is needed for reliable financial totals.'
    elif field.endswith('_date'):
        action = 'Check the date and enter an unambiguous value when correction is needed.'
        impact = 'The date affects when this record is recognized.'
    elif field == 'currency':
        action = 'Check the currency and correct the field when needed.'
        impact = 'Amounts need a known currency.'
    elif field == 'direction':
        action = 'Choose receivable or payable in the import settings.'
        impact = 'Direction identifies which party owes the money.'
    else:
        action = 'Review the source row and selected columns.'
        impact = 'This information affects how the record is interpreted.'
    if diagnostic.get('severity') == 'informational':
        return f'{label} · {message}'
    return f'{label} · {message} {impact} {action}'
