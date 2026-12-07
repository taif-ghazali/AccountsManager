from decimal import Decimal

import pytest

from canonical_benchmark import score


def truth(tx, invoice, amount):
    return {'transaction_id': tx, 'invoice_id': invoice, 'allocation_amount': amount}


def test_amount_sensitive_scoring_counts_duplicates_and_misses():
    expected = [truth('T1', 'I1', '10'), truth('T2', 'I2', '20'), truth('T3', 'I3', '30')]
    predictions = [('T1', 'I1', Decimal('10.00')), ('T1', 'I1', '10'),
                   ('T2', 'I2', '19'), ('T4', 'I4', '5')]
    result = score(predictions, expected)
    assert (result['correct'], result['false_positives'], result['false_negatives']) == (1, 3, 2)
    assert result['precision'] == 0.25 and result['recall'] == 1 / 3
    assert result['duplicate_relationships'] == 1
    assert {row['transaction_id'] for row in result['missed']} == {'T2', 'T3'}
    assert {row['reason'] for row in result['incorrect']} == {'duplicate', 'wrong_amount', 'unexpected_pair'}


def test_duplicate_or_invalid_truth_is_rejected():
    row = truth('T1', 'I1', '10')
    with pytest.raises(ValueError, match='Duplicate'):
        score([], [row, row])
    with pytest.raises(ValueError, match='invalid'):
        score([], [truth('T1', 'I1', '0')])
    assert score([], [row])['precision'] is None
