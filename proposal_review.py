"""Persist and review staged reconciliation outcomes on the selected synthetic imports."""
import hashlib
import json
import uuid

import streamlit as st
from ai_allocation import current_scope
import m4_commit as commits
from knowledge_graph import read_snapshot
from staged_orchestration import configured_provider, orchestrate


def generate(db, invoices, banks, fresh=False, lookback=30, lookahead=180, provider=None, model='offline'):
    commits.setup(db)
    with db:
        db.execute('BEGIN IMMEDIATE')
        scope = str(uuid.uuid4()) if fresh else current_scope(db, invoices, banks)
        if fresh:
            db.execute('INSERT OR REPLACE INTO m4_run_scope VALUES (?,?,?)', (invoices, banks, scope))
        else:
            db.execute('INSERT OR IGNORE INTO m4_run_scope VALUES (?,?,?)', (invoices, banks, scope))
        scope = db.execute('SELECT scope FROM m4_run_scope WHERE invoices=? AND banks=?', (invoices,banks)).fetchone()[0]
    with read_snapshot(db):
        version = commits.import_snapshot(db, invoices, banks)
        report = orchestrate(db, invoices, banks, scope_id=scope, provider=provider, model=model,
                         lookback=lookback, lookahead=lookahead)
    # A staged provider request can span shadow partitions. Keep every edge
    # sharing either endpoint in one atomic review decision.
    groups = []
    warnings = [o for o in report['outcomes'] if o['outcome'] not in ('validated', 'deterministic')]
    for outcome in report['outcomes']:
        if outcome['outcome'] not in ('validated', 'deterministic'):
            continue
        edge = outcome.get('proposal', outcome)
        members = {edge['bank_record_id'], edge['invoice_record_id']}
        proposals = [outcome]
        overlapping = [(records, items) for records, items in groups if members & records]
        for records, items in overlapping:
            groups.remove((records, items))
            members.update(records)
            proposals.extend(items)
        groups.append((members, proposals))
    ids = []
    for members, outcomes in groups:
        entries = []
        edges = []
        for outcome in outcomes:
            p = outcome.get('proposal', outcome)
            entries.append(dict(invoice_id=p['invoice_record_id'], bank_id=p['bank_record_id'], amount=p['amount']))
            edges.extend(report['graph']['edges'][i] for i in outcome.get('evidence_edge_indices', []))
        selected = {e[k] for e in entries for k in ('invoice_id','bank_id')}
        edges.extend(e for e in report['graph']['edges'] if e['source'] in selected and e['target'] in selected and e not in edges)
        evidence = dict(import_snapshot=version, outcomes=outcomes, graph_edges=edges, warnings=[w for w in warnings if members.intersection(w.get('record_ids', []))], model=model, window=[lookback,lookahead])
        origin = 'ai' if any(o['outcome']=='validated' for o in outcomes) else 'deterministic'
        key = hashlib.sha256(json.dumps([version,origin,sorted((e['invoice_id'],e['bank_id'],e['amount']) for e in entries),lookback,lookahead],sort_keys=True).encode()).hexdigest()
        pid = commits.create(db, entries, origin, evidence, scope=scope, source=(invoices,banks,scope,key))
        ids.append(pid)
        if commits.review(db,pid)['state']=='PROPOSED':
            try:
                commits.validate(db,pid)
            except ValueError as exc:
                with db:
                    db.execute("UPDATE m4_proposal SET failure=? WHERE id=? AND state='PROPOSED'", (str(exc),pid))
                    commits._event(db,pid,'PROPOSED',{'validation_error':str(exc)})
    return ids, warnings


def show_review(db, invoices, banks, lookback, lookahead):
    commits.setup(db)
    st.subheader('Synthetic allocation review')
    use_ai = st.checkbox('Send unresolved synthetic records to the configured AI provider')
    left,right = st.columns(2)
    resume = left.button('Continue reconciliation')
    fresh = right.button('Start fresh reconciliation')
    if resume or fresh:
        try:
            provider, model = configured_provider() if use_ai else (None,'offline')
            _, warnings = generate(db,invoices,banks,fresh,lookback,lookahead,provider,model)
            if warnings:
                with st.expander('Routing warnings and unresolved claims'):
                    st.json(warnings)
        except ValueError as exc:
            st.error(str(exc))
    from review_authorization import require_reviewer, ReviewAuthorizationError
    try:
        actor = require_reviewer()
    except ReviewAuthorizationError:
        actor = None
    choices = db.execute("""SELECT s.proposal,p.origin,p.state FROM m4_source s
                         JOIN m4_run_scope r USING(invoices,banks,scope)
                         JOIN m4_proposal p ON p.id=s.proposal
                         WHERE s.invoices=? AND s.banks=? ORDER BY s.rowid DESC""",(invoices,banks)).fetchall()
    if choices:
        labels = {r['proposal']: f"{r['origin']} / {r['state']} / {r['proposal'][:8]}" for r in choices}
        pid = st.selectbox('Allocation proposal', list(labels), format_func=labels.get)
        p = commits.review(db,pid)
        with st.expander(f"{p['origin']} / {p['state']} / {pid[:8]}"):
            projected = (p['validation'] or {}).get('remaining_after_commit', {})
            st.dataframe([{'Record': b['identifier'], 'Type': b['kind'], 'Customer': b['counterparty'],
                           'Currency': b['currency'], 'Current remaining': str(b['remaining']),
                           'Projected remaining at validation': projected.get(b['id'])} for b in p['balances']])
            labels = {b['id']: b['identifier'] for b in p['balances']}
            st.dataframe([{'Transaction': labels.get(e['bank_id']), 'Invoice': labels.get(e['invoice_id']),
                           'Proposed amount': e['amount']} for e in p['entries']])

            st.json({k:p[k] for k in ('evidence','validation','failure','actor','events')})
            try:
                if p['state'] in ('REVIEW_REQUIRED', 'PROPOSED'):
                    for label,decision in [('Approve',True),('Reject',False)]:
                        if st.button(label,key=label+pid,disabled=not actor or (decision and p['state']!='REVIEW_REQUIRED')):
                            commits.decide(db,pid,actor,decision)
                            st.rerun()
                if p['state']=='APPROVED' and st.button('Commit approved allocation',key='commit'+pid,disabled=not actor):
                    commits.commit(db,pid)
                    st.rerun()
                if p['state'] in ('STALE','FAILED') and st.button('Revalidate',key='retry'+pid):
                    commits.validate(db,pid)
                    st.rerun()
            except ValueError as exc:
                st.error(str(exc))
