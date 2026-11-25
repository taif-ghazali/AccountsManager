"""History reset UI and invalidation of import-specific Streamlit session state."""
import re
import sqlite3

import streamlit as st

from development_reset import CONFIRMATION, enabled, history_counts, reset_import_history


HISTORY_KEY = '_import_history_ids'
PREFIXES = ('imports-', 'workbench-', 'analysis-', 'settings-', 'header-row-',
            'confirm-', 'retry-', 'kind-', 'direction-', 'add-', 'fallback-',
            'manual-fallback-', 'currency-conflict-', 'date-order-', 'reconciliation-',
            'correction-', 'bank-fields-', 'bank-correction-', 'bank-corrections-')
EXACT_KEYS = {'selected_import', 'original-download', 'internal-download', 'dev-reset-confirmation'}


def delete_saved_import(batch_id):
    """Use a fresh connection because dialogs rerun after the main script closes its connection."""
    from ledger import connect, delete_import

    db = connect()
    try:
        delete_import(db, batch_id)
    finally:
        db.close()


def clear_import_state(state):
    for key in list(state):
        if (key in EXACT_KEYS or str(key).startswith(PREFIXES)
                or re.match(r'^[0-9a-f]{64}-', str(key))):
            del state[key]


def sync_import_history(db, state):
    """Also invalidate another open session on its next rerun after a reset."""
    current = {row[0] for row in db.execute(
        "SELECT id FROM batch WHERE workspace_id='local' AND kind IN ('invoice','bank')")}
    previous = state.get(HISTORY_KEY, set())
    if previous - current:
        clear_import_state(state)
    state[HISTORY_KEY] = current


def show_development_reset(db):
    if not enabled():
        return
    with st.sidebar.expander('Development: reset import history'):
        counts = history_counts(db)
        st.write(f"{counts['batch']} batches · {counts['record']} records · "
                 f"{counts['allocation']} allocations · {counts['audit']} audit events")
        st.warning('Permanently clear local invoice and bank imports, their saved originals, '
                   'validation results and established matches. Source files on disk are preserved.')
        confirmation = st.text_input(f'Type {CONFIRMATION}', key='dev-reset-confirmation')
        st.button('Reset import history', disabled=confirmation != CONFIRMATION,
                  key='dev-reset-submit', on_click=_perform_reset)


def _perform_reset():
    # Callbacks execute before widgets are instantiated on the next script run.
    from ledger import connect

    db = connect()
    try:
        counts = reset_import_history(db, st.session_state.get('dev-reset-confirmation'))
    except (ValueError, RuntimeError, sqlite3.Error) as error:
        st.session_state['_history_reset_error'] = str(error)
    else:
        clear_import_state(st.session_state)
        st.session_state[HISTORY_KEY] = set()
        st.session_state['_history_reset_notice'] = counts
    finally:
        db.close()
