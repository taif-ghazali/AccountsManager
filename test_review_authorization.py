import json
from unittest.mock import patch
import pytest
from allocation_intelligence import decide, withdraw_rejection
from matching import confirm_allocation, manual_confirm_allocation, manual_deallocate
from review_authorization import ReviewAuthorizationError, require_reviewer
import m4_commit as m4
import test_allocation_intelligence as fixtures
import test_m4_commit as m4tests


@pytest.fixture
def ledger():
    f=fixtures.AllocationIntelligenceTests(methodName='runTest'); f.setUp()
    m4.setup(f.db)
    yield f
    f.doCleanups()


def test_identity_requires_verified_allowlisted_issuer_and_subject(ledger, monkeypatch):
    assert require_reviewer() == 'oidc:{"iss":"https://issuer.test","sub":"reviewer-1"}'
    for claims in (None, {'iss':'https://issuer.test','sub':'other'},
                   {'iss':'https://other.test','sub':'reviewer-1'}, {'email':'reviewer@example.com'}):
        monkeypatch.setattr('review_authorization._session_claims',lambda:claims)
        with pytest.raises(ReviewAuthorizationError): require_reviewer()
    monkeypatch.setattr('review_authorization._session_claims',lambda:{'iss':'https://issuer.test','sub':'reviewer-1'})
    monkeypatch.setenv('LEDGERLENS_REVIEWERS','not-json')
    with pytest.raises(ReviewAuthorizationError): require_reviewer()


def test_forged_actor_cannot_approve_or_commit(ledger, monkeypatch):
    pid=m4tests.proposal(ledger,m4tests.scenario(ledger))
    monkeypatch.setattr('review_authorization._session_claims',lambda:None)
    with pytest.raises(ReviewAuthorizationError): m4.decide(ledger.db,pid,'authenticated:admin',True)
    with pytest.raises(ReviewAuthorizationError): m4.commit(ledger.db,pid)
    assert m4.review(ledger.db,pid)['state']=='REVIEW_REQUIRED'
    assert ledger.db.execute('SELECT count(*) FROM allocation').fetchone()[0]==0


def test_actual_actor_is_recorded_and_commit_requires_authorization(ledger, monkeypatch):
    pid=m4tests.proposal(ledger,m4tests.scenario(ledger))
    m4.decide(ledger.db,pid,'forged-name',True)
    assert m4.review(ledger.db,pid)['actor']=='oidc:{"iss":"https://issuer.test","sub":"reviewer-1"}'
    monkeypatch.setattr('review_authorization._session_claims',lambda:None)
    with pytest.raises(ReviewAuthorizationError): m4.commit(ledger.db,pid)
    assert ledger.db.execute('SELECT count(*) FROM allocation').fetchone()[0]==0
    monkeypatch.setattr('review_authorization._session_claims',lambda:{'iss':'https://issuer.test','sub':'reviewer-1'})
    ids=m4.commit(ledger.db,pid)
    events=m4.review(ledger.db,pid)['events']
    event=json.loads(next(e['details'] for e in events if e['state']=='COMMITTED'))
    assert event['actor']==event['approved_by']==m4.review(ledger.db,pid)['actor']
    assert m4.commit(ledger.db,pid)==ids


def test_development_approval_cannot_be_committed(ledger):
    pid=m4tests.proposal(ledger,m4tests.scenario(ledger))
    ledger.db.execute("UPDATE m4_proposal SET state='APPROVED',actor='development:fake',approved_at='2026-01-01' WHERE id=?",(pid,)); ledger.db.commit()
    with pytest.raises(ValueError,match='approval'): m4.commit(ledger.db,pid)
    assert ledger.db.execute('SELECT count(*) FROM allocation').fetchone()[0]==0


def test_legacy_review_cannot_bypass_authorization(ledger, monkeypatch):
    from ai_allocation import run
    batches=ledger.datasets([('INV-101','Acme',100,'2026-01-01','INR')],[('T1','Acme','INV-101',40,'2026-01-02','INR')])
    inv,bank=[ledger.db.execute('SELECT id FROM record WHERE batch_id=?',(b,)).fetchone()[0] for b in batches]
    p={'invoice_record_id':inv,'bank_record_id':bank,'reference':'INV-101','amount':'40','relationship_type':'partial','evidence':['INV-101'],'explanation':'review','confidence':'medium','inconsistencies':[],'recommendation':'review'}
    with patch('ai_allocation.model_proposals',return_value=([p],{'model':'test','response_id':'r'})): run(ledger.db,*batches)
    rid=ledger.db.execute("SELECT id FROM allocation_review WHERE status='pending'").fetchone()[0]
    monkeypatch.setattr('review_authorization._session_claims',lambda:None)
    with pytest.raises(ReviewAuthorizationError): decide(ledger.db,rid,'approved','40')
    with pytest.raises(ReviewAuthorizationError): decide(ledger.db,rid,'rejected')
    with pytest.raises(ReviewAuthorizationError): confirm_allocation(ledger.db,inv,bank,'40',review_id=rid)
    assert ledger.db.execute('SELECT count(*) FROM allocation').fetchone()[0]==0
    monkeypatch.setattr('review_authorization._session_claims',lambda:{'iss':'https://issuer.test','sub':'reviewer-1'})
    decide(ledger.db,rid,'approved','40')
    evidence=json.loads(ledger.db.execute('SELECT evidence FROM allocation_evidence').fetchone()[0])
    assert evidence['review']['actor'].startswith('oidc:')
    assert 'reviewer-1' in ledger.db.execute("SELECT event FROM audit WHERE event LIKE '%Allocation review approved%' LIMIT 1").fetchone()[0]


def test_manual_override_requires_authorization_and_audits_actor(ledger, monkeypatch):
    entries=m4tests.scenario(ledger); e=entries[0]
    monkeypatch.setattr('review_authorization._session_claims',lambda:None)
    with pytest.raises(ReviewAuthorizationError): manual_confirm_allocation(ledger.db,e['invoice_id'],e['bank_id'],e['amount'])
    monkeypatch.setattr('review_authorization._session_claims',lambda:{'iss':'https://issuer.test','sub':'reviewer-1'})
    aid=manual_confirm_allocation(ledger.db,e['invoice_id'],e['bank_id'],e['amount'])
    monkeypatch.setattr('review_authorization._session_claims',lambda:None)
    with pytest.raises(ReviewAuthorizationError): manual_deallocate(ledger.db,aid,e['invoice_id'])
    monkeypatch.setattr('review_authorization._session_claims',lambda:{'iss':'https://issuer.test','sub':'reviewer-1'})
    manual_deallocate(ledger.db,aid,e['invoice_id'])
    assert 'reviewer-1' in ledger.db.execute("SELECT event FROM audit WHERE event LIKE '%Reviewer reversed allocation%' LIMIT 1").fetchone()[0]


def test_rejection_and_withdrawal_require_reviewer_and_record_actor(ledger, monkeypatch):
    from ai_allocation import run
    batches=ledger.datasets([('INV-101','Acme',100,'2026-01-01','INR')], [('T1','Acme','INV-101',40,'2026-01-02','INR')])
    inv,bank=[ledger.db.execute('SELECT id FROM record WHERE batch_id=?',(b,)).fetchone()[0] for b in batches]
    proposal={'invoice_record_id':inv,'bank_record_id':bank,'reference':'INV-101','amount':'40','relationship_type':'partial','evidence':['INV-101'],'explanation':'review','confidence':'medium','inconsistencies':[],'recommendation':'review'}
    with patch('ai_allocation.model_proposals',return_value=([proposal],{'model':'test','response_id':'r'})):
        run(ledger.db,*batches)
    rid=ledger.db.execute("SELECT id FROM allocation_review WHERE status='pending'").fetchone()[0]
    decide(ledger.db,rid,'rejected')
    assert 'reviewer-1' in ledger.db.execute("SELECT event FROM audit WHERE event LIKE '%Allocation review rejected%' LIMIT 1").fetchone()[0]
    monkeypatch.setattr('review_authorization._session_claims',lambda:None)
    with pytest.raises(ReviewAuthorizationError): withdraw_rejection(ledger.db,rid)
    assert ledger.db.execute('SELECT status FROM allocation_review WHERE id=?',(rid,)).fetchone()[0]=='rejected'
    monkeypatch.setattr('review_authorization._session_claims',lambda:{'iss':'https://issuer.test','sub':'reviewer-1'})
    assert withdraw_rejection(ledger.db,rid)==1
    assert 'reviewer-1' in ledger.db.execute("SELECT event FROM audit WHERE event LIKE '%Allocation rejection withdrawn%' LIMIT 1").fetchone()[0]


def test_import_reconcile_review_commit_and_audit(ledger):
    from ai_allocation import run
    from allocation_balances import balances
    batches=ledger.datasets([('INV-101','Acme',100,'2026-01-01','INR'),('INV-202','Beta',80,'2026-01-01','INR')],
                            [('T1','Acme','INV-101',40,'2026-01-02','INR'),('T2','Beta','INV-202',30,'2026-01-02','INR')])
    invoices=[r['id'] for r in ledger.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number',(batches[0],))]
    banks=[r['id'] for r in ledger.db.execute('SELECT id FROM record WHERE batch_id=? ORDER BY row_number',(batches[1],))]
    proposals=[{'invoice_record_id':invoices[i], 'bank_record_id':banks[i], 'reference':ref, 'amount':amount,
                'relationship_type':'partial', 'evidence':[ref], 'explanation':'Reference',
                'confidence':confidence, 'inconsistencies':[], 'recommendation':recommendation}
               for i,ref,amount,confidence,recommendation in [(0,'INV-101','40','high','automatic'),(1,'INV-202','30','medium','review')]]
    with patch('ai_allocation.model_proposals',return_value=(proposals,{'model':'test','response_id':'r'})):
        result=run(ledger.db,*batches)
    assert len(result['executed'])==1 and len(result['review'])==1
    rid=ledger.db.execute("SELECT id FROM allocation_review WHERE status='pending'").fetchone()[0]
    decide(ledger.db,rid,'approved','30')
    assert sorted(x['remaining'] for x in balances(ledger.db,batches[0]))==[50,60]
    assert all(x['remaining']==0 for x in balances(ledger.db,batches[1]))
    assert ledger.db.execute('SELECT count(*) FROM allocation_evidence').fetchone()[0]==2
    assert ledger.db.execute("SELECT count(*) FROM audit WHERE event LIKE '%Allocation review approved%' AND event LIKE '%reviewer-1%'").fetchone()[0]>=1


def test_local_reviewer_mode_allows_local_workflow_without_oidc(ledger, monkeypatch):
    from allocation_balances import balances
    monkeypatch.delenv('LEDGERLENS_REVIEWERS', raising=False)
    monkeypatch.setattr('review_authorization._session_claims', lambda: None)
    monkeypatch.setattr('server_config._settings', lambda: {})
    with pytest.raises(ReviewAuthorizationError):
        require_reviewer()
    monkeypatch.setenv('LEDGERLENS_LOCAL_REVIEWER', '1')
    assert require_reviewer() == 'local:reviewer'
    entries = m4tests.scenario(ledger)
    aid = manual_confirm_allocation(ledger.db, entries[0]['invoice_id'], entries[0]['bank_id'], entries[0]['amount'])
    assert ledger.db.execute("SELECT count(*) FROM allocation WHERE state='confirmed'").fetchone()[0] == 1
    manual_deallocate(ledger.db, aid, entries[0]['invoice_id'])
    assert balances(ledger.db, ledger.db.execute('SELECT batch_id FROM record WHERE id=?', (entries[0]['invoice_id'],)).fetchone()[0])[0]['remaining'] == 100
    pid = m4tests.proposal(ledger, entries)
    m4.decide(ledger.db, pid, 'ignored', True)
    assert m4.review(ledger.db, pid)['actor'] == 'local:reviewer'
    ids = m4.commit(ledger.db, pid)
    assert len(ids) == 1


def test_local_reviewer_mode_never_bypasses_configured_oidc(monkeypatch):
    monkeypatch.setenv('LEDGERLENS_LOCAL_REVIEWER', '1')
    monkeypatch.setattr('review_authorization._session_claims', lambda: None)
    monkeypatch.setenv('LEDGERLENS_REVIEWERS', '[{"iss":"https://issuer.test","sub":"reviewer-1"}]')
    monkeypatch.setattr('server_config._settings', lambda: {})
    with pytest.raises(ReviewAuthorizationError):
        require_reviewer()
    monkeypatch.delenv('LEDGERLENS_REVIEWERS', raising=False)
    monkeypatch.setattr('server_config._settings', lambda: {'auth': {'client_id': 'x'}})
    with pytest.raises(ReviewAuthorizationError):
        require_reviewer()
