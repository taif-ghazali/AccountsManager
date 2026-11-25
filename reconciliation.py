"""Select reconciliation bases from mapped totals and validate reported balances."""
import re
from collections import Counter
from decimal import Decimal, localcontext

from record_schema import INVOICE_TOTAL_FIELDS

PAYMENT_FIELDS = ('reported_paid', 'reported_outstanding')
TOLERANCE = Decimal('0.01')
# Ratios use all distinct complete observations with differing totals, including
# observations matching no candidate. Thresholds are policy choices, not probabilities.
INFERENCE_THRESHOLDS = {
    'automatic': {'min_observations': 20, 'min_support': 0.90,
                  'min_margin': 0.80, 'max_neither': 0.10},
    'recommended': {'min_observations': 3, 'min_support': 0.75,
                    'min_margin': 0.50, 'max_neither': 0.25},
}


def difference(amount, paid, outstanding=Decimal(0)):
    """Compute paid plus outstanding minus the basis without rounding source precision."""
    with localcontext() as context:
        context.prec = max(len(x.as_tuple().digits) + abs(x.as_tuple().exponent)
                           for x in (amount, paid, outstanding)) + 4
        return paid + outstanding - amount


def is_credit_note(value):
    return bool(re.fullmatch(r'credit[\s_-]+(?:note|memo|memorandum)', str(value or '').strip(), re.I))


def invoice_policy(mapping, confirmed_field=None):
    candidates = [field for field in INVOICE_TOTAL_FIELDS if field in mapping]
    if confirmed_field is not None:
        if confirmed_field not in candidates:
            raise ValueError('Choose a mapped invoice total as the reconciliation basis.')
        return decision(confirmed_field, 'User confirmed this amount as the payment basis.',
                        method='human-confirmed')
    if len(candidates) == 1:
        return decision(candidates[0], 'This is the only mapped invoice total.')
    if not candidates:
        return decision(None, 'No invoice total is mapped.', state='unavailable')

    # Wording must identify the full payment basis. Labels such as "Gross Value",
    # "Subtotal", and "Balance Due" alone do not establish that relationship.
    explicit = []
    for field in candidates:
        header = mapping[field].split(': ', 1)[-1]
        if re.search(r'\b(?:reconciliation basis|payment basis|total payable|payable total|'
                     r'payable subtotal|payable before tax|payable including tax)\b', header, re.I):
            explicit.append(field)
    if len(explicit) == 1:
        return decision(explicit[0], 'The source column explicitly identifies the payment basis.')
    return decision(None, 'Multiple mapped totals could be the payment basis. Confirm which one applies.',
                    state='ambiguous')


def decision(field, rationale, state='selected', method='deterministic'):
    return {'field': field, 'state': state, 'method': method, 'rationale': rationale}


def inspect_invoice_basis(sheet, header_row, mapping, confirmed_field=None):
    """Infer a table policy from repeated, discriminating observations, then freeze it."""
    from normalization import amount_currency, currency_code, embedded_currency, money_for_field

    policy = invoice_policy(mapping)
    if confirmed_field is not None:
        invoice_policy(mapping, confirmed_field)
    if policy['state'] != 'ambiguous' or not all(field in mapping for field in PAYMENT_FIELDS):
        if confirmed_field is not None:
            policy = invoice_policy(mapping, confirmed_field)
            policy['scope'] = 'batch'
        return policy

    candidates = [field for field in INVOICE_TOTAL_FIELDS if field in mapping]
    fields = [*candidates, *PAYMENT_FIELDS]
    indices = {field: int(mapping[field].split(':', 1)[0]) - 1 for field in fields}
    currency_index = int(mapping['currency'].split(':', 1)[0]) - 1 if 'currency' in mapping else None
    type_index = int(mapping['document_type'].split(':', 1)[0]) - 1 if 'document_type' in mapping else None
    try:
        header_currencies = {embedded_currency(mapping[field].split(': ', 1)[-1]) for field in fields} - {None}
    except ValueError:
        if confirmed_field is not None:
            policy = invoice_policy(mapping, confirmed_field)
            policy['scope'] = 'batch'
        return policy
    distinct = set()
    support = Counter()
    types = set()
    observed_currencies = set()
    conflicting_currencies = False
    neither = 0
    for cells in sheet.iter_rows(min_row=header_row + 1, values_only=False):
        try:
            if type_index is not None:
                cell = cells[type_index]
                document_type = str(getattr(cell, 'value', cell) or '').strip().casefold()
                if document_type:
                    types.add(document_type)
                if is_credit_note(document_type):
                    continue
            values = {}
            currencies = set(header_currencies)
            for field, index in indices.items():
                cell = cells[index]
                value = getattr(cell, 'value', cell)
                values[field] = Decimal(money_for_field(field, value))
                code = amount_currency(value, getattr(cell, 'number_format', None))
                if code:
                    currencies.add(code)
            if currency_index is not None:
                cell = cells[currency_index]
                value = getattr(cell, 'value', cell)
                if value is not None and str(value).strip():
                    currencies.add(currency_code(value))
        except (IndexError, ValueError):
            continue
        if len(currencies) > 1:
            conflicting_currencies = True
            continue
        observed_currencies.update(currencies)
        totals = [values[field] for field in candidates]
        if difference(min(totals), max(totals)) <= TOLERANCE:
            continue
        observation = tuple(values.values())
        if observation in distinct:
            continue
        distinct.add(observation)
        matches = [field for field in candidates
                   if difference(values[field], *(values[p] for p in PAYMENT_FIELDS)).copy_abs() <= TOLERANCE]
        if len(matches) == 1:
            support[matches[0]] += 1
        elif not matches:
            neither += 1

    recommendation = None
    semantic_evidence = []
    headers = {field: mapping[field].split(': ', 1)[-1].casefold() for field in fields}
    gross_context = (set(candidates) == {'invoice_amount', 'gross_amount'}
                     and re.search(r'\bgross\b', headers['gross_amount'])
                     and re.search(r'\binvoice\b', headers['invoice_amount'])
                     and re.search(r'\b(paid|settled)\b', headers['reported_paid'])
                     and re.search(r'\b(open|outstanding|balance due)\b', headers['reported_outstanding'])
                     and not any(re.search(r'\b(estimated|estimate|forecast|budget|projected|draft|'
                                           r'previous|prior|credit|net of|excluding tax)\b', header)
                                 for header in headers.values()))
    if gross_context:
        semantic_evidence.append('Distinct invoice and gross totals with reported paid and open balance columns')
    inconsistent = (len(types) > 1 or
                    any(not re.fullmatch(r'(?:sales |purchase )?invoice', value) for value in types) or
                    conflicting_currencies or len(observed_currencies) > 1)
    if support:
        field, count = support.most_common(1)[0]
        total = len(distinct)
        competing = max((support[candidate] for candidate in candidates if candidate != field), default=0)
        support_ratio = count / total
        margin = (count - competing) / total
        neither_ratio = neither / total
        def meets(threshold):
            return (total >= threshold['min_observations'] and support_ratio >= threshold['min_support']
                    and margin >= threshold['min_margin'] and neither_ratio <= threshold['max_neither'])
        if meets(INFERENCE_THRESHOLDS['recommended']):
            recommendation = {'field': field, 'supporting_observations': count,
                              'observation_count': total, 'support_ratio': support_ratio,
                              'margin': margin, 'neither_count': neither,
                              'explanation': f'Only this total reconciles in {count} of {total} distinct '
                                             'complete observations where mapped totals differ.'}
            if (field == 'gross_amount' and gross_context and not inconsistent
                    and meets(INFERENCE_THRESHOLDS['automatic'])):
                policy = decision(field, recommendation['explanation'] + ' Column meanings support a gross payment total.',
                                  method='statistically-inferred')
                policy['confidence'] = 'strong'
    if confirmed_field is not None:
        policy = invoice_policy(mapping, confirmed_field)
        policy['scope'] = 'batch'
    return {**policy, 'evidence': {'distinct_observations': len(distinct),
                                  'exclusive_matches': {field: support[field] for field in candidates},
                                  'neither_count': neither, 'document_types': sorted(types),
                                  'currencies': sorted(observed_currencies),
                                  'inconsistent_structure': inconsistent, 'semantic_evidence': semantic_evidence,
                                  'thresholds': INFERENCE_THRESHOLDS},
            'recommendation': recommendation}


def record_basis(result, mapping, kind, policy=None):
    if kind == 'bank':
        policy = decision('signed_amount', 'The signed transaction amount represents the account movement.')
    else:
        policy = policy or invoice_policy(mapping)
        if policy['method'] != 'human-confirmed' and is_credit_note(result['document_type']):
            if 'credit_adjusted_amount' in mapping:
                policy = decision('credit_adjusted_amount', 'The credit note has a mapped credit-adjusted amount.')
            else:
                policy = invoice_policy(mapping)
    field = policy['field']
    value = result.get(field)
    basis = {**policy, 'source_column': mapping.get(field), 'value': value}
    if kind == 'bank' and value is not None and basis['source_column'] is None:
        sources = result['provenance'][field].get('sources', [])
        basis['source_columns'] = [mapping[source] for source in sources if source in mapping]
    if field and value is None:
        basis.update(state='unavailable', rationale=(
            policy['rationale'] + ' The selected amount is missing or invalid on this row.'))
    return basis
