"""Explicit development-only removal of local import history and its dependants."""
import os


CONFIRMATION = 'RESET IMPORT HISTORY'
ENABLE_ENV = 'LEDGERLENS_DEV_RESET'

# Predicates deliberately scope every deletion to imported local batches.
BATCHES = "SELECT id FROM batch WHERE workspace_id='local' AND kind IN ('invoice','bank')"
RECORDS = f'SELECT id FROM record WHERE batch_id IN ({BATCHES})'
ALLOCATIONS = (f'SELECT id FROM allocation WHERE invoice_record_id IN ({RECORDS}) '
               f'OR bank_record_id IN ({RECORDS})')
TARGETS = (
    ('ai_review_scope', f'review_id IN (SELECT id FROM allocation_review WHERE invoice_batch IN ({BATCHES}) OR bank_batch IN ({BATCHES}))'),
    ('ai_run_scope', f'run_id IN (SELECT id FROM ai_allocation_run WHERE invoice_batch IN ({BATCHES}) OR bank_batch IN ({BATCHES}))'),
    ('ai_allocation_run', f'invoice_batch IN ({BATCHES}) OR bank_batch IN ({BATCHES})'),
    ('allocation_review', f'invoice_batch IN ({BATCHES}) OR bank_batch IN ({BATCHES})'),
    ('allocation_evidence', f'allocation_id IN ({ALLOCATIONS})'),
    ('allocation', f'id IN ({ALLOCATIONS})'),
    ('audit', f'batch_id IN ({BATCHES})'),
    ('record', f'batch_id IN ({BATCHES})'),
    ('batch', f'id IN ({BATCHES})'),
)


def enabled():
    return os.environ.get(ENABLE_ENV) == '1'


def history_counts(db):
    return {table: db.execute(f'SELECT count(*) FROM {table} WHERE {where}').fetchone()[0]
            for table, where in TARGETS}


def schema_snapshot(db):
    return [tuple(row) for row in db.execute(
        'SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name')]


def reset_import_history(db, confirmation):
    """Delete history atomically, retaining the exact database schema and workspaces.

    The audit delete guard is suspended only within this write transaction and
    recreated from its saved SQL before commit. A failure restores data AND DDL.
    No import, normalization, eligibility or matching rules are invoked.
    """
    if not enabled():
        raise ValueError(f'Development reset is disabled. Set {ENABLE_ENV}=1 to enable it.')
    if confirmation != CONFIRMATION:
        raise ValueError(f'Type {CONFIRMATION} to confirm deletion.')
    if db.in_transaction:
        raise ValueError('Finish the current transaction before resetting import history.')
    if not db.execute('PRAGMA foreign_keys').fetchone()[0]:
        raise ValueError('Foreign-key enforcement must be enabled for the reset.')

    db.execute('BEGIN IMMEDIATE')
    try:
        schema = schema_snapshot(db)
        counts = history_counts(db)
        # Do not remove relationships crossing the local import-history boundary.
        crossing = db.execute(f'''SELECT count(*) FROM allocation WHERE id IN ({ALLOCATIONS})
            AND (workspace_id != 'local' OR invoice_record_id NOT IN ({RECORDS})
                 OR bank_record_id NOT IN ({RECORDS}))''').fetchone()[0]
        if crossing:
            raise ValueError('An allocation crosses the reset scope; no history was cleared.')
        trigger = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='audit_no_delete'").fetchone()
        if counts['audit'] and trigger:
            db.execute('DROP TRIGGER audit_no_delete')
        for table, where in TARGETS:
            db.execute(f'DELETE FROM {table} WHERE {where}')
        if counts['audit'] and trigger:
            db.execute(trigger[0])
        if any(history_counts(db).values()):
            raise RuntimeError('Import history verification failed; reset rolled back.')
        if schema_snapshot(db) != schema:
            raise RuntimeError('Schema preservation verification failed; reset rolled back.')
        if db.execute('PRAGMA foreign_key_check').fetchone():
            raise RuntimeError('Foreign-key verification failed; reset rolled back.')
        db.commit()
        return counts
    except BaseException:
        db.rollback()
        raise
