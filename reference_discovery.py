"""Indexed, conservative invoice-reference discovery over imported bank text."""
import re
import unicodedata
from collections import defaultdict


def normalize(value):
    return ''.join(c for c in unicodedata.normalize('NFKC', str(value or '')).casefold() if c.isalnum())


def _deletions(value):
    return {value[:i] + value[i + 1:] for i in range(len(value))}


def _distance_one(a, b):
    if abs(len(a) - len(b)) > 1 or a == b:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    if len(a) > len(b):
        a, b = b, a
    return any(b[:i] + b[i+1:] == a for i in range(len(b)))


def reference_fields(bank):
    """Only inspect mapped reference fields or source columns with reference-bearing headings."""
    data = bank.get('normalized', {})
    result = {k: str(data[k]) for k in ('narration', 'description', 'reference', 'transaction_id', 'remittance_reference', 'utr', 'payer_remarks') if data.get(k)}
    for key, value in (bank.get('source_values') or {}).items():
        if re.search(r'remittance[ _-]*advice|payment[ _-]*advice', str(key), re.I):
            continue
        if value is not None and re.search(r'(narrat|descript|reference|remit|\butr\b|remark|payment.*detail)', str(key), re.I):
            result['source:' + str(key)] = str(value)
    return result


class ReferenceIndex:
    def __init__(self, invoices):
        self.exact = defaultdict(set)
        self.numeric = defaultdict(set)
        self.deletions = defaultdict(set)
        self.values = {}
        self.prefixes = set()
        for invoice in invoices:
            raw = invoice.get('normalized', {}).get('invoice_number')
            key = normalize(raw)
            if not key or len(key) < 4:
                continue
            rid = invoice['record_id']
            self.values[rid] = str(raw)
            prefix = re.match(r'^\s*([^\W\d_]{2,})[\W_]*\d{3,}', str(raw), re.UNICODE)
            if prefix:
                self.prefixes.add(prefix.group(1).casefold())
            self.exact[key].add(rid)
            # Long numbers are useful for detecting omitted prefixes, but are never
            # strong enough on their own to authorize automatic allocation.
            for number in re.findall(r'\d{4,}', unicodedata.normalize('NFKC', str(raw))):
                self.numeric[number].add(rid)
            if len(key) >= 6 and len(key) <= 80:
                for variant in _deletions(key):
                    self.deletions[variant].add(key)

    def unrecognized(self, bank):
        found = []
        if not self.prefixes:
            return found
        pattern = re.compile(r'(?<!\w)(?:' + '|'.join(re.escape(p) for p in sorted(self.prefixes, key=len, reverse=True)) + r')[\W_]*\d{3,}(?!\w)', re.I)
        for field, value in reference_fields(bank).items():
            for match in pattern.finditer(value):
                if normalize(match.group()) not in self.exact:
                    found.append({'field': field, 'excerpt': match.group()})
        return found

    def discover(self, bank):
        candidates = {}
        rank = {'exact': 0, 'normalized': 1, 'inferred': 2, 'fuzzy': 3}
        def add(rid, kind, field, excerpt, collision=False):
            entry = {'invoice_record_id': rid, 'invoice_identifier': self.values[rid],
                     'match': kind, 'field': field, 'excerpt': excerpt, 'collision': collision}
            old = candidates.get(rid)
            if old is None or rank[kind] < rank[old['match']]:
                candidates[rid] = entry
            elif old and collision:
                old['collision'] = True
        for field, value in reference_fields(bank).items():
            # Join adjacent alphanumeric tokens to find split identifiers; retain
            # token boundaries so IDs inside a longer identifier are not promoted.
            tokens = list(re.finditer(r'[^\W_]+', unicodedata.normalize('NFKC', value), re.UNICODE))
            for start in range(len(tokens)):
                word = ''
                for end in range(start, min(start + 6, len(tokens))):
                    word += tokens[end].group().casefold()
                    if len(word) > 80:
                        break
                    excerpt = value[tokens[start].start():tokens[end].end()]
                    ids = self.exact.get(word, set())
                    for rid in ids:
                        kind = 'exact' if excerpt == self.values[rid] else 'normalized'
                        add(rid, kind, field, excerpt, len(ids) > 1)
                    if start == end:
                        for number in re.findall(r'\d{4,}', word):
                            for rid in self.numeric.get(number, ()):
                                add(rid, 'inferred', field, excerpt, len(self.numeric[number]) > 1)
                    if len(word) >= 6:
                        possible = set(self.deletions.get(word, ()))
                        for variant in _deletions(word):
                            possible.update(self.deletions.get(variant, ()))
                            if variant in self.exact:
                                possible.add(variant)
                        for key in possible:
                            if _distance_one(key, word):
                                for rid in self.exact[key]:
                                    add(rid, 'fuzzy', field, excerpt, len(self.exact[key]) > 1)
        return sorted(candidates.values(), key=lambda x: (rank[x['match']], x['invoice_record_id']))
