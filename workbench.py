"""Internal reconciliation interface for existing imported datasets."""
import json
import streamlit as st
from ledger import bank_batch_warnings
from matching import allocations, manual_confirm_allocation, manual_deallocate, inspect
from allocation_balances import balances
from ai_allocation import run as run_allocation_intelligence, current_scope
from allocation_intelligence import decide as decide_allocation, withdraw_rejection
from server_config import ai_config
from customer_identity import add_alias, revoke_alias
from presentation import render_page_header, render_reconciliation_kpis

SETTLEMENT_BADGES = {'settled': '🟢 Settled', 'partially settled': '🟡 Partially settled',
                     'unsettled': '🔴 Unsettled', 'needs investigation': '⚪ Needs investigation'}


def invoice_references_by_payment(db, bank_batch):
    """Use the same active allocation states as the balance calculation."""
    references = {}
    rows = db.execute("""SELECT a.bank_record_id, i.id AS invoice_id, i.row_number, i.normalized
        FROM allocation a JOIN record b ON b.id=a.bank_record_id
        JOIN record i ON i.id=a.invoice_record_id
        WHERE b.batch_id=? AND a.state IN ('proposed','confirmed') AND a.workspace_id='local'
        ORDER BY i.row_number, i.id""", (bank_batch,))
    for row in rows:
        identifier = json.loads(row['normalized']).get('invoice_number') or f"Invoice row {row['row_number']} ({row['invoice_id']})"
        refs = references.setdefault(row['bank_record_id'], [])
        if identifier not in refs:
            refs.append(identifier)
    return references


def settlement_counts(items):
    counts = {status: 0 for status in SETTLEMENT_BADGES}
    for item in items:
        counts[item['settlement_status']] += 1
    return counts


def created_allocation_rows(db, allocation_ids, invoice_batch, bank_batch):
    """Show actual confirmed relationships and their current remaining balances."""
    if not allocation_ids:
        return []
    invoice_balances = {item['id']: item for item in balances(db, invoice_batch)}
    bank_balances = {item['id']: item for item in balances(db, bank_batch)}
    placeholders = ','.join('?' for _ in allocation_ids)
    rows = db.execute(f"""SELECT a.*, i.normalized AS invoice_data, b.normalized AS bank_data
        FROM allocation a JOIN record i ON i.id=a.invoice_record_id JOIN record b ON b.id=a.bank_record_id
        WHERE a.id IN ({placeholders}) AND a.state='confirmed' ORDER BY i.row_number, b.row_number""", allocation_ids)
    result = []
    for row in rows:
        invoice, bank = json.loads(row['invoice_data']), json.loads(row['bank_data'])
        ib, bb = invoice_balances.get(row['invoice_record_id']), bank_balances.get(row['bank_record_id'])
        result.append({'Invoice': invoice.get('invoice_number') or row['invoice_record_id'],
                       'Transaction': bank.get('transaction_id') or row['bank_record_id'],
                       'Allocated': row['amount_decimal'], 'Currency': row['currency'],
                       'Invoice remaining': str(ib['remaining']) if ib else 'Unavailable',
                       'Transaction remaining': str(bb['remaining']) if bb else 'Unavailable'})
    return result


def show_workbench(db):
    from review_authorization import require_reviewer, ReviewAuthorizationError, oidc_configured
    try:
        actor = require_reviewer()
        reviewer_authorized = True
    except ReviewAuthorizationError:
        actor = None
        reviewer_authorized = False
    render_page_header(
        'Reconciliation Workbench',
        'Reconcile imported invoices against bank transactions, review exceptions, and manage allocations.',
        'Reviewer active' if reviewer_authorized else 'Read-only view',
        'ok' if reviewer_authorized else 'warn',
    )
    if reviewer_authorized:
        if actor == 'local:reviewer':
            st.caption('Reviewer mode: local demo (`LEDGERLENS_LOCAL_REVIEWER=1`).')
    else:
        if oidc_configured():
            st.info('Sign in with an authorized reviewer account to approve, reject or manually change allocations.')
            if not getattr(st.user, 'is_logged_in', False) and st.button('Sign in as reviewer'):
                try:
                    st.login()
                except Exception as error:
                    st.error(str(error))
        else:
            st.info('Reviewer actions are locked. Set `LEDGERLENS_LOCAL_REVIEWER=1` for local demo mode, or configure OIDC reviewer authentication.')
    batches = db.execute("SELECT id, filename, sheet, created, kind FROM batch WHERE workspace_id='local' ORDER BY created DESC").fetchall()
    def choose(kind, label, container):
        options = {row['id']: row for row in batches if row['kind'] == kind}
        key = 'workbench-' + kind + '-batch'
        if st.session_state.get(key) not in options:
            st.session_state[key] = None
        return container.selectbox(label, [None, *options], key=key, format_func=lambda key: 'Select an import' if key is None else
                                   f"{options[key]['filename']} · {options[key]['sheet']} · {options[key]['created'][:19]}")
    sel_col1, sel_col2 = st.columns(2)
    invoice_batch = choose('invoice', 'Invoice register', sel_col1)
    bank_batch = choose('bank', 'Bank statement', sel_col2)
    if not invoice_batch or not bank_batch:
        return
    st.subheader('Dataset status')
    for kind, batch in [('invoice', invoice_batch), ('bank', bank_batch)]:
        rows = db.execute('SELECT row_number, accepted, issues FROM record WHERE batch_id=? ORDER BY row_number', (batch,)).fetchall()
        details = []
        for row in rows:
            issues = json.loads(row['issues'])
            errors = issues.get('errors', [])
            warnings = [d.get('message', '') for d in issues.get('diagnostics', []) if d.get('severity') == 'non-critical']
            details.append({'Row': row['row_number'], 'Status': 'Needs Attention' if errors else ('Ready' if row['accepted'] else 'Excluded blank row'), 'Errors': '; '.join(errors), 'Warnings': '; '.join(warnings)})
        st.write(f"{kind.title()} · Ready: {sum(r['accepted'] for r in rows)} · Needs Attention: {sum(bool(json.loads(r['issues']).get('errors')) for r in rows)} · Warnings: {sum(bool(d['Warnings']) for d in details)}")
        with st.expander(f'Inspect {kind} readiness and warnings'):
            st.dataframe(details)
        if kind == 'bank':
            for warning in bank_batch_warnings(db, batch):
                st.warning(warning['message'])
    st.caption('Use Imports and select the batch in Import history to inspect or correct a row.')
    w_col1, w_col2 = st.columns(2)
    lookback = w_col1.number_input('Days before invoice date', min_value=0, max_value=36500, value=30)
    lookahead = w_col2.number_input('Days after invoice date', min_value=0, max_value=36500, value=180)
    with st.expander('Customer aliases'):
        st.caption('Add an alias only after confirming both names identify the same customer.')
        with st.form('customer-alias-form', clear_on_submit=True):
            customer_name = st.text_input('Customer name')
            alias_name = st.text_input('Confirmed alias')
            save_alias = st.form_submit_button('Save alias')
        if save_alias:
            try:
                add_alias(db, customer_name, alias_name)
                st.success('Customer alias saved.')
            except ValueError as error:
                st.error(str(error))
        aliases = db.execute('SELECT customer_name, alias_name, alias_key, customer_key FROM customer_alias ORDER BY customer_name, alias_name').fetchall()
        if aliases:
            st.dataframe([{'Customer': row['customer_name'], 'Name': row['alias_name']} for row in aliases])
            for row in aliases:
                if row['alias_key'] != row['customer_key'] and st.button('Revoke alias: ' + row['alias_name'], key='revoke-alias-' + row['alias_key']):
                    try:
                        revoke_alias(db, row['alias_name'])
                        st.rerun()
                    except ValueError as error:
                        st.error(str(error))
    from m4_commit import synthetic_mode
    if synthetic_mode():
        from proposal_review import show_review
        show_review(db, invoice_batch, bank_batch, lookback, lookahead)
    else:
        st.subheader('AI payment allocation')
        st.caption('Verified references can be allocated deterministically. Unresolved cases use the configured AI provider; exceptions remain available for review.')
        provider, api_key, configured_model = ai_config()
        st.caption(f'AI fallback: {provider} · {configured_model} · ' + ('credential configured' if api_key else 'credential missing'))
        if provider == 'openrouter' and configured_model == 'nvidia/nemotron-3-ultra-550b-a55b:free':
            st.warning('NVIDIA asks users not to submit confidential or personal data to this free endpoint. Review the provider terms before sending financial records. https://openrouter.ai/nvidia/nemotron-3-ultra-550b-a55b:free')
        deterministic = st.checkbox('Deterministic reference routing', value=True,
            help='Resolve verified references locally first, then optionally send unresolved candidates to the configured AI provider. Turn this off to use the AI-only workflow.')
        if deterministic and not api_key:
            st.info('No AI API key is configured. Deterministic reconciliation will run locally and route unresolved transactions to human review.')
        elif not deterministic and not api_key:
            st.warning('AI-only reconciliation requires a configured AI provider and API key.')
        cols = st.columns(2)
        continue_run = cols[0].button('Continue reconciliation', type='primary', disabled=not deterministic and not api_key)
        fresh_run = cols[1].button('Start fresh reconciliation', disabled=not deterministic and not api_key)
        st.caption('Continue preserves applicable reconciliation decisions. Fresh starts from current balances with a separate decision-history scope. Both modes validate proposals before accepting them; ambiguous cases require review.')
        if continue_run or fresh_run:
            try:
                outcome = run_allocation_intelligence(db, invoice_batch, bank_batch, lookback, lookahead, mode='fresh' if fresh_run else 'continue', deterministic=deterministic, review_ai=True)
                if outcome.get('routing') is not None:
                    routing = outcome['routing']
                    st.subheader('Reconciliation results')
                    columns = st.columns(3)
                    columns[0].metric('Deterministically resolved transactions', routing['resolved_without_ai'])
                    columns[1].metric('Transactions sent to AI fallback', routing['sent_to_ai'])
                    columns[2].metric('Transactions requiring review', routing['manual_review_transactions'])
                    columns = st.columns(3)
                    columns[0].metric('Unmatched: no candidate', routing['unmatched_without_ai'])
                    columns[1].metric('AI returned no proposal', routing['ai_without_proposal'])
                    columns[2].metric('Allocation relationships created', len(outcome['executed']))
                    if routing.get('provider_failure'):
                        st.info(f"AI fallback skipped ({routing['provider_failure']}). Unresolved transactions were placed in review.")
                    st.caption('No AI proposal does not necessarily mean unmatched; review the unresolved transactions and run diagnostics.')
                    with st.expander('Transaction routing details', expanded=True):
                        st.dataframe(outcome.get('routing_details', []))
                    if outcome['executed']:
                        st.write('Allocations created in this run')
                        st.dataframe(created_allocation_rows(db, outcome['executed'], invoice_batch, bank_batch))
                st.success(f"Confirmed {len(outcome['executed'])} allocations; {len(outcome['review'])} proposals require review; {len(outcome['rejected'])} rejected.")
                with st.expander('AI proposals and reasoning'):
                    st.json({'model': outcome['model'], 'proposals': outcome['proposals']})
            except ValueError as error:
                st.error(str(error))
    runs = db.execute('''SELECT r.*, s.scope_id, s.mode FROM ai_allocation_run r LEFT JOIN ai_run_scope s ON s.run_id=r.id
                         WHERE r.invoice_batch=? AND r.bank_batch=? ORDER BY r.created DESC LIMIT 20''', (invoice_batch, bank_batch)).fetchall()
    with st.expander(f'AI run diagnostics ({len(runs)})'):
        st.caption('Requests and responses are stored locally and contain the selected financial records.')
        if runs:
            selected = st.selectbox('Select AI run', range(len(runs)),
                format_func=lambda index: f"{runs[index]['created']} · {runs[index]['mode'] or 'legacy'} · {runs[index]['model']} · {runs[index]['status']}")
            diagnostic = runs[selected]
            if diagnostic['error']:
                st.error(diagnostic['error'])
            for label, column in (('Request', 'request_json'), ('Raw response', 'response_json'),
                                  ('Parsed proposals', 'proposals_json'), ('Validation', 'validation_json'),
                                  ('Proposal outcomes', 'outcomes_json')):
                st.write(label)
                st.json(json.loads(diagnostic[column]) if diagnostic[column] else None)
    scope_id = current_scope(db, invoice_batch, bank_batch)
    reviews = db.execute("SELECT ar.* FROM allocation_review ar LEFT JOIN ai_review_scope s ON s.review_id=ar.id WHERE ar.invoice_batch=? AND ar.bank_batch=? AND ar.status='pending' AND COALESCE(s.scope_id,'legacy')=? ORDER BY ar.rowid", (invoice_batch, bank_batch, scope_id)).fetchall()
    with st.expander(f'Allocation exceptions ({len(reviews)})', expanded=bool(reviews)):
        for review in reviews:
            bank_info = json.loads(db.execute('SELECT normalized FROM record WHERE id=?', (review['bank_record_id'],)).fetchone()[0])
            with st.container(border=True):
                st.write(f"{review['reference']} · {bank_info.get('transaction_id') or 'Payment'} · {', '.join(json.loads(review['reasons']))}")
                amount = st.text_input('Proposed amount', value=review['amount_decimal'] or '', key='review-amount-' + review['id'])
                cols = st.columns(2)
                if cols[0].button('Approve allocation', type='primary', key='approve-' + review['id'], disabled=not reviewer_authorized or not review['invoice_record_id']):
                    try:
                        decide_allocation(db, review['id'], 'approved', amount, lookback, lookahead)
                        st.rerun()
                    except ValueError as error:
                        st.error(str(error))
                if cols[1].button('Reject proposal', key='reject-' + review['id'], disabled=not reviewer_authorized):
                    try:
                        decide_allocation(db, review['id'], 'rejected')
                        st.rerun()
                    except ValueError as error:
                        st.error(str(error))
    rejected = db.execute('''SELECT ar.*, i.normalized AS invoice_data, b.normalized AS bank_data
        FROM allocation_review ar LEFT JOIN record i ON i.id=ar.invoice_record_id JOIN record b ON b.id=ar.bank_record_id
        LEFT JOIN ai_review_scope s ON s.review_id=ar.id
        WHERE ar.invoice_batch=? AND ar.bank_batch=? AND ar.status='rejected' AND COALESCE(s.scope_id,'legacy')=? ORDER BY ar.rowid''',
        (invoice_batch, bank_batch, scope_id)).fetchall()
    pairs = {}
    for review in rejected:
        pair = (review['invoice_record_id'], review['bank_record_id'], review['reference'] if review['invoice_record_id'] is None else None)
        pairs.setdefault(pair, []).append(review)
    with st.expander(f'Rejected relationships ({len(pairs)})'):
        st.caption('Withdraw a rejection to allow the pair to be considered again. Existing allocations and their history remain unchanged. Duplicate rejections for the same pair are withdrawn together.')
        for items in pairs.values():
            item = items[0]
            invoice_data = json.loads(item['invoice_data']) if item['invoice_data'] else {}
            bank_data = json.loads(item['bank_data'])
            st.write(f"{invoice_data.get('invoice_number') or item['reference']} · {bank_data.get('transaction_id') or 'Payment'} · {len(items)} rejection(s)")
            if st.button('Withdraw rejection', key='withdraw-' + item['id'], disabled=not reviewer_authorized):
                try:
                    withdraw_rejection(db, item['id'])
                    st.rerun()
                except ValueError as error:
                    st.error(str(error))
    history = db.execute('''SELECT ar.reference, ar.status, ar.amount_decimal, ar.reasons,
                                  COALESCE(s.scope_id,'legacy') AS scope_id, s.source_run_id
                           FROM allocation_review ar LEFT JOIN ai_review_scope s ON s.review_id=ar.id
                           WHERE ar.invoice_batch=? AND ar.bank_batch=? ORDER BY ar.rowid DESC''', (invoice_batch, bank_batch)).fetchall()
    with st.expander(f'Reconciliation decision history ({len(history)})'):
        st.caption('Earlier reconciliation decisions remain available here. Current decisions are shown in the review sections above.')
        st.dataframe([{'Reference': row['reference'], 'Decision': row['status'], 'Amount': row['amount_decimal'],
                       'Reconciliation': row['scope_id'], 'Source run': row['source_run_id'],
                       'Reasons': '; '.join(json.loads(row['reasons']))} for row in history])
    result = inspect(db, invoice_batch, bank_batch, lookback, lookahead)
    st.write(f"Matching eligible · invoices: {len(result['eligible']['invoice'])} · bank transactions: {len(result['eligible']['bank'])}")
    stored = allocations(db, invoice_batch, bank_batch)
    invoice_items, bank_items = balances(db, invoice_batch), balances(db, bank_batch)
    render_reconciliation_kpis(invoice_items, bank_items, len(stored), len(reviews))
    st.subheader('Established matches')
    with st.expander('Allocation balances', expanded=True):
        st.caption('Active proposed and confirmed allocations reserve balance, including allocations to other imports. Reversed allocations are excluded.')
        references = invoice_references_by_payment(db, bank_batch)
        counts = settlement_counts(invoice_items)
        st.write('Invoices')
        summary = ' · '.join(f"{SETTLEMENT_BADGES[status]}: {counts[status]}" for status in ('settled', 'partially settled', 'unsettled'))
        if counts['needs investigation']:
            summary += f" · {SETTLEMENT_BADGES['needs investigation']}: {counts['needs investigation']}"
        st.caption(summary + f" · Total: {len(invoice_items)}")
        for items, label in ((invoice_items, None), (bank_items, 'Bank transactions')):
            if label:
                st.write(label)
            st.dataframe([{'Row': item['row'], 'Identifier': item['identifier'], 'Counterparty': item['counterparty'], 'Currency': item['currency'],
                           'Original': str(item['original']), 'Allocated': str(item['allocated']), 'Remaining': str(item['remaining']),
                           **({'Settlement': SETTLEMENT_BADGES[item['settlement_status']]} if item['kind'] == 'invoice' else
                              {'Allocated to invoice(s)': ', '.join(references.get(item['id'], [])) or 'Unallocated'}),
                           'Status': 'OK' if item['valid'] else 'Needs investigation'} for item in items])
    with st.expander('Confirm an allocation'):
        st.caption('Choose an invoice, a payment and an amount. Confirm each relationship explicitly, including payments shared across customers.')
        invoice_options = {item['id']: item for item in invoice_items if item['valid'] and item['remaining'] > 0}
        bank_options = {item['id']: item for item in bank_items if item['valid'] and item['remaining'] > 0}
        def option_label(options, key):
            if key is None:
                return 'Select a record'
            item = options[key]
            return f"Row {item['row']} · {item['identifier'] or key} · {item['counterparty'] or 'Counterparty not provided'} · {item['remaining']} {item['currency']} available"
        chosen_invoice = st.selectbox('Invoice to allocate', [None, *invoice_options], format_func=lambda key: option_label(invoice_options, key))
        chosen_bank = st.selectbox('Payment to allocate', [None, *bank_options], format_func=lambda key: option_label(bank_options, key))
        if chosen_invoice:
            invoice_data = json.loads(db.execute('SELECT normalized FROM record WHERE id=?', (chosen_invoice,)).fetchone()[0])
            if any(invoice_data.get(field) is not None for field in ('reported_paid', 'reported_outstanding')):
                st.warning('This invoice has reported payment observations. The available balance shown here does not deduct those observations; check their cutoff and avoid counting a payment twice.')
        chosen_amount = st.text_input('Allocation amount')
        if st.button('Confirm allocation', type='primary', disabled=not reviewer_authorized or not (chosen_invoice and chosen_bank)):
            try:
                manual_confirm_allocation(db, chosen_invoice, chosen_bank, chosen_amount, lookback, lookahead)
            except ValueError as error:
                st.error(str(error))
            else:
                st.success('Allocation confirmed.')
                st.rerun()
    for allocation in stored:
        with st.expander(f"Invoice row {allocation['invoice_row']} · bank row {allocation['bank_row']} · {allocation['amount_decimal']} {allocation['currency']}"):
            st.json(allocation)
            reverse_key = f"reverse-allocation-{allocation['id']}"
            if st.button('Reverse this allocation', key=reverse_key, disabled=not reviewer_authorized):
                st.session_state['pending-reversal'] = allocation['id']
            if st.session_state.get('pending-reversal') == allocation['id']:
                st.warning('Reverse this allocation and restore its amount to both records?')
                if st.button('Confirm reversal', key=f"confirm-{reverse_key}"):
                    try:
                        manual_deallocate(db, allocation['id'], allocation['invoice_record_id'])
                    except ValueError as error:
                        st.error(str(error))
                    else:
                        st.session_state.pop('pending-reversal', None)
                        st.rerun()
                if st.button('Cancel reversal', key=f"cancel-{reverse_key}"):
                    st.session_state.pop('pending-reversal', None)
                    st.rerun()
    if not stored:
        st.write('No established matches.')
    def display(items):
        return [{'Row': item['row'], 'Record ID': item['id'],
                 'Amount': str(item.get('remaining', item['amount'])),
                 'Identifier': item['data'].get('invoice_number') or item['data'].get('transaction_id'),
                 'Counterparty': item['data'].get('counterparty'),
                 'Status': item.get('settlement_status', 'unsettled')} for item in items]
    st.subheader('Unmatched invoices')
    st.dataframe(display(result['unmatched_invoices'] + [c['invoice'] for c in result['matches']]))
    st.subheader('Unmatched bank transactions')
    st.dataframe(display(result['unmatched_banks'] + [c['bank'] for c in result['matches']]))
    st.caption(f"{len(result['matches'])} unambiguous candidate pairs identified.")
    st.subheader('Ineligible records')
    with st.container(height=400, border=True):
        headings = st.columns([1, 3, 1, 3, 1.3])
        for column, label in zip(headings, ('Type', 'Record ID', 'Row', 'Reasons', 'Action')):
            column.markdown(f'**{label}**')
        for item in result['ineligible']:
            active = None
            if 'Already allocated' in item['reasons']:
                active = db.execute("""SELECT a.id, i.row_number AS invoice_row, b.row_number AS bank_row,
                                          ib.filename AS invoice_file, bb.filename AS bank_file
                                   FROM allocation a JOIN record i ON i.id=a.invoice_record_id
                                   JOIN record b ON b.id=a.bank_record_id
                                   JOIN batch ib ON ib.id=i.batch_id JOIN batch bb ON bb.id=b.batch_id
                                   WHERE a.workspace_id='local' AND a.state IN ('proposed','confirmed')
                                     AND (a.invoice_record_id=? OR a.bank_record_id=?)""", (item['id'], item['id'])).fetchone()
            columns = st.columns([1, 3, 1, 3, 1.3], vertical_alignment='center')
            columns[0].write(item['type'])
            columns[1].write(item['id'])
            columns[2].write(item['row'])
            columns[3].write(', '.join(item['reasons']))
            if not active:
                continue
            key = f"deallocate-{item['id']}-{active['id']}"
            if columns[4].button('Deallocate', key=key, disabled=not reviewer_authorized):
                st.session_state['pending-deallocation'] = (active['id'], item['id'])
            if st.session_state.get('pending-deallocation') == (active['id'], item['id']):
                st.warning(f"Release the existing allocation between invoice row {active['invoice_row']} "
                           f"({active['invoice_file']}) and bank row {active['bank_row']} ({active['bank_file']})? "
                           "Both records will return to eligibility checks; no new match will be confirmed.")
                if st.button('Confirm deallocation', key=f'confirm-{key}'):
                    try:
                        manual_deallocate(db, active['id'], item['id'])
                    except ValueError as error:
                        st.error(str(error))
                    else:
                        st.session_state.pop('pending-deallocation', None)
                        st.rerun()
                if st.button('Cancel', key=f'cancel-{key}'):
                    st.session_state.pop('pending-deallocation', None)
                    st.rerun()
    st.subheader('Ambiguous candidates')
    st.dataframe([{'Invoice row': c['invoice']['row'], 'Bank row': c['bank']['row'],
                   'Evidence': ', '.join(c['evidence'])} for c in result['ambiguous']])
    st.subheader('Evidence or payment conflicts')
    st.dataframe([{'Invoice row': c['invoice']['row'], 'Bank row': c['bank']['row'],
                   'Reason': c['reason'], 'Evidence': ', '.join(filter(None, c['evidence']))} for c in result['conflicts']])
