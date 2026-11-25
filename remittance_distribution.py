"""Compare reference-bearing fields before considering automatic allocation."""
import re
from decimal import Decimal, InvalidOperation
from reference_discovery import ReferenceIndex, reference_fields


def inspect_evidence(bank, index):
    instructions, problems = [], []
    field_maps = []
    for field, value in reference_fields(bank).items():
        fragment = {'normalized': {'narration': value}, 'source_values': {}}
        candidates = index.discover(fragment)
        found = [c for c in candidates if c['match'] in ('exact', 'normalized')]
        field_map = {}
        for candidate in found:
            identifier = candidate['invoice_record_id']
            pattern = r'(?<!\w)' + re.escape(candidate['excerpt']) + r'(?!\w)'
            occurrences = list(re.finditer(pattern, value, re.I))
            if len(occurrences) != 1 or candidate['collision']:
                problems.append('Duplicate or colliding invoice reference')
                continue
            suffix = value[occurrences[0].end():]
            amount_match = re.match(r'\s*[:=]\s*(?:(INR|USD|EUR|GBP|₹|\$|€|£)\s*)?([0-9][0-9,]*(?:\.[0-9]{1,2})?)(?![\w.,])(?:\s*(INR|USD|EUR|GBP|₹|\$|€|£)(?!\w))?', suffix, re.I)
            amount = currency = None
            invalid = bool(re.match(r'\s*[:=]', suffix)) and not amount_match
            if amount_match:
                raw = amount_match.group(2)
                if ',' in raw and not re.fullmatch(r'(?:\d{1,3}(?:,\d{3})+|\d{1,2}(?:,\d{2})*,\d{3})', raw):
                    invalid = True
                try:
                    parsed = Decimal(raw.replace(',', ''))
                    if not parsed.is_finite() or parsed <= 0:
                        invalid = True
                    else:
                        amount = str(parsed)
                except InvalidOperation:
                    invalid = True
                symbols = {'₹':'INR', '$':'USD', '€':'EUR', '£':'GBP'}
                prefix, suffix_currency = amount_match.group(1), amount_match.group(3)
                prefix = symbols.get(prefix, prefix.upper() if prefix else None)
                suffix_currency = symbols.get(suffix_currency, suffix_currency.upper() if suffix_currency else None)
                if prefix and suffix_currency and prefix != suffix_currency:
                    problems.append('Conflicting currencies in an allocation instruction')
                currency = prefix or suffix_currency
                if currency and bank.get('normalized', {}).get('currency') and currency != bank['normalized']['currency']:
                    problems.append('Reference currency conflicts with payment currency')
            if invalid:
                problems.append('Invalid or missing explicit allocation amount')
            entry = {'invoice_record_id': identifier, 'invoice_identifier': candidate['invoice_identifier'],
                     'field': field, 'excerpt': candidate['excerpt'], 'amount': amount, 'currency': currency}
            instructions.append(entry)
            field_map[identifier] = entry
        if index.unrecognized(fragment):
            problems.append('Unrecognized invoice reference in payment evidence')
        if field_map:
            field_maps.append(field_map)
    for i, first in enumerate(field_maps):
        for second in field_maps[i+1:]:
            if set(first) != set(second):
                problems.append('Reference fields identify different or partially overlapping invoices')
            for identifier in first.keys() & second.keys():
                a, b = first[identifier], second[identifier]
                if a['amount'] is not None and b['amount'] is not None and Decimal(a['amount']) != Decimal(b['amount']):
                    problems.append('Reference fields contain conflicting allocation amounts')
                if a['currency'] and b['currency'] and a['currency'] != b['currency']:
                    problems.append('Reference fields contain conflicting currencies')
    if any(len(group) > 1 and any(v['amount'] is not None for v in group.values()) and any(v['amount'] is None for v in group.values()) for group in field_maps):
        problems.append('Multi-invoice distribution has missing allocation amounts')
    return {'instructions': instructions, 'problems': list(dict.fromkeys(problems))}


def parse_distribution(bank):
    """Return a complete explicit distribution only when all fields agree."""
    candidates = [c for c in bank.get('reference_candidates', []) if c['match'] in ('exact', 'normalized')]
    if len(candidates) < 2 or any(c['collision'] for c in candidates) or bank.get('unrecognized_references'):
        return None
    index = ReferenceIndex([{'record_id': c['invoice_record_id'], 'normalized': {'invoice_number': c['invoice_identifier']}} for c in candidates])
    evidence = inspect_evidence(bank, index)
    if evidence['problems']:
        return None
    ids = {c['invoice_record_id'] for c in candidates}
    grouped = {}
    for instruction in evidence['instructions']:
        grouped.setdefault(instruction['field'], {})[instruction['invoice_record_id']] = instruction['amount']
    for field, amounts in grouped.items():
        if set(amounts) == ids and all(amount is not None for amount in amounts.values()):
            return {'field': field, 'amounts': amounts}
    return None
