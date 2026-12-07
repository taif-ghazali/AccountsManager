"""Controlled approval and atomic execution for synthetic reconciliation ledgers."""
import os
from pathlib import Path
import hashlib
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from allocation_balances import balances
from matching import validate_allocation_group, confirm_allocation


def _now():
    return datetime.now(timezone.utc).isoformat()


def synthetic_mode():
    return os.environ.get('LEDGERLENS_SYNTHETIC_REVIEW') == '1'


def synthetic_path():
    return Path(__file__).parent / 'data' / 'synthetic-review.sqlite'


def _isolated(db):
    filename = db.execute('PRAGMA database_list').fetchone()[2]
    if filename and (not synthetic_mode() or Path(filename).resolve() != synthetic_path().resolve()):
        raise ValueError('Use an in-memory or dedicated synthetic ledger for controlled commits.')
    if db.in_transaction:
        raise ValueError('Finish the current transaction first.')


def setup(db):
    _isolated(db)
    db.executescript('''CREATE TABLE IF NOT EXISTS m4_proposal (
        id TEXT PRIMARY KEY, entries TEXT NOT NULL, origin TEXT NOT NULL,
        evidence TEXT NOT NULL, state TEXT NOT NULL, snapshot TEXT,
        validation TEXT, actor TEXT, approved_at TEXT, committed_at TEXT,
        result TEXT, failure TEXT, scope TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS m4_run_scope (
        invoices TEXT, banks TEXT, scope TEXT NOT NULL, PRIMARY KEY(invoices,banks));
        CREATE TABLE IF NOT EXISTS m4_source (
        proposal TEXT PRIMARY KEY REFERENCES m4_proposal(id), invoices TEXT, banks TEXT,
        scope TEXT, digest TEXT, UNIQUE(invoices,banks,scope,digest));
        CREATE TABLE IF NOT EXISTS m4_event (
        id TEXT PRIMARY KEY, proposal_id TEXT NOT NULL REFERENCES m4_proposal(id),
        created TEXT NOT NULL, state TEXT NOT NULL, details TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS m4_event_no_update BEFORE UPDATE ON m4_event
        BEGIN SELECT RAISE(ABORT, 'Audit events are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS m4_event_no_delete BEFORE DELETE ON m4_event
        BEGIN SELECT RAISE(ABORT, 'Audit events are immutable'); END;''')


def _event(db, pid, state, details):
    db.execute('INSERT INTO m4_event VALUES (?,?,?,?,?)',
               (str(uuid.uuid4()), pid, _now(), state, json.dumps(details, default=str, sort_keys=True)))


def _snapshot(db, entries):
    ids = sorted({e[k] for e in entries for k in ('invoice_id', 'bank_id')})
    data = []
    for rid in ids:
        row = db.execute('SELECT * FROM record WHERE id=?', (rid,)).fetchone()
        if not row:
            raise ValueError('Allocation record does not exist.')
        active = [dict(r) for r in db.execute("SELECT * FROM allocation WHERE (invoice_record_id=? OR bank_record_id=?) AND state IN ('proposed','confirmed') ORDER BY id", (rid, rid))]
        data.append([dict(row), active])
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def create(db, entries, origin, evidence, *, scope='legacy', source=None):
    _isolated(db)
    if origin not in ('deterministic', 'ai') or not entries or not isinstance(evidence, (dict, list)):
        raise ValueError('Entries, proposal origin and evidence are required.')
    # Copy inputs into durable JSON before any review.
    encoded = json.dumps(entries, sort_keys=True)
    pid = str(uuid.uuid4())
    try:
        db.execute('BEGIN IMMEDIATE')
        if source:
            existing = db.execute('SELECT proposal FROM m4_source WHERE invoices=? AND banks=? AND scope=? AND digest=?', source).fetchone()
            if existing:
                db.commit()
                return existing[0]
        db.execute('INSERT INTO m4_proposal (id,entries,origin,evidence,state,scope) VALUES (?,?,?,?,?,?)',
                   (pid, encoded, origin, json.dumps(evidence, sort_keys=True), 'DISCOVERED', scope))
        if source:
            db.execute('INSERT INTO m4_source VALUES (?,?,?,?,?)', (pid, *source))
        _event(db, pid, 'DISCOVERED', {'origin': origin, 'evidence': evidence})
        db.execute("UPDATE m4_proposal SET state='PROPOSED' WHERE id=?", (pid,))
        _event(db, pid, 'PROPOSED', {'entries': entries})
        db.commit()
    except BaseException:
        db.rollback(); raise
    return pid


def review(db, pid):
    """Return the complete proposal, current balances and immutable event history."""
    row = db.execute('SELECT * FROM m4_proposal WHERE id=?', (pid,)).fetchone()
    if not row:
        raise ValueError('Unknown proposal.')
    result = dict(row)
    for key in ('entries', 'evidence', 'validation', 'result'):
        result[key] = json.loads(result[key]) if result[key] else None
    batches = set()
    for entry in result['entries']:
        for key in ('invoice_id', 'bank_id'):
            record = db.execute('SELECT batch_id FROM record WHERE id=?', (entry[key],)).fetchone()
            if record:
                batches.add(record['batch_id'])
    result['balances'] = [dict(item) for batch in batches for item in balances(db, batch)
                          if item['id'] in {e[k] for e in result['entries'] for k in ('invoice_id', 'bank_id')}]
    result['events'] = [dict(r) for r in db.execute('SELECT * FROM m4_event WHERE proposal_id=? ORDER BY rowid', (pid,))]
    return result


def import_snapshot(db, invoices, banks):
    """Version the import data used to assess graph dependencies and shared capacity."""
    digest = hashlib.sha256()
    queries = [
        ('SELECT id,normalized,accepted,issues FROM record WHERE batch_id IN (?,?) ORDER BY id', (invoices,banks)),
        ("""SELECT a.* FROM allocation a JOIN record i ON i.id=a.invoice_record_id
            JOIN record b ON b.id=a.bank_record_id WHERE i.batch_id=? OR b.batch_id=? ORDER BY a.id""", (invoices,banks)),
        ('SELECT * FROM customer_alias ORDER BY alias_key', ()),
    ]
    for query, params in queries:
        for row in db.execute(query, params):
            digest.update(json.dumps(tuple(row)).encode())
    return digest.hexdigest()


class ChangedImports(ValueError):
    """Staged evidence needs regeneration against the latest import data."""


def checked_plan(db, proposal, entries):
    source = db.execute('SELECT invoices,banks FROM m4_source WHERE proposal=?', (proposal['id'],)).fetchone()
    if source:
        evidence = json.loads(proposal['evidence'])
        if evidence.get('import_snapshot') != import_snapshot(db, *source):
            raise ChangedImports('Imports or balances changed since proposal generation. Continue reconciliation to refresh.')
        if any(w.get('outcome') == 'rejected' or w.get('stage') == 'dependency' or
               w.get('unresolved_invoice_record_ids') for w in evidence['warnings']):
            raise ValueError('Resolve the competing claims or rejected distribution before approval.')
        rejected = db.execute("""SELECT p.entries FROM m4_proposal p JOIN m4_source s ON s.proposal=p.id
              WHERE s.invoices=? AND s.banks=? AND s.scope=? AND p.state='REJECTED'""",
              (*source, proposal['scope']))
        pairs = {(e['bank_id'], e['invoice_id']) for e in entries}
        if any((e['bank_id'], e['invoice_id']) in pairs for row in rejected for e in json.loads(row[0])):
            raise ValueError('A reviewer rejected this relationship in the current reconciliation scope.')
    return validate_allocation_group(db, entries, *window(proposal), proposal['scope'])


def window(proposal):
    evidence = json.loads(proposal['evidence'])
    return evidence.get('window', [30, 180]) if isinstance(evidence, dict) else [30, 180]


def validate(db, pid):
    _isolated(db)
    try:
        db.execute('BEGIN IMMEDIATE')
        p = db.execute('SELECT * FROM m4_proposal WHERE id=?', (pid,)).fetchone()
        if not p or p['state'] not in ('PROPOSED', 'STALE', 'FAILED'):
            raise ValueError('Proposal cannot be validated in its current state.')
        entries = json.loads(p['entries'])
        planned = checked_plan(db, p, entries)
        outcome = {'planned_amounts': [str(x) for x in planned], 'warnings': [],
                   'amount_exceeding_invoice_capacity': [str(Decimal(str(e['amount'])) - x) for e, x in zip(entries, planned)]}
        projected = {b['id']: b['remaining'] for b in review(db, pid)['balances']}
        for entry, amount in zip(entries, planned):
            for field in ('invoice_id', 'bank_id'):
                projected[entry[field]] -= amount
        outcome['unapplied_by_payment'] = {e['bank_id']: str(projected[e['bank_id']]) for e in entries}
        outcome['remaining_after_commit'] = {rid: str(v) for rid,v in projected.items()}
        db.execute("UPDATE m4_proposal SET state='REVIEW_REQUIRED', snapshot=?, validation=?, actor=NULL, approved_at=NULL, failure=NULL WHERE id=?",
                   (_snapshot(db, entries), json.dumps(outcome), pid))
        _event(db, pid, 'VALIDATED', outcome)
        _event(db, pid, 'REVIEW_REQUIRED', {})
        db.commit()
        return review(db, pid)
    except BaseException:
        db.rollback(); raise


def decide(db, pid, actor, approve):
    _isolated(db)
    if type(approve) is not bool:
        raise ValueError('An explicit approval decision is required.')
    from review_authorization import require_reviewer
    # The legacy actor parameter is retained for compatibility but never trusted.
    actor = require_reviewer()
    try:
        db.execute('BEGIN IMMEDIATE')
        p = db.execute('SELECT * FROM m4_proposal WHERE id=?', (pid,)).fetchone()
        if not p or (p['state'] != 'REVIEW_REQUIRED' and (approve or p['state'] != 'PROPOSED')):
            raise ValueError('Proposal is not awaiting review.')
        state = 'APPROVED' if approve else 'REJECTED'
        now = _now()
        db.execute('UPDATE m4_proposal SET state=?, actor=?, approved_at=? WHERE id=?', (state, actor.strip(), now if approve else None, pid))
        _event(db, pid, state, {'actor': actor.strip(), 'time': now})
        db.commit()
    except BaseException:
        db.rollback(); raise


def commit(db, pid):
    _isolated(db)
    from review_authorization import require_reviewer
    committing_actor = require_reviewer()
    writing = False
    try:
        db.execute('BEGIN IMMEDIATE')
        p = db.execute('SELECT * FROM m4_proposal WHERE id=?', (pid,)).fetchone()
        if not p:
            raise ValueError('Unknown proposal.')
        if p['state'] == 'COMMITTED':
            db.commit()
            return json.loads(p['result'])
        from review_authorization import LOCAL_REVIEWER_ACTOR, local_reviewer_enabled
        actor_ok = bool(p['actor']) and (
            p['actor'].startswith('oidc:')
            or (local_reviewer_enabled() and p['actor'] == LOCAL_REVIEWER_ACTOR)
        )
        if p['state'] != 'APPROVED' or not actor_ok or not p['approved_at']:
            raise ValueError('Explicit approval is required before commit.')
        obsolete = db.execute('''SELECT 1 FROM m4_source s JOIN m4_run_scope r
            ON r.invoices=s.invoices AND r.banks=s.banks WHERE s.proposal=? AND r.scope<>s.scope''', (pid,)).fetchone()
        entries = json.loads(p['entries'])
        if obsolete or _snapshot(db, entries) != p['snapshot']:
            db.execute("UPDATE m4_proposal SET state='STALE', failure=? WHERE id=?", ('Ledger state changed after validation', pid))
            _event(db, pid, 'STALE', {'reason': 'Ledger state changed after validation'})
            db.commit()
            raise ValueError('Proposal is stale; validate and approve again.')
        db.execute('SAVEPOINT allocation_writes')
        writing = True
        planned = checked_plan(db, p, entries)
        ids = [confirm_allocation(db, e['invoice_id'], e['bank_id'], amount, *window(p),
                evidence_override={'proposal_id': pid, 'origin': p['origin'], 'evidence': json.loads(p['evidence']),
                                   'validation': json.loads(p['validation']), 'actor': p['actor'], 'approved_at': p['approved_at']},
                supersede_evidence_reviews=True, decision_scope=p['scope'], _group_transaction=True)
               for e, amount in zip(entries, planned)]
        now = _now()
        db.execute("UPDATE m4_proposal SET state='COMMITTED', committed_at=?, result=? WHERE id=?", (now, json.dumps(ids), pid))
        _event(db, pid, 'COMMITTED', {'allocations': ids, 'actor': committing_actor,
                                     'approved_by': p['actor'], 'time': now})
        db.commit()
        return ids
    except Exception as error:
        if db.in_transaction and writing:
            # Keep the write lock while recording a failed execution.
            try:
                db.execute('ROLLBACK TO allocation_writes')
            except Exception:
                db.rollback()
                raise error
            state = 'STALE' if isinstance(error, ChangedImports) else 'FAILED'
            db.execute('UPDATE m4_proposal SET state=?, failure=? WHERE id=?', (state, str(error), pid))
            _event(db, pid, state, {'reason': str(error), 'rolled_back': True})
            db.commit()
        else:
            db.rollback()
        raise
    except BaseException:
        db.rollback()
        raise
