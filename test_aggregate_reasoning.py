from aggregate_reasoning import assess_claims


def test_shared_invoice_capacity_is_aggregated():
    context = {
        'invoices': [{'record_id': 'i', 'balance': {'remaining': '100'}}],
        'transactions': [
            {'record_id': 'a', 'reference_candidates': [{'invoice_record_id': 'i', 'match': 'exact'}],
             'explicit_distribution': {'amounts': {'i': '60'}}},
            {'record_id': 'b', 'reference_candidates': [{'invoice_record_id': 'i', 'match': 'exact'}],
             'explicit_distribution': {'amounts': {'i': '50'}}},
        ],
    }
    result = assess_claims(context)
    assert len(result) == 1
    assert result[0]['explicit_totals']['i'] == '110'
    assert result[0]['review_reasons'][0]['reason'] == 'Aggregate claims exceed remaining capacity'


def test_missing_distribution_remains_reviewable():
    context = {'invoices': [], 'transactions': [
        {'record_id': 'a', 'reference_candidates': [{'invoice_record_id': 'i', 'match': 'exact'}]}
    ]}
    assert assess_claims(context)[0]['review_reasons'][0]['reason'] == 'Complete explicit distribution is unavailable'


def test_exact_capacity_has_no_aggregate_error():
    context = {'invoices': [{'record_id': 'i', 'balance': {'remaining': '100'}}],
               'transactions': [
                   {'record_id': 'a', 'reference_candidates': [{'invoice_record_id': 'i', 'match': 'exact'}],
                    'explicit_distribution': {'amounts': {'i': '60'}}},
                   {'record_id': 'b', 'reference_candidates': [{'invoice_record_id': 'i', 'match': 'normalized'}],
                    'explicit_distribution': {'amounts': {'i': '40'}}},
               ]}
    assert assess_claims(context)[0]['review_reasons'] == []
