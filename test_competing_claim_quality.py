from copy import deepcopy

from staged_orchestration import _fully_assigned_fuzzy
from benchmark_claim_quality import advice_items


def test_only_fully_assigned_corroborated_payment_supersedes_fuzzy_candidate():
    bank = {'explicit_distribution': {'amounts': {'i1': '60', 'i2': '40'}},
            'balance': {'remaining': '100'}, 'evidence_consistency': {'problems': []},
            'unrecognized_references': []}
    edge = {'target': 'i3', 'evidence': {'match': 'fuzzy'}}
    refs = [({'decision': 'INCLUDE', 'target': i}, {}) for i in ('i1', 'i2')]
    assert _fully_assigned_fuzzy(bank, edge, refs)
    for change in ('partial', 'unverified', 'independent', 'inferred', 'conflict'):
        b, e, r = deepcopy((bank, edge, refs))
        if change == 'partial':
            b['balance']['remaining'] = '101'
        elif change == 'unverified':
            r[0][0]['decision'] = 'HOLD'
        elif change == 'independent':
            e['independent_advice_claim'] = True
        elif change == 'inferred':
            e['evidence']['match'] = 'inferred'
        else:
            b['evidence_consistency']['problems'].append('conflicting instruction')
        assert not _fully_assigned_fuzzy(b, e, r), change


def test_audit_records_the_item_amount_without_matching_another_identifier():
    text = 'INV-100:INR 60;INV-1000:40'
    assert advice_items(text, 'INV-100') == [
        {'field': 'remittance_advice', 'excerpt': 'INV-100:INR 60', 'amount': '60', 'currency': 'INR'}]
