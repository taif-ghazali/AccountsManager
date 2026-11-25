"""Read-only, workspace-scoped export of a persisted import batch."""
import json

CONFIG_FIELDS = ('schema_version', 'header_row', 'mapping', 'currency', 'direction', 'analysis',
                 'currency_basis', 'currency_evidence', 'date_evidence', 'date_orders', 'date_overrides',
                 'reconciliation_policy')
ANALYSIS_FIELDS = ('mapping', 'notes', 'extras', 'issues', 'critical_issues', 'warnings',
                   'field_confidence', 'missing_required_fields', 'document_type', 'invoice_direction', 'confidence',
                   'reason', 'kind', 'requires_confirmation', 'model', 'response_id', 'usage',
                   'currency_hint', 'date_hints')


def export_batch(db, batch_id, workspace_id='local'):
    # A savepoint supplies one consistent read snapshot without committing a caller's transaction.
    db.execute('SAVEPOINT batch_export')
    try:
        batch = db.execute('''
            SELECT id, workspace_id, filename, digest, kind, sheet, created, configuration,
                   length(original) AS original_size_bytes
            FROM batch WHERE id=? AND workspace_id=?
        ''', (batch_id, workspace_id)).fetchone()
        if batch is None:
            raise ValueError('The requested import is unavailable in this workspace.')
        records = db.execute('SELECT * FROM record WHERE batch_id=? ORDER BY row_number', (batch_id,)).fetchall()
        audit = db.execute('SELECT * FROM audit WHERE batch_id=? ORDER BY created, id', (batch_id,)).fetchall()
        allocations = db.execute('''
            SELECT a.* FROM allocation a
            JOIN record i ON i.id=a.invoice_record_id
            JOIN batch ib ON ib.id=i.batch_id
            JOIN record b ON b.id=a.bank_record_id
            JOIN batch bb ON bb.id=b.batch_id
            WHERE a.workspace_id=? AND ib.workspace_id=? AND bb.workspace_id=?
              AND (i.batch_id=? OR b.batch_id=?)
            ORDER BY a.id
        ''', (workspace_id, workspace_id, workspace_id, batch_id, batch_id)).fetchall()
        configuration = json.loads(batch['configuration'])
        # Only application-owned metadata fields are exported. Runtime credentials are never read.
        configuration = {key: configuration[key] for key in CONFIG_FIELDS if key in configuration}
        if isinstance(configuration.get('analysis'), dict):
            configuration['analysis'] = {key: configuration['analysis'][key]
                                         for key in ANALYSIS_FIELDS if key in configuration['analysis']}
        persisted_batch = {key: batch[key] for key in batch.keys() if key != 'configuration'}
        persisted_batch['configuration'] = configuration
        source_rows, normalized_rows, persisted_rows = [], [], []
        for record in records:
            original = json.loads(record['original'])
            normalized = json.loads(record['normalized'])
            issues = json.loads(record['issues'])
            source_rows.append({'record_id': record['id'], 'row_number': record['row_number'], 'cells': original})
            normalized_rows.append({'record_id': record['id'], 'accepted': bool(record['accepted']),
                                    'values': normalized, 'validation': issues})
            # Exact SQLite JSON strings expose the persisted representation as stored.
            persisted_rows.append(dict(record))
        result = {
            'export_version': 1,
            'original_source': {
                'filename': batch['filename'], 'sha256': batch['digest'],
                'size_bytes': batch['original_size_bytes'], 'sheet': batch['sheet'],
                'header_row': configuration.get('header_row'),
                'column_reference_format': '1-based position: original header',
                'rows': source_rows,
            },
            'normalized_representation': {'records': normalized_rows},
            'persisted_representation': {
                'batch': persisted_batch, 'records': persisted_rows,
                'audit': [dict(row) for row in audit],
                'allocations': [dict(row) for row in allocations],
            },
        }
        return json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False).encode('utf-8')
    finally:
        db.execute('RELEASE SAVEPOINT batch_export')
