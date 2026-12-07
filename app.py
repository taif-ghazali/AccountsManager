import io

import json

from itertools import islice

from hashlib import sha256



import streamlit as st

from openpyxl import Workbook



from batch_export import export_batch

from ledger import bank_batch_warnings, connect, correct_bank_record, correct_record, detect_header_row, import_excel, inspect_table_dates, workbook, table_headers

from ai_mapping import classify_structure, detect_columns, deterministic_analysis, hybrid_needed, mapping_cache_key, worksheet_sample, worksheet_context

from mapping import field_search, matching_header, suggest_mapping

from server_config import ai_config

from currency_detection import inspect_table_currency

from presentation import (apply_theme, display_value, field_label, mapping_review,

                          render_header_chips, render_page_header, render_sidebar_summary, validation_message)

from normalization import CURRENCY_CODES, transaction_direction

from reconciliation import PAYMENT_FIELDS, inspect_invoice_basis

from import_history_ui import HISTORY_KEY, delete_saved_import, show_development_reset, sync_import_history

from record_schema import (FIELDS, GROUPS, INVOICE_DIRECTIONS, INVOICE_IDENTITY_FIELDS, INVOICE_TOTAL_FIELDS,

                           source_label, validate_source_mapping)



class DocumentSelectionPending(Exception):

    """Keep import history available until a document type is selected."""





st.set_page_config(page_title='LedgerLens · Imports', layout='wide')

apply_theme()

from m4_commit import synthetic_mode, synthetic_path
db = connect(synthetic_path()) if synthetic_mode() else connect()
sync_import_history(db, st.session_state)

show_development_reset(db)

if '_history_reset_notice' in st.session_state:

    cleared = st.session_state.pop('_history_reset_notice')

    st.success(f"Import history cleared: {cleared['batch']} batches, {cleared['record']} records, "

               f"{cleared['allocation']} allocations and {cleared['audit']} audit events.")

if '_history_reset_error' in st.session_state:

    st.error(st.session_state.pop('_history_reset_error'))

if '_import_delete_notice' in st.session_state:

    st.success(st.session_state.pop('_import_delete_notice'))



st.sidebar.markdown('<div class="ll-sidebar-brand"><div class="ll-brand-title">LedgerLens</div><div class="ll-brand-sub">Financial Reconciliation</div></div>', unsafe_allow_html=True)

page = st.sidebar.radio('Page', ['Imports', 'Reconciliation Workbench'])

provider, api_key, model = ai_config()

render_sidebar_summary(db, provider, model, bool(api_key))

if page == 'Reconciliation Workbench':

    from workbench import show_workbench

    try:

        show_workbench(db)

    finally:

        db.close()

    st.stop()



render_page_header(
    'Imports & Normalization',
    'Upload invoice registers or bank statements, verify column mappings, and inspect normalized records.',
    'Local workspace',
    'neutral',
)





def sample():

    book = Workbook()

    invoices = book.active

    invoices.title = 'Sales Invoices'
    invoices.append(['invoice_number', 'counterparty', 'invoice_amount (₹)', 'invoice_date', 'description', 'Project'])
    invoices.append(['INV-101', 'Acme Corp', '15,000.00', '2026-10-01', 'Monthly retainer', 'Retainer'])
    invoices.append(['INV-102', 'Beta Traders', '50,000.00', '2026-10-02', 'Cloud migration phase 1', 'Migration'])
    invoices.append(['INV-103', 'Gamma Logistics', '12,000.00', '2026-10-03', 'Freight batch A', 'Logistics'])
    invoices.append(['INV-104', 'Gamma Logistics', '18,000.00', '2026-10-04', 'Freight batch B', 'Logistics'])
    invoices.append(['INV-105', 'Delta Systems', '25,000.00', '2026-10-25', 'Q4 license advance', 'Licensing'])
    invoices.append(['INV-106', 'Epsilon Ltd', 'unknown', '2026-10-06', 'Needs amount correction', 'Support'])

    bank = book.create_sheet('Bank')

    bank.append(['transaction_id', 'transaction_date', 'signed_amount (₹)', 'counterparty', 'description', 'reference', 'Branch'])
    bank.append(['TX-101', '2026-10-03', '15000.00', 'Acme Corp', 'NEFT payment INV-101', 'NEFT101', 'Mumbai'])
    bank.append(['TX-102', '2026-10-05', '20000.00', 'Beta Traders', 'Part payment INV-102', 'NEFT102', 'Pune'])
    bank.append(['TX-103', '2026-10-06', '30000.00', 'Gamma Logistics', 'INV-103: 12000; INV-104: 18000', 'RTGS103', 'Delhi'])
    bank.append(['TX-104', '2026-08-15', '10000.00', 'Delta Systems', 'Advance payment INV-105', 'UPI104', 'Bengaluru'])
    bank.append(['TX-105', '03/04/2026', '500.00', 'Epsilon Ltd', 'Ambiguous date example', None, 'Pune'])

    output = io.BytesIO()

    book.save(output)

    return output.getvalue()





with st.container(border=True):
    s_col1, s_col2 = st.columns([1.2, 2.8], vertical_alignment='center')
    with s_col1:
        st.download_button('Download sample Excel workbook', sample(), 'ledgerlens-sample.xlsx', use_container_width=True)
    with s_col2:
        with st.expander('Try the sample'):
            st.write('Download the workbook, upload it below, and import Sales Invoices and Bank. Then open Reconciliation Workbench to run deterministic reconciliation on exact, partial, grouped, and advance-review examples. Extra columns such as Project and Branch remain visible.')



uploaded = st.file_uploader('Invoice register or bank statement', type=['xlsx', 'csv'], key='imports-upload')

if uploaded:

    try:

        content = uploaded.getvalue()

        book = workbook(content, uploaded.name)

        try:

            left, right = st.columns(2)

            kind = 'auto'

            sheets = book.sheetnames

            sheet = right.selectbox('Sheet', book.sheetnames, key='imports-sheet')

            header_detection = detect_header_row(book[sheet])

            header_key = sha256(content).hexdigest() + '-' + sheet

            st.caption(f"Detected header row {header_detection['row']} · {header_detection['confidence']} confidence")

            header_row = st.number_input('Header row', min_value=1, max_value=max(1, book[sheet].max_row or 1),

                                         value=header_detection['row'], key='header-row-' + header_key)

            header_confirmed = True

            if header_detection['confidence'] != 'high':

                header_confirmed = st.checkbox('I have confirmed the header row',

                                                key='confirm-header-' + header_key + '-' + str(header_row))

            st.caption('Selected header row')

            render_header_chips([str(value) if value is not None else '' for value in

                                 next(book[sheet].iter_rows(min_row=header_row, max_row=header_row, values_only=True), ())])

            iterator = book[sheet].iter_rows(min_row=header_row, values_only=True)

            headers = table_headers(book, sheet, header_row)

            next(iterator, None)

            labels = [source_label(i, header) for i, header in enumerate(headers, 1)]

            preview_rows = list(islice(iterator, 20))

            preview = [{label: str(value) if value is not None else '' for label, value in zip(labels, row)}

                       for row in preview_rows]

            st.subheader('Source preview')

            st.dataframe(preview, width='stretch')

            identity = mapping_cache_key(content, sheet, header_row, kind, provider + ':' + model, uploaded.name)

            analysis_key = 'analysis-' + identity

            error_key = 'analysis-error-' + identity

            if analysis_key not in st.session_state:

                local = deterministic_analysis(headers, kind, uploaded.name, sheet, allow_partial=True, rows=preview_rows)

                if local is not None and (not api_key or not hybrid_needed(local, headers, kind)):

                    st.session_state[analysis_key] = local

            if api_key and st.button('Analyze again', key='retry-' + identity):

                st.session_state.pop(analysis_key, None)

                st.session_state.pop(error_key, None)

            if api_key and analysis_key not in st.session_state and error_key not in st.session_state:

                sample_rows, cell_metadata = worksheet_sample(book[sheet], header_row, len(headers))

                context = worksheet_context(book[sheet], header_row, headers, header_detection)

        finally:

            book.close()

        currency_display = st.empty()

        st.subheader('Confirm detected columns')

        if not api_key and analysis_key not in st.session_state:

            st.info('AI column detection is awaiting server configuration. You can select columns manually.')

        elif analysis_key not in st.session_state and error_key not in st.session_state:

            with st.spinner('AI is reading the headers and sample rows…'):

                try:

                    st.session_state[analysis_key] = detect_columns(

                        headers, sample_rows, kind, api_key, model, sheet, filename=uploaded.name,

                        sheets=sheets, metadata=cell_metadata, header_row=header_row, workbook_context=context, provider=provider)

                except ValueError as error:

                    st.session_state[error_key] = str(error)

                    fallback = deterministic_analysis(headers, kind, uploaded.name, sheet, allow_partial=True, rows=preview_rows)

                    if fallback is not None:

                        st.session_state[analysis_key] = fallback

        if error_key in st.session_state:

            st.warning('AI analysis could not complete. ' + st.session_state[error_key]

                       + ' You can review the available mappings or analyze again.')

        analysis = st.session_state.get(analysis_key, {'mapping': {}, 'notes': {}, 'extras': {}})

        for warning in analysis.get('warnings', []):

            st.warning(warning)

        detected_kind = analysis.get('kind')

        needs_review = analysis.get('requires_confirmation', True)
        if not detected_kind:
            st.caption(classify_structure(headers, preview_rows)[1])

        if detected_kind:

            st.write(f"Detected document type: {analysis.get('document_type', detected_kind).replace('_', ' ').title()} · {analysis.get('confidence', 'unknown')} confidence")

            if analysis.get('reason'):

                st.caption(analysis['reason'])

            if needs_review:

                st.warning(analysis.get('reason') or 'Review the document type and mappings.')

        with st.expander('Document type and direction', expanded=not detected_kind or needs_review):

            kind = st.selectbox('Record type', ['invoice', 'bank'],

                                index=['invoice', 'bank'].index(detected_kind) if detected_kind else None,

                                placeholder='Select invoice or bank', key='kind-' + identity)

            if kind is None:

                st.warning('Document type is uncertain. Select invoice or bank to review mappings.')

                raise DocumentSelectionPending()

            direction = 'bank'

            if kind == 'invoice':

                suggestion = analysis.get('direction_suggestion')

                if suggestion and suggestion.get('evidence'):

                    st.caption(f"AI direction assessment · {suggestion.get('value') or 'Unresolved'} · {suggestion['confidence']} confidence · {suggestion['evidence']}")

                default_direction = analysis.get('invoice_direction')

                direction = st.selectbox('Invoice direction', INVOICE_DIRECTIONS,

                    index=INVOICE_DIRECTIONS.index(default_direction) if default_direction else None,

                    key='direction-' + identity, placeholder='Choose invoice direction')

        suggestions = analysis['mapping'] if kind == detected_kind else {}

        local_notes = {}

        if kind != detected_kind:

            local, local_notes = suggest_mapping(headers, preview_rows, kind)

            suggestions = {field: column for field, column in local.items()

                           if list(local.values()).count(column) == 1}

        identity = identity + '-' + kind

        if kind == detected_kind:

            for issue in analysis.get('issues', []):

                if issue['severity'] != 'informational':

                    st.warning(field_label(issue['field']) + ' · ' + issue['message'])

        required_fields = ['invoice_number', 'counterparty', 'invoice_amount'] if kind == 'invoice' else ['transaction_date']

        if kind == 'bank' and not any(field in suggestions for field in ('signed_amount', 'debit', 'credit', 'unsigned_amount')):

            required_fields.append('signed_amount')

        shown = list(dict.fromkeys(list(suggestions) + required_fields))

        with st.expander('Additional optional fields'):

            available = [field for field in FIELDS[kind] if field not in shown]

            st.caption('Select a LedgerLens field, then assign its source Excel column below.')

            query = st.text_input('Search LedgerLens fields', key='field-search-' + identity)

            filtered = field_search(available, query)

            selected_fields = st.multiselect('Add mappings', filtered,

                format_func=lambda field: field_label(field), key='add-' + identity)

            shown.extend(selected_fields)

            for group, fields in GROUPS.items():

                relevant = [field_label(field) for field in fields if field in available]

                if relevant:

                    st.caption(group + ' · ' + ', '.join(relevant))

        mapping = dict(suggestions)

        with st.expander('Select or correct columns', expanded=not suggestions):

            for field in shown:

                options = ['Unmapped'] + labels

                chosen = st.selectbox(field_label(field), options,

                    index=options.index(suggestions.get(field, 'Unmapped')), key=f'{identity}-{field}')

                if chosen == 'Unmapped':

                    mapping.pop(field, None)

                else:

                    mapping[field] = chosen

        if kind == 'bank' and any(

                matching_header(mapping[field].partition(': ')[2]) in ('txn category', 'transaction category')

                for field in ('payment_channel', 'transaction_type') if field in mapping):

            st.warning('Transaction category may describe a payment method or transaction type. Review the mapping.')

        settings_key = 'settings-' + identity + json.dumps(mapping, sort_keys=True)

        if settings_key not in st.session_state:

            book = workbook(content, uploaded.name)

            try:

                st.session_state[settings_key] = (

                    inspect_table_currency(book[sheet], header_row, mapping),

                    inspect_table_dates(book[sheet], header_row, mapping, getattr(book, 'epoch', None))[1],

                    inspect_invoice_basis(book[sheet], header_row, mapping) if kind == 'invoice' else None,

                )

            finally:

                book.close()

        evidence, date_evidence, basis_policy = st.session_state[settings_key]

        inferred_currency = evidence['inferred']

        currency = inferred_currency

        conflict_confirmed = True

        currency_options = list(dict.fromkeys(evidence['codes'] + ['INR', *CURRENCY_CODES.split('|')]))

        with currency_display.container():

            if inferred_currency:

                st.success(f"Currency inferred · {inferred_currency} · {evidence['reason']}")

                with st.expander('Currency settings'):

                    currency = st.selectbox('Fallback currency', currency_options,

                                            index=currency_options.index(inferred_currency), key='fallback-' + settings_key)

            elif evidence['needs_fallback']:

                st.caption(f"{evidence['needs_fallback']} rows need a currency. The fallback applies only to those rows.")

                currency = st.selectbox('Confirm fallback currency', currency_options, index=None,

                                        placeholder='Choose a currency', key='manual-fallback-' + identity)

            if evidence['conflicting']:

                codes = ', '.join(evidence['codes'])

                st.warning('Conflicting currency evidence' + (f' · {codes}' if codes else ''))

                conflict_confirmed = st.checkbox('I have reviewed the conflicting currency evidence',

                                                 key='currency-conflict-' + settings_key)

            if evidence['invalid']:

                st.warning(f"{evidence['invalid']} rows contain an invalid currency value.")

            hint = analysis.get('currency_hint')

            if not inferred_currency and hint and hint['source_column'] in mapping.values():

                st.caption(f"AI suggestion · {hint['value']} · {hint['confidence']} confidence · {hint['evidence']}")

        for field, count in evidence['invalid_amounts'].items():

            st.warning(f'{field_label(field)} contains {count} amounts that require review.')

        date_overrides = {}

        for field, report in date_evidence.items():

            column = mapping[field]

            label = field_label(field)

            if len(report['orders']) > 1 and report['ambiguous']:

                st.warning(f'{label} contains conflicting date conventions.')

            if report['invalid']:

                st.warning(f"{label} contains {report['invalid']} invalid date values.")

            if not report['ambiguous'] or report['inferred']:

                continue

            selection = ('Use inferred convention' if report['inferred'] else 'Flag ambiguous dates for review')

            if report['inferred']:

                st.caption(f"{label} · {report['inferred'].replace('_', ' ').title()} inferred from the source column")

            else:

                st.warning(f"{label} contains {report['ambiguous']} dates that need a convention.")

                hint = analysis.get('date_hints', {}).get(column)

                if hint:

                    st.caption(f"AI suggestion · {hint['value'].replace('_', ' ')} · {hint['confidence']} confidence · {hint['evidence']}")

            chosen = st.selectbox(f'{label} convention', [selection, 'Day first', 'Month first'],

                                  key=f'date-order-{settings_key}-{field}')

            if chosen != selection:

                date_overrides[field] = chosen.lower().replace(' ', '_')

        review = analysis if kind == detected_kind else {'mapping': suggestions, 'notes': local_notes, 'mapping_origins': {field: 'deterministic' for field in suggestions}}

        review_rows = mapping_review(mapping, review)

        st.dataframe(review_rows, hide_index=True, width='stretch')

        sources = [row['Source'] for row in review_rows]

        unresolved_count = sum(1 for field, note in review.get('notes', {}).items()

                               if field not in mapping and note != 'Recognized column name')

        uncertain_count = sum(row['Review'] in ('Needs review', 'Suggested') for row in review_rows)

        unmapped_source_count = len(set(labels) - set(mapping.values()))

        st.caption(f"Mapping summary · Deterministic: {sources.count('Deterministic')} · AI: {sources.count('AI suggested')} · User selected: {sources.count('User selected')} · Suggestions needing review: {unresolved_count + uncertain_count} · Unmapped source columns: {unmapped_source_count}")

        unresolved = [{'Field': field_label(field), 'Reason': note} for field, note in review.get('notes', {}).items()

                      if field not in mapping and note != 'Recognized column name']

        if unresolved:

            st.write('Unresolved or conflicting mappings')

            st.dataframe(unresolved, hide_index=True, width='stretch')

        if analysis['extras']:

            st.write('Additional information detected')

            st.dataframe([{'Excel column': column, 'Meaning': meaning} for column, meaning in analysis['extras'].items()], hide_index=True)

        reconciliation_field = None

        if basis_policy and any(field in mapping for field in PAYMENT_FIELDS):

            totals = [field for field in INVOICE_TOTAL_FIELDS if field in mapping]

            suggested_basis = basis_policy['field']

            recommendation = basis_policy.get('recommendation')

            if suggested_basis:

                st.caption(f'Reconciliation basis · {mapping[suggested_basis]} · {basis_policy["rationale"]}')

            elif basis_policy['state'] == 'ambiguous':

                st.warning(basis_policy['rationale'] + ' You can also review individual records after import.')

            if recommendation and not suggested_basis:

                st.info(f'Suggested basis · {mapping[recommendation["field"]]} · {recommendation["explanation"]} Confirm a column below to apply it.')

            elif recommendation and basis_policy['method'] == 'statistically-inferred':

                st.caption('Statistically inferred from the column meanings and repeated payment observations.')

            if len(totals) > 1 and basis_policy['state'] != 'selected':

                reconciliation_field = st.selectbox(

                    'Confirm reconciliation basis for this import', totals, index=None,

                    format_func=lambda field: f'{field_label(field)} · {mapping[field]}',

                    placeholder='Choose a column to confirm', key='reconciliation-' + settings_key)

        required = ['invoice_amount'] if kind == 'invoice' else ['transaction_date']

        missing = [field for field in required if field not in mapping]

        if evidence['needs_fallback'] and currency is None:

            missing.append('fallback currency')

        if kind == 'bank':

            has_amount = ('signed_amount' in mapping or any(f in mapping for f in ('debit', 'credit')) or all(f in mapping for f in ('unsigned_amount', 'transaction_type')))

            if not has_amount:

                missing.append('signed amount, debit/credit, or amount with transaction type')

        if kind == 'invoice' and not any(field in mapping for field in INVOICE_IDENTITY_FIELDS):

            missing.append('invoice number, reference, counterparty, or external ID')

        if direction is None:

            missing.append('invoice direction')

        if missing and not (error_key in st.session_state and analysis_key not in st.session_state):

            st.warning('Please review the required import settings and columns. Missing ' + ', '.join(missing))

        mapping_error = None

        try:

            validate_source_mapping(mapping, kind, labels)

        except ValueError as error:

            mapping_error = str(error)

            st.warning(mapping_error)

        classification_confirmed = True

        if needs_review:

            classification_confirmed = st.checkbox('I have reviewed the document type and uncertain mappings',

                                                    key='confirm-' + identity)

        st.caption('Extra columns are preserved with each source row. Confirm that the detected fields describe your data correctly.')

        if st.button('Confirm mappings and import', type='primary',

                     disabled=bool(missing or mapping_error or not classification_confirmed or not conflict_confirmed or not header_confirmed)):

            fallback = None if currency == inferred_currency else currency

            batch_id = import_excel(db, content, uploaded.name, sheet, header_row, mapping, kind, fallback, direction,

                                    analysis=st.session_state.get(analysis_key), date_overrides=date_overrides,

                                    reconciliation_field=reconciliation_field)

            st.session_state['selected_import'] = batch_id

            st.session_state[HISTORY_KEY] = st.session_state.get(HISTORY_KEY, set()) | {batch_id}

            counts = db.execute('SELECT accepted, issues FROM record WHERE batch_id=?', (batch_id,)).fetchall()

            ready = sum(row['accepted'] for row in counts)

            attention = sum(bool(json.loads(row['issues']).get('errors')) for row in counts)

            duplicates = sum(any('duplicate' in item['message'].lower() for item in json.loads(row['issues']).get('diagnostics', [])) for row in counts)

            blanks = len(counts) - ready - attention

            if duplicates:

                st.warning(f'{duplicates} potential duplicate rows were retained for review.')

            if blanks:

                st.info(f'{blanks} blank rows retained in the source and excluded from financial records.')

            if attention:

                st.warning(f'{ready} records imported successfully. {attention} records require attention.')

            elif ready:

                st.success(f'Import processed successfully. {ready} records are ready.')

        with st.expander('Processing details'):

            if error_key in st.session_state:

                st.write(st.session_state[error_key])

            if analysis.get('reason'):

                st.write(analysis['reason'])

            st.dataframe(mapping_review(analysis.get('mapping', {}), analysis), hide_index=True)

            if analysis.get('issues'):

                st.dataframe([{'Field': field_label(issue['field']), 'Severity': issue['severity'],

                               'Explanation': issue['message']} for issue in analysis['issues']], hide_index=True)

            with st.expander('Raw analysis'):

                st.json(analysis)

    except DocumentSelectionPending:

        pass

    except Exception as error:

        st.error(f'Could not import this file: {error}')



st.divider()

st.subheader('Import history')



@st.dialog('Delete import permanently')

def confirm_delete_import(batch):

    st.write(f"Delete {batch['filename']} · {batch['sheet']} · {batch['created'][:26]}?")

    st.warning('This permanently removes the saved file, records, processing history, and associated reconciliation matches.')

    if st.button('Permanently delete import', type='primary'):

        try:

            delete_saved_import(batch['id'])

        except Exception as error:

            st.error(f'Could not delete this import: {error}')

        else:

            st.session_state['_import_delete_notice'] = f"Deleted import {batch['filename']}."

            db.close()
            st.rerun(scope='app')



batches = db.execute("SELECT id, filename, sheet, created, kind FROM batch WHERE workspace_id='local' ORDER BY created DESC").fetchall()

selected = None

if batches:

    by_id = {b['id']: b for b in batches}

    if st.session_state.get('selected_import') not in by_id:

        st.session_state['selected_import'] = None

    selected = st.selectbox('Import', [None] + list(by_id), index=0, key='selected_import',

                            placeholder='Choose an import', format_func=lambda key: 'None' if key is None else f"{by_id[key]['filename']} · {by_id[key]['sheet']} · {by_id[key]['created'][:26]}")

else:

    st.info('Upload a workbook to create the first import.')

if batches and selected is None:

    st.info('Choose an import to inspect its records.')

if selected is not None:

    if st.button('Delete selected import', key='delete-selected-import'):

        confirm_delete_import(by_id[selected])

    rows = db.execute('SELECT * FROM record WHERE batch_id=? ORDER BY row_number', (selected,)).fetchall()

    accepted = sum(r['accepted'] for r in rows)

    a, b, c, d = st.columns(4)

    a.metric('Rows retained', len(rows))

    b.metric('Accepted', accepted)

    attention = sum(bool(json.loads(r['issues']).get('errors')) for r in rows)

    c.metric('Needs attention', attention)

    warning_count = sum(any(item.get('severity') == 'non-critical' for item in json.loads(r['issues']).get('diagnostics', [])) for r in rows)

    d.metric('Warnings', warning_count)

    if by_id[selected]['kind'] == 'bank':

        for warning in bank_batch_warnings(db, selected):

            st.warning(warning['message'])

    view = st.radio('Show records', ['All records', 'Needs attention', 'Warnings', 'Ready'], horizontal=True, key='imports-view')

    query = st.text_input('Search imported rows', key='imports-query')

    visible = [r for r in rows if query.lower() in (r['normalized'] + r['original']).lower()

               and (view != 'Needs attention' or json.loads(r['issues']).get('errors'))

               and (view != 'Warnings' or any(item.get('severity') == 'non-critical' for item in json.loads(r['issues']).get('diagnostics', [])))

               and (view != 'Ready' or r['accepted'])]

    summaries = []

    for row in visible:

        value = json.loads(row['normalized'])

        errors = json.loads(row['issues']).get('errors', [])

        summary = {'Row': row['row_number'], 'Status': 'Needs attention' if errors else ('Ready' if row['accepted'] else 'Excluded blank row'),

                          'Identifier': value.get('invoice_number') or value.get('transaction_id') or value.get('external_id'),

                          'Counterparty': value.get('counterparty'), 'Amount': value.get('invoice_amount') if by_id[selected]['kind'] == 'invoice' else value.get('signed_amount'),

                          'Currency': value.get('currency'), 'Date': value.get('invoice_date') or value.get('transaction_date')}

        if by_id[selected]['kind'] == 'bank':

            summary['Narration'] = value.get('narration', value.get('description'))

            summary['Direction'] = value.get('transaction_direction') or ''

        summaries.append(summary)

    st.dataframe(summaries, width='stretch', hide_index=True)

    if visible:

        index = st.selectbox('Inspect source row', range(len(visible)), format_func=lambda i: f"Excel row {visible[i]['row_number']}", key='imports-source-row')

        record = visible[index]

        st.caption(f"{by_id[selected]['filename']} · {by_id[selected]['sheet']} · Row {record['row_number']} · Record {record['id']}")

        normalized = json.loads(record['normalized'])

        if by_id[selected]['kind'] == 'bank':

            from bank_relationships import bank_relationship_state

            relationship_info = bank_relationship_state(db, record['id'])

            for link in relationship_info['relationships']:

                st.warning(f"{link['type'].title()} link · {link['state']} · {link['source_transaction_id']} · {link['reason']}")

            for blocker in relationship_info['blockers']:

                st.warning(blocker)

        if by_id[selected]['kind'] == 'bank' and 'transaction_direction' not in normalized:

            direction = transaction_direction(normalized.get('signed_amount'))

            if direction is not None:

                normalized['transaction_direction'] = direction

        issues = json.loads(record['issues'])

        for diagnostic in issues.get('diagnostics', []):

            severity = diagnostic.get('severity')

            field = diagnostic.get('field')

            provenance = normalized.get('provenance', {}).get(field, {})

            original_value = provenance.get('original_value')

            detail = (validation_message(diagnostic) + f" Source value: {original_value!s}"

                      if original_value is not None and str(original_value).strip() else validation_message(diagnostic))

            if severity == 'critical':

                st.error(detail)

            elif severity == 'non-critical':

                st.warning(detail)

            elif severity == 'informational':

                st.caption(detail)

        if not issues.get('diagnostics'):

            for error in issues.get('errors', []):

                st.error(str(error) + ' Review the source row and mapping, then import again.')

        details, source, diagnostics = st.tabs(['Record details', 'Original source', 'Processing details'])

        with details:

            for group, fields in GROUPS.items():

                populated = {field_label(field): display_value(field, normalized[field]) for field in fields if normalized.get(field) is not None}

                if populated:

                    st.write(group)

                    st.dataframe([{'Field': field, 'Value': value} for field, value in populated.items()], hide_index=True, width='stretch')

            if normalized.get('extra_fields'):

                st.write('Additional information')

                st.dataframe([{'Column': key, 'Value': str(value['value'])} for key, value in normalized['extra_fields'].items()], hide_index=True)

            if by_id[selected]['kind'] == 'invoice' and normalized:

                basis = normalized.get('reconciliation_basis')

                if basis:

                    if basis['field']:

                        value = display_value(basis['field'], basis['value']) or 'Unavailable'

                        st.caption(f'Reconciliation basis · {field_label(basis["field"])} · {value} · {basis["method"]}')

                    st.caption(basis['rationale'])

                if any(normalized.get(field) is not None for field in INVOICE_TOTAL_FIELDS):

                    provenance = normalized.get('provenance', {})

                    totals = [field for field in INVOICE_TOTAL_FIELDS if normalized.get(field) is not None

                              and field in provenance]

                    if basis and basis['state'] == 'ambiguous' and totals:

                        with st.form('basis-' + record['id']):

                            chosen_basis = st.selectbox(

                                'Confirm reconciliation basis for this row', totals, index=None,

                                format_func=lambda field: f'{field_label(field)} · {display_value(field, normalized[field])}')

                            if st.form_submit_button('Save reconciliation basis') and chosen_basis is not None:

                                try:

                                    correct_record(db, record['id'], {}, reconciliation_field=chosen_basis)

                                    db.close()

                                    st.rerun()

                                except ValueError as error:

                                    st.error(str(error))

                blocking = [item['field'] for item in issues.get('diagnostics', [])

                            if item.get('severity') == 'critical' and item.get('field') in FIELDS['invoice']]

                blocking = list(dict.fromkeys(blocking))

                if blocking:

                    st.subheader('Correct required fields')

                    with st.form('corrections-' + record['id']):

                        corrections = {}

                        for field in blocking:

                            provenance = normalized.get('provenance', {}).get(field, {})

                            current = normalized.get(field)

                            if current is None:

                                current = provenance.get('original_value')

                            corrections[field] = st.text_input(

                                field_label(field), value='' if current is None else str(current),

                                key='correction-' + record['id'] + '-' + field)

                        if st.form_submit_button('Save Correction'):

                            try:

                                correct_record(db, record['id'], corrections)

                                db.close()

                                st.rerun()

                            except ValueError as error:

                                st.error(str(error))

            if by_id[selected]['kind'] == 'bank' and normalized:

                config = json.loads(db.execute('SELECT configuration FROM batch WHERE id=?', (selected,)).fetchone()[0])

                mapping = config['mapping']

                split = any(field in mapping for field in ('debit', 'credit'))

                available = [field for field in FIELDS['bank'] if field in mapping or field == 'transaction_status']

                available.extend(item['field'] for item in issues.get('diagnostics', [])

                                 if item.get('severity') == 'critical' and item.get('field') in FIELDS['bank']

                                 and not (item['field'] == 'signed_amount' and

                                          (split or 'unsigned_amount' in mapping)))

                if split:

                    available.extend(['debit', 'credit'])

                available = list(dict.fromkeys(available))

                defaults = []

                for item in issues.get('diagnostics', []):

                    field = item.get('field')

                    if field == 'signed_amount' and field not in mapping:

                        defaults.extend([f for f in ('debit', 'credit', 'unsigned_amount', 'transaction_type')

                                         if f in available])

                    elif field in available and item.get('severity') in ('critical', 'non-critical'):

                        defaults.append(field)

                    elif field in available and item.get('code') == 'missing_metadata':

                        defaults.append(field)

                    if item.get('code') == 'balance_mismatch':

                        defaults.extend(f for f in ('debit', 'credit', 'signed_amount', 'unsigned_amount')

                                        if f in available)

                defaults = list(dict.fromkeys(defaults))

                with st.expander('Correct bank fields', expanded=bool(defaults)):

                    selected_fields = st.multiselect('Fields to correct', available, default=defaults,

                                                     format_func=field_label, key='bank-fields-' + record['id'])

                    if selected_fields:

                        with st.form('bank-corrections-' + record['id']):

                            corrections = {}

                            original = json.loads(record['original'])

                            for field in selected_fields:

                                provenance = normalized.get('provenance', {}).get(field, {})

                                column = mapping.get(field)

                                original_value = original.get(column) if column else None

                                current = normalized.get(field)

                                if current is None:

                                    current = provenance.get('corrected_value', provenance.get('original_value'))

                                initial = '' if current is None else str(current)

                                original_display = original_value if original_value is not None and str(original_value).strip() else 'Blank'

                                st.caption(f'{field_label(field)} original value · {original_display}')

                                entered = st.text_input(field_label(field), value=initial,

                                                        key='bank-correction-' + record['id'] + '-' + field)

                                if entered != initial:

                                    corrections[field] = entered

                            if st.form_submit_button('Save bank correction'):

                                try:

                                    correct_bank_record(db, record['id'], corrections)

                                    db.close()

                                    st.rerun()

                                except ValueError as error:

                                    st.error(str(error))

        with source:

            st.json(json.loads(record['original']))

        with diagnostics:

            configuration = json.loads(db.execute('SELECT configuration FROM batch WHERE id=?', (selected,)).fetchone()[0])

            st.json({'normalized_record': normalized, 'validation': issues, 'import_configuration': configuration})

    original = db.execute("SELECT original FROM batch WHERE workspace_id='local' AND id=?", (selected,)).fetchone()

    st.download_button('Download preserved original file', original['original'], by_id[selected]['filename'], key='original-download')

    st.download_button('Download internal representation (JSON)', export_batch(db, selected),

                       f'ledgerlens-{selected}.json', mime='application/json', key='internal-download')

db.close()

