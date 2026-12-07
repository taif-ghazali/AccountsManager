from m35_pilot import digest, financially_possible, request_details, select_requests, unresolved_competitors, normalize_pilot_response
import pytest


def payload(transaction='T1', payment_date='2026-01-02', currency='INR'):
    import json
    content = {'date_window': {'lookback_days': 30, 'lookahead_days': 180},
               'permitted_ids': {'transactions': ['b1']},
               'invoices': [{'record_id': 'i1', 'invoice_number': 'INV-1001', 'currency': 'INR',
                             'invoice_date': '2026-01-01', 'direction': 'receivable'}],
               'transactions': [{'record_id': 'b1', 'transaction_id': transaction, 'signed_amount': '50',
                                 'remaining': '50', 'currency': currency, 'transaction_date': payment_date,
                                 'reference_candidates': [{'invoice_record_id': 'i1', 'match': 'exact', 'collision': False}],
                                 'evidence_consistency': {'problems': []}}]}
    return {'model': 'fixture', 'messages': [{'role': 'system', 'content': 'instructions'},
                                              {'role': 'user', 'content': json.dumps(content)}]}


def test_selection_excludes_hard_financial_failures_and_repeated_transactions():
    good = payload()
    out_of_window = payload('T2', '2027-01-01')
    mismatch = payload('T3', currency='USD')
    candidates = [{'request': p, 'request_sha256': digest(p), 'details': request_details(p)}
                  for p in (out_of_window, mismatch, good, good)]
    assert not financially_possible(out_of_window)
    assert not financially_possible(mismatch)
    assert [c['details']['transaction_ids'] for c in select_requests(candidates)] == [['T1']]


def test_request_hash_depends_on_reviewed_content():
    one = payload()
    another = payload('T2')
    assert digest(one) == digest(one)
    assert digest(one) != digest(another)


def test_omitted_competing_payment_blocks_group_validation():
    entries = [{'bank_id': 'b1', 'invoice_id': 'i1', 'amount': '50'}]
    report = {'dependency_evaluations': [], 'dependency_decisions': [
        {'source': 'b1', 'target': 'i1', 'type': 'reference_candidate', 'decision': 'INCLUDE', 'edge_index': 0},
        {'source': 'b2', 'target': 'i1', 'type': 'reference_candidate', 'decision': 'HOLD', 'edge_index': 1}]}
    assert [d['source'] for d in unresolved_competitors(entries, report)] == ['b2']
    report['dependency_evaluations'] = [{'decision': {'edge_index': 1}}]
    assert unresolved_competitors(entries, report) == []


def test_pilot_response_requires_reconciled_unapplied_amount_and_uncertainty():
    proposal = {'bank_record_id': 'b1', 'invoice_record_id': 'i1', 'amount': '30',
                'unapplied_amount': '20', 'uncertainty': 'Other allocation is unknown'}
    assert normalize_pilot_response(payload(), {'proposals': [proposal]}) == {
        'proposals': [{'bank_record_id': 'b1', 'invoice_record_id': 'i1', 'amount': '30'}]}
    with pytest.raises(ValueError, match='do not equal'):
        normalize_pilot_response(payload(), {'proposals': [{**proposal, 'unapplied_amount': '19'}]})
    with pytest.raises(ValueError, match='uncertainty'):
        normalize_pilot_response(payload(), {'proposals': [{**proposal, 'uncertainty': ''}]})
    with pytest.raises(ValueError, match='context-only or unknown'):
        normalize_pilot_response(payload(), {'proposals': [{**proposal, 'bank_record_id': []}]})
    assert normalize_pilot_response(payload(), {'proposals': []}) == {'proposals': []}


def test_fixture_ids_and_provider_requests_are_reproducible():
    import itertools
    import uuid
    from unittest.mock import patch
    from ledger import connect, import_excel
    from staged_orchestration import orchestrate

    def run():
        db = connect(':memory:')
        sequence = itertools.count(1)
        with patch('ledger.uuid.uuid4', side_effect=lambda: uuid.UUID(int=next(sequence))):
            inv = import_excel(db, b'Invoice,Party,Amount,Date\nINV-1001,Acme,100,2026-01-01\n', 'i.csv', 'CSV', 1,
                {'invoice_number': '1: Invoice', 'counterparty': '2: Party', 'invoice_amount': '3: Amount', 'invoice_date': '4: Date'}, 'invoice', 'INR', 'receivable')
            bank = import_excel(db, b'ID,Party,Description,Amount,Date\nT1,Other,INV-1001,100,2026-01-02\n', 'b.csv', 'CSV', 1,
                {'transaction_id': '1: ID', 'payer_name': '2: Party', 'description': '3: Description', 'signed_amount': '4: Amount', 'transaction_date': '5: Date'}, 'bank', 'INR', None)
        captured = []
        def provider(request, *, timeout):
            captured.append(digest(request))
            return {'proposals': []}
        before = db.total_changes
        orchestrate(db, inv, bank, provider=provider, model='fixture')
        assert db.total_changes == before
        db.close()
        return captured

    first = run()
    assert first and run() == first
