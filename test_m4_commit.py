import json
from unittest.mock import patch
import pytest
from ledger import connect
import test_allocation_intelligence as fixtures
import m4_commit as m4


@pytest.fixture(autouse=True)
def authenticated_reviewer(monkeypatch):
    import review_authorization
    monkeypatch.setenv('LEDGERLENS_REVIEWERS','[{"iss":"https://issuer.test","sub":"reviewer-1"}]')
    monkeypatch.setattr(review_authorization,'_session_claims',lambda:{'iss':'https://issuer.test','sub':'reviewer-1'})


@pytest.fixture
def ledger():
    fixture = fixtures.AllocationIntelligenceTests(methodName='runTest')
    fixture.setUp()
    m4.setup(fixture.db)
    yield fixture
    fixture.doCleanups()


def scenario(f, many=False):
    invoices = [('INV-101', 'Acme', 100, '2026-01-01', 'INR')]
    banks = [('T1', 'Acme', 'INV-101: 40', 40, '2026-01-02', 'INR')]
    if many:
        invoices.append(('INV-102', 'Acme', 100, '2026-01-01', 'INR'))
        banks = [('T1', 'Acme', 'INV-101: 30; INV-102: 20', 50, '2026-01-02', 'INR'),
                 ('T2', 'Acme', 'INV-101: 20; INV-102: 30', 50, '2026-01-02', 'INR')]
    batches = f.datasets(invoices, banks)
    inv, bank = [[r[0] for r in f.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number', (b,))] for b in batches]
    entries = ([{'invoice_id': inv[i], 'bank_id': bank[j], 'amount': str(a)} for j, i, a in [(0,0,30),(0,1,20),(1,0,20),(1,1,30)]] if many else
               [{'invoice_id': inv[0], 'bank_id': bank[0], 'amount': '40'}])
    return entries


def proposal(f, entries, origin='ai'):
    pid = m4.create(f.db, entries, origin, {'graph': ['synthetic reference']})
    m4.validate(f.db, pid)
    return pid


def test_approval_idempotency_and_partial(ledger):
    pid = proposal(ledger, scenario(ledger))
    with pytest.raises(ValueError, match='approval'):
        m4.commit(ledger.db, pid)
    m4.decide(ledger.db, pid, 'reviewer', True)
    ids = m4.commit(ledger.db, pid)
    assert m4.commit(ledger.db, pid) == ids
    assert ledger.db.execute('SELECT count(*) FROM allocation').fetchone()[0] == 1
    result = m4.review(ledger.db, pid)
    assert result['state'] == 'COMMITTED'
    assert sorted(str(b['remaining']) for b in result['balances']) == ['0.00', '60.00']
    assert json.loads(ledger.db.execute('SELECT evidence FROM allocation_evidence').fetchone()[0])['review']['proposal_id'] == pid


def test_many_to_many_rollback_and_retry(ledger):
    pid = proposal(ledger, scenario(ledger, True), 'deterministic')
    m4.decide(ledger.db, pid, 'reviewer', True)
    original = m4.confirm_allocation
    calls = []
    def fail_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError('injected failure')
        return original(*args, **kwargs)
    with patch('m4_commit.confirm_allocation', side_effect=fail_second):
        with pytest.raises(RuntimeError):
            m4.commit(ledger.db, pid)
    assert ledger.db.execute('SELECT count(*) FROM allocation').fetchone()[0] == 0
    assert m4.review(ledger.db, pid)['state'] == 'FAILED'
    m4.validate(ledger.db, pid)
    m4.decide(ledger.db, pid, 'reviewer', True)
    assert len(m4.commit(ledger.db, pid)) == 4


def test_duplicate_edges_cannot_create_duplicate_allocations(ledger):
    batches = ledger.datasets([('INV-101', 'Acme', 100, '2026-01-01', 'INR')],
                              [('T1', 'Acme', 'INV-101', 100, '2026-01-02', 'INR')])
    invoice, bank = [ledger.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
    entries = [{'invoice_id': invoice, 'bank_id': bank, 'amount': '40'}]
    pid = m4.create(ledger.db, entries * 2, 'deterministic', {'graph': ['duplicate reference']})
    with pytest.raises(ValueError, match='Duplicate allocation relationship'):
        m4.validate(ledger.db, pid)
    assert ledger.db.execute('SELECT count(*) FROM allocation').fetchone()[0] == 0
    assert ledger.db.execute('SELECT count(*) FROM allocation_evidence').fetchone()[0] == 0


def test_group_commit_audit_and_authorized_reversal(ledger, monkeypatch):
    from decimal import Decimal
    from allocation_balances import balances
    from matching import manual_deallocate
    from review_authorization import ReviewAuthorizationError

    entries = scenario(ledger, True)
    pid = proposal(ledger, entries, 'deterministic')
    m4.decide(ledger.db, pid, 'ignored caller identity', True)
    monkeypatch.setattr('review_authorization._session_claims', lambda: None)
    with pytest.raises(ReviewAuthorizationError):
        m4.commit(ledger.db, pid)
    assert ledger.db.execute('SELECT count(*) FROM allocation').fetchone()[0] == 0
    monkeypatch.setattr('review_authorization._session_claims', lambda: {'iss': 'https://issuer.test', 'sub': 'reviewer-1'})
    ids = m4.commit(ledger.db, pid)
    batches = [ledger.db.execute('SELECT batch_id FROM record WHERE id=?', (entries[0][key],)).fetchone()[0]
               for key in ('invoice_id', 'bank_id')]
    assert sorted(Decimal(str(x['remaining'])) for x in balances(ledger.db, batches[0])) == [Decimal('50'), Decimal('50')]
    assert all(Decimal(str(x['remaining'])) == 0 for x in balances(ledger.db, batches[1]))
    events = m4.review(ledger.db, pid)['events']
    committed = json.loads(next(e['details'] for e in events if e['state'] == 'COMMITTED'))
    assert committed['allocations'] == ids
    assert committed['actor'] == committed['approved_by'] == 'oidc:{"iss":"https://issuer.test","sub":"reviewer-1"}'
    for allocation_id, entry in zip(ids, entries):
        evidence = json.loads(ledger.db.execute('SELECT evidence FROM allocation_evidence WHERE allocation_id=?', (allocation_id,)).fetchone()[0])
        assert evidence['review']['proposal_id'] == pid
        audit = [json.loads(r[0]) for r in ledger.db.execute("SELECT event FROM audit WHERE event LIKE '%Allocation confirmed%'")]
        matching = [event for event in audit if event['allocation_id'] == allocation_id]
        assert len(matching) == 2
        assert all(event['invoice_record_id'] == entry['invoice_id'] and event['bank_record_id'] == entry['bank_id'] and Decimal(event['amount_decimal']) == Decimal(entry['amount']) for event in matching)

    monkeypatch.setattr('review_authorization._session_claims', lambda: None)
    with pytest.raises(ReviewAuthorizationError):
        manual_deallocate(ledger.db, ids[0], entries[0]['invoice_id'])
    monkeypatch.setattr('review_authorization._session_claims', lambda: {'iss': 'https://issuer.test', 'sub': 'reviewer-1'})
    manual_deallocate(ledger.db, ids[0], entries[0]['invoice_id'])
    assert sorted(Decimal(str(x['remaining'])) for x in balances(ledger.db, batches[0])) == [Decimal('50'), Decimal('80')]
    assert sorted(Decimal(str(x['remaining'])) for x in balances(ledger.db, batches[1])) == [Decimal('0'), Decimal('30')]
    assert ledger.db.execute('SELECT state FROM allocation WHERE id=?', (ids[0],)).fetchone()[0] == 'reversed'
    assert ledger.db.execute('SELECT evidence FROM allocation_evidence WHERE allocation_id=?', (ids[0],)).fetchone()
    assert m4.review(ledger.db, pid)['events'] == events
    audit = [json.loads(r[0]) for r in ledger.db.execute("SELECT event FROM audit WHERE event LIKE '{%'")]
    assert len([e for e in audit if e.get('event') == 'Allocation deallocated' and e.get('allocation_id') == ids[0]]) == 2
    assert len([e for e in audit if e.get('event') == 'Reviewer reversed allocation' and e.get('allocation_id') == ids[0] and e.get('actor') == committed['actor']]) == 2


def test_full_fixture_selected_ground_truth_commits():
    """Exercise independent eligible pairs without assuming all fixture truth is committable."""
    import csv
    from pathlib import Path
    from decimal import Decimal
    from allocation_balances import balances
    from benchmark_shadow import _import
    directory = Path(__file__).parent / 'LedgerLens_V2_Bigger_Badder_Better'
    db = connect(':memory:')
    try:
        batches = [_import(db, directory / name, kind) for name, kind in
                   [('invoices.csv', 'invoice'), ('bank_transactions.csv', 'bank')]]
        m4.setup(db)
        records = {json.loads(row['normalized']).get('invoice_number') or json.loads(row['normalized']).get('transaction_id'): row['id']
                   for row in db.execute('SELECT id, normalized FROM record')}
        selected = {'TXN-0011', 'TXN-0018', 'TXN-0021'}
        with (directory / 'ground_truth_allocations.csv').open(encoding='utf-8-sig', newline='') as stream:
            truth = [row for row in csv.DictReader(stream) if row['transaction_id'] in selected]
        assert len(truth) == 3 and all(row['expected_disposition'] == 'auto_eligible' for row in truth)
        entries = [{'invoice_id': records[row['invoice_id']], 'bank_id': records[row['transaction_id']],
                    'amount': row['allocation_amount']} for row in truth]
        assert len({entry['invoice_id'] for entry in entries}) == len({entry['bank_id'] for entry in entries}) == 3
        before = {x['id']: Decimal(str(x['remaining'])) for batch in batches for x in balances(db, batch)}
        for entry in entries:
            pid = m4.create(db, [entry], 'deterministic', {'fixture': 'selected ground truth'})
            m4.validate(db, pid)
            m4.decide(db, pid, 'ignored', True)
            allocation_id, = m4.commit(db, pid)
            assert json.loads(db.execute('SELECT evidence FROM allocation_evidence WHERE allocation_id=?', (allocation_id,)).fetchone()[0])['review']['proposal_id'] == pid
            assert m4.commit(db, pid) == [allocation_id]
        after = {x['id']: Decimal(str(x['remaining'])) for batch in batches for x in balances(db, batch)}
        assert len(after) == 1200
        deltas = {entry[key]: Decimal(entry['amount']) for entry in entries for key in ('invoice_id', 'bank_id')}
        for record_id in after:
            assert after[record_id] == before[record_id] - deltas.get(record_id, Decimal(0))
        assert db.execute('SELECT count(*) FROM allocation').fetchone()[0] == 3
    finally:
        db.close()


def test_stale_and_rejection(ledger):
    entries = scenario(ledger)
    pid = proposal(ledger, entries)
    m4.decide(ledger.db, pid, 'reviewer', True)
    ledger.db.execute('UPDATE record SET original=? WHERE id=?', ('{}', entries[0]['invoice_id']))
    ledger.db.commit()
    with pytest.raises(ValueError, match='stale'):
        m4.commit(ledger.db, pid)
    assert m4.review(ledger.db, pid)['state'] == 'STALE'
    m4.validate(ledger.db, pid)
    m4.decide(ledger.db, pid, 'reviewer', False)
    with pytest.raises(ValueError, match='approval'):
        m4.commit(ledger.db, pid)
    assert ledger.db.execute('SELECT count(*) FROM allocation').fetchone()[0] == 0


def test_file_ledger_blocked(tmp_path):
    db = connect(tmp_path / 'ledger.sqlite')
    try:
        with pytest.raises(ValueError, match='in-memory'):
            m4.setup(db)
    finally:
        db.close()



@pytest.mark.parametrize('change', ['reversed', 'currency'])
def test_ineligible_records_are_not_committed(ledger, change):
    entries = scenario(ledger)
    rid = entries[0]['bank_id']
    data = json.loads(ledger.db.execute('SELECT normalized FROM record WHERE id=?', (rid,)).fetchone()[0])
    if change == 'reversed':
        data['transaction_status'] = 'reversed'
    else:
        data['currency'] = 'USD'
    ledger.db.execute('UPDATE record SET normalized=? WHERE id=?', (json.dumps(data), rid))
    ledger.db.commit()
    pid = m4.create(ledger.db, entries, 'ai', {'graph': ['reference']})
    with pytest.raises(ValueError):
        m4.validate(ledger.db, pid)
    assert ledger.db.execute('SELECT count(*) FROM allocation').fetchone()[0] == 0

def test_persistent_workbench_and_concurrent_retry(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from pathlib import Path
    from threading import Barrier
    from streamlit.testing.v1 import AppTest
    path = tmp_path / 'synthetic-review.sqlite'
    monkeypatch.setenv('LEDGERLENS_SYNTHETIC_REVIEW', '1')
    monkeypatch.setattr(m4, 'synthetic_path', lambda: path)
    with closing(connect(path)) as db:
        f = fixtures.AllocationIntelligenceTests()
        f.db = db
        ib, bb = f.datasets([('INV-101','Acme',100,'2026-01-01','INR')],
                            [('TX1','Acme','INV-101: 40',40,'2026-01-02','INR')])
    app = AppTest.from_file(str(Path(__file__).with_name('app.py')), default_timeout=30).run()
    app.radio[0].set_value('Reconciliation Workbench').run()
    def widget(collection, label):
        return next(w for w in collection if w.label == label)
    widget(app.selectbox,'Invoice register').set_value(ib).run()
    widget(app.selectbox,'Bank statement').set_value(bb).run()
    widget(app.button,'Continue reconciliation').click().run()
    assert not app.exception
    with closing(connect(path)) as db:
        pid, state = db.execute('SELECT id,state FROM m4_proposal').fetchone()
        assert state == 'REVIEW_REQUIRED'
        assert db.execute('SELECT count(*) FROM allocation').fetchone()[0] == 0
    widget(app.button,'Approve').click().run()
    widget(app.button,'Commit approved allocation').click().run()
    assert not app.exception
    with closing(connect(path)) as db:
        result = m4.review(db,pid)
        assert result['actor']=='oidc:{"iss":"https://issuer.test","sub":"reviewer-1"}' and result['state']=='COMMITTED'
        assert sorted(x['remaining'] for x in result['balances']) == [0,60]
        assert result['evidence']['graph_edges']
    barrier = Barrier(2)
    def retry(_):
        with closing(connect(path)) as db:
            barrier.wait(timeout=10)
            return m4.commit(db,pid)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(retry,range(2))) == [result['result']]*2
    with closing(connect(path)) as db:
        assert db.execute('SELECT count(*) FROM allocation').fetchone()[0] == 1

def test_ai_conflicting_customer_remains_reviewable():
    import test_staged_orchestration as staged
    from proposal_review import generate
    f = staged.StagedOrchestrationTests()
    f.setUp()
    try:
        f.make_ambiguous()
        ids, _ = generate(f.db,f.invoice,f.bank,provider=lambda *a,**kw: {'proposals':[f.proposal()]})
        p = m4.review(f.db,ids[0])
        assert p['origin']=='ai' and p['failure'] and p['evidence']['outcomes'][0]['review_reasons']
        with pytest.raises(ValueError):
            m4.commit(f.db,ids[0])
        m4.decide(f.db,ids[0],'Test reviewer',False)
        assert f.db.execute('SELECT count(*) FROM allocation').fetchone()[0]==0
    finally:
        f.doCleanups()


def test_unreferenced_ai_suggestion_is_visible_as_warning_not_a_commit(ledger):
    from proposal_review import generate
    batches = ledger.datasets([('INV-101','Acme',100,'2026-01-01','INR')],
                              [('TX1','Acme','Advance payment',40,'2026-01-02','INR')])
    invoice, bank = [ledger.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
    item = {'proposal_id':'p1', 'group_id':None, 'invoice_record_id':invoice, 'bank_record_id':bank,
            'reference':'INV-101', 'amount':'40', 'relationship_type':'advance',
            'evidence':['INV-101', 'Advance payment'], 'explanation':'Possible advance',
            'confidence':'medium', 'inconsistencies':[], 'recommendation':'review'}
    ids, warnings = generate(ledger.db, *batches, provider=lambda *a, **kw: {'proposals':[item]})
    assert not ids
    assert any(w['outcome'] == 'needs_review' and w.get('proposal', {}).get('invoice_record_id') == invoice
               and 'absent' in w['reason'] for w in warnings)
    assert ledger.db.execute('SELECT count(*) FROM allocation').fetchone()[0] == 0


def test_partitioned_ai_review_survives_and_commits_with_authorized_decision(ledger, monkeypatch):
    from ai_allocation import RequestTooLarge, run
    from allocation_balances import balances
    from allocation_intelligence import decide
    from review_authorization import ReviewAuthorizationError
    from ledger import import_excel
    ib = import_excel(ledger.db, b'Invoice,Party,Amount,Date,Reference\nINV-101,Acme,100,2026-01-01,PO-555\n',
        'invoice.csv', 'CSV', 1, {'invoice_number':'1: Invoice', 'counterparty':'2: Party', 'invoice_amount':'3: Amount',
        'invoice_date':'4: Date', 'reference':'5: Reference'}, 'invoice', 'INR', 'receivable')
    bb = import_excel(ledger.db, b'ID,Party,Description,Amount,Date\nTX1,Acme,Advance payment INV-999 PO-555,40,2026-01-02\n',
        'bank.csv', 'CSV', 1, {'transaction_id':'1: ID', 'payer_name':'2: Party', 'description':'3: Description',
        'signed_amount':'4: Amount', 'transaction_date':'5: Date'}, 'bank', 'INR', None)
    batches = (ib, bb)
    invoice, bank = [ledger.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
    item = {'proposal_id':'p1', 'group_id':None, 'invoice_record_id':invoice, 'bank_record_id':bank,
            'reference':'INV-101', 'amount':'40', 'evidence':[f'i:{invoice}:reference', f'b:{bank}:narration'],
            'decision':'review', 'reason_code':'advance', 'confidence':'medium'}
    def provider(request, *, timeout):
        return {'proposals':[item]}
    with patch('ai_allocation.compact_request_payload', side_effect=RequestTooLarge('test partition')), \
         patch('staged_orchestration.configured_provider', return_value=(provider, 'simulated')):
        result = run(ledger.db, *batches, deterministic=True)
    assert not result['executed']
    row = ledger.db.execute("SELECT * FROM allocation_review WHERE invoice_record_id=? AND bank_record_id=? AND status='pending'", (invoice, bank)).fetchone()
    assert row and 'Advance payment' in row['reasons'] and 'PO-555' in row['reasons']
    monkeypatch.setattr('review_authorization._session_claims', lambda: None)
    with pytest.raises(ReviewAuthorizationError):
        decide(ledger.db, row['id'], 'approved')
    monkeypatch.setattr('review_authorization._session_claims', lambda: {'iss':'https://issuer.test','sub':'reviewer-1'})
    decide(ledger.db, row['id'], 'approved')
    assert str(balances(ledger.db, batches[0])[0]['remaining']) == '60.00'
    assert str(balances(ledger.db, batches[1])[0]['remaining']) == '0.00'
    assert ledger.db.execute("SELECT count(*) FROM allocation WHERE state='confirmed'").fetchone()[0] == 1
    assert 'reviewer-1' in ledger.db.execute("SELECT event FROM audit WHERE event LIKE '%Allocation review approved%' LIMIT 1").fetchone()[0]
    evidence = json.loads(ledger.db.execute('SELECT evidence FROM allocation_evidence').fetchone()[0])['review']
    assert any('PO-555' in reason for reason in evidence['reasons'])
    with pytest.raises(ValueError):
        decide(ledger.db, row['id'], 'approved')
    assert ledger.db.execute('SELECT count(*) FROM allocation').fetchone()[0] == 1


def test_competing_approved_proposals_serialize(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Barrier
    path = tmp_path / 'synthetic-review.sqlite'
    monkeypatch.setenv('LEDGERLENS_SYNTHETIC_REVIEW','1')
    monkeypatch.setattr(m4,'synthetic_path',lambda:path)
    with closing(connect(path)) as db:
        f = fixtures.AllocationIntelligenceTests()
        f.db = db
        m4.setup(db)
        entries = scenario(f)
        ids = [proposal(f, entries) for _ in range(2)]
        for pid in ids:
            m4.decide(db,pid,'Synthetic reviewer',True)
    barrier = Barrier(2)
    def compete(pid):
        with closing(connect(path)) as db:
            barrier.wait(timeout=10)
            try:
                m4.commit(db,pid)
            except ValueError as error:
                assert 'stale' in str(error)
            return m4.review(db,pid)['state']
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(compete,ids))==['COMMITTED','STALE']
    with closing(connect(path)) as db:
        assert db.execute('SELECT count(*) FROM allocation').fetchone()[0]==1

def test_fresh_invalidates_earlier_approval_and_continue_keeps_rejection(ledger):
    from proposal_review import generate
    batches = ledger.datasets([('INV-101','Acme',100,'2026-01-01','INR')],
                              [('TX1','Acme','INV-101: 40',40,'2026-01-02','INR')])
    original, = generate(ledger.db,*batches)[0]
    m4.decide(ledger.db,original,'Synthetic reviewer',True)
    replacement, = generate(ledger.db,*batches,fresh=True)[0]
    with pytest.raises(ValueError,match='stale'):
        m4.commit(ledger.db,original)
    m4.decide(ledger.db,replacement,'Synthetic reviewer',False)
    assert generate(ledger.db,*batches)[0] == [replacement]
    assert m4.review(ledger.db,replacement)['state']=='REJECTED'
    assert ledger.db.execute('SELECT count(*) FROM allocation').fetchone()[0]==0


@pytest.mark.parametrize('options', [{}, {'review_ai': False}, {'review_ai': True}])
def test_ai_api_accepts_grounded_proposal(ledger, options):
    from ai_allocation import run
    batches = ledger.datasets([('INV-101','Acme',100,'2026-01-01','INR')],
                              [('TX1','Acme','INV-101 settlement',40,'2026-01-02','INR')])
    inv, bank = [ledger.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
    item = {'invoice_record_id':inv, 'bank_record_id':bank, 'reference':'INV-101', 'amount':'40',
            'relationship_type':'partial', 'evidence':['INV-101 settlement','Acme'], 'explanation':'Settlement',
            'confidence':'high', 'inconsistencies':[], 'recommendation':'automatic'}
    with patch('ai_allocation.model_proposals', return_value=([item], {'model':'test','response_id':'r'})):
        result = run(ledger.db, *batches, **options)
    assert len(result['executed']) == 1
    assert not result['review']
    assert ledger.db.execute('SELECT count(*) FROM allocation').fetchone()[0] == 1
    outcomes = json.loads(ledger.db.execute('SELECT outcomes_json FROM ai_allocation_run WHERE id=?', (result['run_id'],)).fetchone()[0])
    assert any(outcome.get('decision') == 'AUTO_ACCEPT' for outcome in outcomes)

def test_ai_group_accepts_valid_explicit_distribution(ledger):
    from ai_allocation import run
    batches = ledger.datasets([('INV-101','Acme',40,'2026-01-01','INR'),
                               ('INV-102','Acme',60,'2026-01-01','INR')],
                              [('TX1','Acme','INV-101: 40; INV-102: 60',100,'2026-01-02','INR')])
    invoices = [r[0] for r in ledger.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number',(batches[0],))]
    bank = ledger.db.execute('SELECT id FROM record WHERE batch_id=?',(batches[1],)).fetchone()[0]
    proposals = [{'invoice_record_id':invoice, 'bank_record_id':bank, 'reference':ref, 'amount':amount,
                  'relationship_type':'partial', 'evidence':[ref], 'explanation':'Invoice reference',
                  'confidence':'high', 'inconsistencies':[], 'recommendation':'automatic'}
                 for invoice,ref,amount in zip(invoices,['INV-101','INV-102'],['40','60'])]
    with patch('ai_allocation.model_proposals', return_value=(proposals, {'model':'test','response_id':'r'})):
        result = run(ledger.db,*batches,review_ai=False)
    assert len(result['executed']) == 2
    assert not result['review']
    assert ledger.db.execute('SELECT count(*) FROM allocation').fetchone()[0] == 2
