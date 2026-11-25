"""Persistent, traceable Excel imports for LedgerLens M1."""
from record_schema import bank_status_allows_allocation
from bank_relationships import bank_relationship_state, relationship_states
import hashlib
import io
import json
import re
import sqlite3
import uuid
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from datetime import datetime, timezone
from pathlib import Path
from zipfile import BadZipFile
from xml.etree.ElementTree import ParseError

from openpyxl import load_workbook
from csv_ingestion import CSVBook
from currency_detection import inspect_table_currency
from bank_validation import BANK_VALIDATION_VERSION, validate_bank_batch

from normalization import BANK_SCHEMA_VERSION, SCHEMA_VERSION, ambiguous_date, date_order_evidence, money_for_field, normalize, parse_date
from reconciliation import inspect_invoice_basis, invoice_policy
from record_schema import FIELDS, populated_row, source_label, validate_source_mapping

ROOT = Path(__file__).parent


def connect(path=None):
    path = path or ROOT / 'data' / 'ledger.sqlite'
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys = ON')
    def allocation_within_limits(allocation_id, invoice_id, bank_id, amount, currency):
        """Validate active allocation totals using exact arithmetic, inside the write."""
        try:
            proposed = Decimal(amount)
            if not proposed.is_finite() or proposed <= 0:
                return 0
            records = []
            for record_id in (invoice_id, bank_id):
                row = db.execute('SELECT normalized, accepted FROM record WHERE id=?', (record_id,)).fetchone()
                if not row or not row['accepted']:
                    return 0
                records.append(json.loads(row['normalized']))
            invoice, bank = records
            if not bank_status_allows_allocation(bank) or bank_relationship_state(db, bank_id)['blockers']:
                return 0
            basis = invoice.get('reconciliation_basis') or {}
            if basis.get('state') != 'selected' or invoice.get('currency') != currency or bank.get('currency') != currency or not currency:
                return 0
            invoice_amount = Decimal(str(basis.get('value')))
            bank_amount = Decimal(str(bank.get('signed_amount')))
            if (not invoice_amount.is_finite() or invoice_amount <= 0 or not bank_amount.is_finite()
                    or not bank_amount or invoice.get('direction') not in ('receivable', 'payable')
                    or (invoice['direction'] == 'receivable') != (bank_amount > 0)):
                return 0
            for column, record_id, limit in (('invoice_record_id', invoice_id, invoice_amount),
                                               ('bank_record_id', bank_id, bank_amount.copy_abs())):
                total = Fraction(proposed)
                for existing in db.execute(f"SELECT amount_decimal, currency FROM allocation WHERE {column}=? AND id<>? AND state IN ('proposed','confirmed')", (record_id, allocation_id)):
                    value = Decimal(existing['amount_decimal'])
                    if not value.is_finite() or value <= 0 or existing['currency'] != currency:
                        return 0
                    total += Fraction(value)
                if total > Fraction(limit):
                    return 0
            return 1
        except (ValueError, TypeError, InvalidOperation, KeyError, OverflowError):
            return 0
    db.create_function('allocation_within_limits', 5, allocation_within_limits)
    db.executescript('''
        CREATE TABLE IF NOT EXISTS workspace(id TEXT PRIMARY KEY, name TEXT NOT NULL);
        INSERT OR IGNORE INTO workspace VALUES ('local', 'Local workspace');
        CREATE TABLE IF NOT EXISTS batch(
            id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspace(id),
            filename TEXT NOT NULL, digest TEXT NOT NULL, kind TEXT NOT NULL,
            sheet TEXT NOT NULL, created TEXT NOT NULL, configuration TEXT NOT NULL,
            original BLOB NOT NULL,
            UNIQUE(workspace_id,digest,kind,sheet,configuration));
        CREATE TABLE IF NOT EXISTS record(
            id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES batch(id),
            row_number INTEGER NOT NULL, original TEXT NOT NULL,
            normalized TEXT NOT NULL, issues TEXT NOT NULL, accepted INTEGER NOT NULL,
            UNIQUE(batch_id,row_number));
        CREATE TABLE IF NOT EXISTS allocation(
            id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspace(id),
            invoice_record_id TEXT NOT NULL REFERENCES record(id),
            bank_record_id TEXT NOT NULL REFERENCES record(id),
            amount_decimal TEXT NOT NULL, currency TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('proposed','confirmed','reversed')));
        CREATE TABLE IF NOT EXISTS customer_alias(
            alias_key TEXT PRIMARY KEY, alias_name TEXT NOT NULL,
            customer_key TEXT NOT NULL, customer_name TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS customer_alias_audit(
            id TEXT PRIMARY KEY, created TEXT NOT NULL, action TEXT NOT NULL,
            alias_key TEXT NOT NULL, alias_name TEXT NOT NULL, customer_key TEXT NOT NULL, customer_name TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS customer_alias_audit_no_update BEFORE UPDATE ON customer_alias_audit
            BEGIN SELECT RAISE(ABORT,'Alias audit events are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS customer_alias_audit_no_delete BEFORE DELETE ON customer_alias_audit
            BEGIN SELECT RAISE(ABORT,'Alias audit events are immutable'); END;
        CREATE TABLE IF NOT EXISTS allocation_evidence(
            allocation_id TEXT PRIMARY KEY REFERENCES allocation(id), evidence TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS allocation_review(
            id TEXT PRIMARY KEY, invoice_batch TEXT NOT NULL REFERENCES batch(id),
            bank_batch TEXT NOT NULL REFERENCES batch(id), invoice_record_id TEXT REFERENCES record(id),
            bank_record_id TEXT NOT NULL REFERENCES record(id), reference TEXT NOT NULL,
            amount_decimal TEXT, reasons TEXT NOT NULL, status TEXT NOT NULL,
            UNIQUE(invoice_batch, bank_record_id, reference));
        CREATE TABLE IF NOT EXISTS ai_allocation_run(
            id TEXT PRIMARY KEY, invoice_batch TEXT NOT NULL REFERENCES batch(id),
            bank_batch TEXT NOT NULL REFERENCES batch(id), created TEXT NOT NULL,
            provider TEXT NOT NULL, model TEXT NOT NULL, status TEXT NOT NULL,
            request_json TEXT NOT NULL, response_json TEXT, proposals_json TEXT,
            validation_json TEXT NOT NULL, outcomes_json TEXT NOT NULL, error TEXT);
        CREATE TABLE IF NOT EXISTS ai_run_scope(
            run_id TEXT PRIMARY KEY REFERENCES ai_allocation_run(id) ON DELETE CASCADE,
            scope_id TEXT NOT NULL, mode TEXT NOT NULL CHECK(mode IN ('continue','fresh')));
        CREATE TABLE IF NOT EXISTS ai_review_scope(
            review_id TEXT PRIMARY KEY REFERENCES allocation_review(id) ON DELETE CASCADE,
            scope_id TEXT NOT NULL, source_run_id TEXT NOT NULL REFERENCES ai_allocation_run(id) ON DELETE CASCADE);
        CREATE TRIGGER IF NOT EXISTS allocation_unique_insert BEFORE INSERT ON allocation
        WHEN NEW.state IN ('proposed','confirmed') AND EXISTS (
            SELECT 1 FROM allocation WHERE state IN ('proposed','confirmed') AND
            (invoice_record_id=NEW.invoice_record_id OR bank_record_id=NEW.bank_record_id))
        BEGIN SELECT RAISE(ABORT,'Record already allocated'); END;
        CREATE TRIGGER IF NOT EXISTS allocation_unique_update BEFORE UPDATE ON allocation
        WHEN NEW.state IN ('proposed','confirmed') AND EXISTS (
            SELECT 1 FROM allocation WHERE id<>NEW.id AND state IN ('proposed','confirmed') AND
            (invoice_record_id=NEW.invoice_record_id OR bank_record_id=NEW.bank_record_id))
        BEGIN SELECT RAISE(ABORT,'Record already allocated'); END;
        CREATE TRIGGER IF NOT EXISTS allocation_validate_insert BEFORE INSERT ON allocation
        WHEN NOT EXISTS (
            SELECT 1 FROM record i JOIN batch ib ON ib.id=i.batch_id
            JOIN record b ON b.id=NEW.bank_record_id JOIN batch bb ON bb.id=b.batch_id
            WHERE i.id=NEW.invoice_record_id AND ib.kind='invoice' AND bb.kind='bank'
              AND ib.workspace_id=NEW.workspace_id AND bb.workspace_id=NEW.workspace_id)
        BEGIN SELECT RAISE(ABORT,'Allocation records have incompatible types or workspaces'); END;
        CREATE TRIGGER IF NOT EXISTS allocation_validate_update BEFORE UPDATE ON allocation
        WHEN NOT EXISTS (
            SELECT 1 FROM record i JOIN batch ib ON ib.id=i.batch_id
            JOIN record b ON b.id=NEW.bank_record_id JOIN batch bb ON bb.id=b.batch_id
            WHERE i.id=NEW.invoice_record_id AND ib.kind='invoice' AND bb.kind='bank'
              AND ib.workspace_id=NEW.workspace_id AND bb.workspace_id=NEW.workspace_id)
        BEGIN SELECT RAISE(ABORT,'Allocation records have incompatible types or workspaces'); END;
        CREATE TABLE IF NOT EXISTS audit(
            id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES batch(id),
            created TEXT NOT NULL, event TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
            BEGIN SELECT RAISE(ABORT,'Audit events are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
            BEGIN SELECT RAISE(ABORT,'Audit events are immutable'); END;
    ''')
    # Replace the M2 one-record guard atomically; existing rows are preserved.
    db.executescript('''
        BEGIN IMMEDIATE;
        DROP TRIGGER IF EXISTS allocation_unique_insert;
        DROP TRIGGER IF EXISTS allocation_unique_update;
        CREATE UNIQUE INDEX IF NOT EXISTS allocation_active_pair ON allocation(invoice_record_id, bank_record_id)
            WHERE state IN ('proposed','confirmed');
        CREATE TRIGGER IF NOT EXISTS allocation_history_update BEFORE UPDATE ON allocation
        WHEN NEW.id IS NOT OLD.id OR NEW.workspace_id IS NOT OLD.workspace_id
          OR NEW.invoice_record_id IS NOT OLD.invoice_record_id OR NEW.bank_record_id IS NOT OLD.bank_record_id
          OR NEW.amount_decimal IS NOT OLD.amount_decimal OR NEW.currency IS NOT OLD.currency
          OR (OLD.state='reversed' AND NEW.state != 'reversed')
          OR (OLD.state='confirmed' AND NEW.state='proposed')
        BEGIN SELECT RAISE(ABORT,'Allocation details are immutable; reverse and replace the allocation'); END;
        CREATE TRIGGER IF NOT EXISTS allocation_limits_insert BEFORE INSERT ON allocation
        WHEN NEW.state IN ('proposed','confirmed') AND
             allocation_within_limits(NEW.id, NEW.invoice_record_id, NEW.bank_record_id, NEW.amount_decimal, NEW.currency) != 1
        BEGIN SELECT RAISE(ABORT,'Allocation exceeds available balance or has invalid financial details'); END;
        CREATE TRIGGER IF NOT EXISTS allocation_limits_update BEFORE UPDATE ON allocation
        WHEN NEW.state IN ('proposed','confirmed') AND
             allocation_within_limits(NEW.id, NEW.invoice_record_id, NEW.bank_record_id, NEW.amount_decimal, NEW.currency) != 1
        BEGIN SELECT RAISE(ABORT,'Allocation exceeds available balance or has invalid financial details'); END;
        COMMIT;
    ''')
    db.commit()
    return db


def bank_batch_warnings(db, batch_id):
    for row in db.execute('SELECT event FROM audit WHERE batch_id=? ORDER BY rowid DESC', (batch_id,)):
        try:
            event = json.loads(row['event'])
        except (ValueError, TypeError):
            continue
        if isinstance(event, dict) and event.get('event') == 'Bank validation warnings':
            return event.get('warnings', [])
    return []


def delete_import(db, batch_id, workspace_id='local'):
    """Atomically remove one import and all relationships referring to its rows."""
    if db.in_transaction:
        raise ValueError('Finish the current transaction before deleting an import.')
    if not db.execute('PRAGMA foreign_keys').fetchone()[0]:
        raise ValueError('Foreign-key enforcement must be enabled to delete an import.')
    db.execute('BEGIN IMMEDIATE')
    try:
        if not db.execute('SELECT 1 FROM batch WHERE id=? AND workspace_id=?',
                          (batch_id, workspace_id)).fetchone():
            raise ValueError('The selected import is no longer available.')
        records = 'SELECT id FROM record WHERE batch_id=?'
        allocations = (f'SELECT id FROM allocation WHERE invoice_record_id IN ({records}) '
                       f'OR bank_record_id IN ({records})')
        params = (batch_id, batch_id)
        if db.execute(f'SELECT 1 FROM allocation WHERE id IN ({allocations}) AND workspace_id != ?',
                      (*params, workspace_id)).fetchone():
            raise ValueError('An allocation belongs to another workspace; deletion was cancelled.')
        trigger = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='audit_no_delete'").fetchone()
        if trigger:
            db.execute('DROP TRIGGER audit_no_delete')
        db.execute('DELETE FROM ai_allocation_run WHERE invoice_batch=? OR bank_batch=?', (batch_id, batch_id))
        db.execute('DELETE FROM allocation_review WHERE invoice_batch=? OR bank_batch=?', (batch_id, batch_id))
        db.execute(f'DELETE FROM allocation_evidence WHERE allocation_id IN ({allocations})', params)
        db.execute(f'DELETE FROM allocation WHERE id IN ({allocations})', params)
        db.execute('DELETE FROM audit WHERE batch_id=?', (batch_id,))
        db.execute('DELETE FROM record WHERE batch_id=?', (batch_id,))
        db.execute('DELETE FROM batch WHERE id=? AND workspace_id=?', (batch_id, workspace_id))
        if trigger:
            db.execute(trigger[0])
        if db.execute('SELECT 1 FROM batch WHERE id=?', (batch_id,)).fetchone():
            raise RuntimeError('Deletion verification failed.')
        if db.execute('PRAGMA foreign_key_check').fetchone():
            raise RuntimeError('Foreign-key verification failed; deletion was rolled back.')
        db.commit()
    except BaseException:
        db.rollback()
        raise


def workbook(content, filename=None):
    if not content:
        raise ValueError('The uploaded file is empty.')
    if filename and Path(filename).suffix.lower() == '.csv':
        return CSVBook(content)
    try:
        return load_workbook(io.BytesIO(content), read_only=True, data_only=False)
    except (BadZipFile, KeyError, ParseError, OSError):
        raise ValueError('The XLSX file could not be read. Open it in a spreadsheet editor and save a valid XLSX copy.') from None


def table_headers(book, sheet, header_row):
    if sheet not in book.sheetnames:
        raise ValueError('The selected worksheet is unavailable.')
    if type(header_row) is not int or header_row < 1:
        raise ValueError('Choose a valid header row.')
    headers = next(book[sheet].iter_rows(min_row=header_row, max_row=header_row, values_only=True), ())
    if not populated_row(headers):
        raise ValueError('The selected header row is empty. Choose the row containing column names.')
    return headers


def inspect_table_dates(sheet, header_row, mapping, excel_epoch=None):
    columns = {field: int(column.split(':', 1)[0]) - 1 for field, column in mapping.items() if field.endswith('_date')}
    evidence = {field: {'orders': set(), 'ambiguous': 0, 'invalid': 0} for field in columns}
    for field in columns:
        header = mapping[field].partition(': ')[2]
        formats = re.findall(r'\b([DM]{1,2})\s*[/.-]\s*([DM]{1,2})\s*[/.-]\s*Y{2,4}\b', header.upper())
        for first, second in formats:
            if first[0] != second[0]:
                evidence[field]['orders'].add('day_first' if first[0] == 'D' else 'month_first')
    populated = 0
    for row in sheet.iter_rows(min_row=header_row + 1, values_only=True):
        populated += bool(populated_row(row))
        for field, index in columns.items():
            value = row[index] if index < len(row) else None
            if value is None or not str(value).strip():
                continue
            report = evidence[field]
            order = date_order_evidence(value)
            if order:
                report['orders'].add(order)
            elif ambiguous_date(value):
                report['ambiguous'] += 1
            else:
                try:
                    parse_date(value, excel_epoch=excel_epoch)
                except ValueError:
                    report['invalid'] += 1
    for report in evidence.values():
        report['orders'] = sorted(report['orders'])
        report['inferred'] = report['orders'][0] if len(report['orders']) == 1 else None
    return populated, evidence


def detect_header_row(sheet, window=30):
    """Score possible headers from a bounded prefix and nearby populated rows."""
    if type(window) is not int or window < 1:
        raise ValueError('Header inspection window must be positive.')
    rows = list(sheet.iter_rows(min_row=1, max_row=window + 3, values_only=True))
    terms = re.compile(r'\b(invoice|bill|amount|total|gross|net|date|dt|due|customer|supplier|party|account|reference|voucher|currency|debit|credit|balance|paid|transaction|tax|gst|branch|narration|description|order|po|terms)\b', re.I)
    candidates = []
    for index, row in enumerate(rows[:window]):
        values = [str(value).strip() for value in row if value is not None and str(value).strip()]
        if len(values) < 2:
            continue
        text_count = sum(isinstance(value, str) and bool(value.strip()) for value in row)
        signals = sum(bool(terms.search(value)) for value in values)
        following = [other for other in rows[index + 1:index + 4] if populated_row(other)]
        if not following or signals < 2:
            continue
        width = len(values)
        consistency = sum(min(1, sum(value is not None and str(value).strip() != '' for value in other) / width) for other in following) / len(following)
        uniqueness = len(set(value.casefold() for value in values)) / width
        score = signals * 2 + min(width, 12) * 0.35 + text_count / width + uniqueness + consistency
        candidates.append((score, index + 1))
    if not candidates:
        first = next((i for i, row in enumerate(rows[:window], 1) if populated_row(row)), 1)
        return {'row': first, 'confidence': 'low', 'candidates': []}
    candidates.sort(key=lambda item: (-item[0], item[1]))
    best, row = candidates[0]
    confidence = 'high' if best >= 7 and (len(candidates) == 1 or best - candidates[1][0] >= 2) else 'low'
    return {'row': row, 'confidence': confidence,
            'candidates': [{'row': number, 'score': round(score, 2)} for score, number in candidates[:5]]}


def import_excel(db, content, filename, sheet, header_row, mapping, kind, currency, direction,
                 analysis=None, date_overrides=None, reconciliation_field=None):
    digest = hashlib.sha256(content).hexdigest()
    batch_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    book = workbook(content, filename)
    try:
        headers = table_headers(book, sheet, header_row)
        labels = [source_label(i, header) for i, header in enumerate(headers, 1)]
        validate_source_mapping(mapping, kind, labels)
        if kind == 'invoice':
            reconciliation_policy = inspect_invoice_basis(book[sheet], header_row, mapping, reconciliation_field)
        elif reconciliation_field is not None:
            raise ValueError('Only invoice imports accept a reconciliation basis override.')
        else:
            reconciliation_policy = None
        populated, date_evidence = inspect_table_dates(book[sheet], header_row, mapping, getattr(book, 'epoch', None))
        if not populated:
            raise ValueError('The selected table contains no populated data rows below the header.')
        date_overrides = date_overrides or {}
        if any(field not in date_evidence or order not in ('day_first', 'month_first')
               for field, order in date_overrides.items()):
            raise ValueError('Invalid date convention override.')
        date_orders = {field: report['inferred'] for field, report in date_evidence.items() if report['inferred']}
        date_orders.update(date_overrides)
        date_bases = {field: ('User-selected date convention' if field in date_overrides else
                              'Unambiguous evidence in the source date column') for field in date_orders}
        currency_evidence = inspect_table_currency(book[sheet], header_row, mapping)
        conflicting_currency_headers = (currency_evidence['header_currencies']
                                        if currency_evidence['conflicting'] else {})
        currency_basis = 'import currency'
        if currency is None and currency_evidence['inferred']:
            currency = currency_evidence['inferred']
            currency_basis = currency_evidence['reason']
        config = json.dumps(dict(
            schema_version=BANK_SCHEMA_VERSION if kind == 'bank' else SCHEMA_VERSION,
            header_row=header_row, mapping=mapping, currency=currency,
            currency_basis=currency_basis, currency_evidence=currency_evidence, direction=direction,
            date_evidence=date_evidence, date_orders=date_orders, date_overrides=date_overrides, analysis=analysis,
            reconciliation_policy=reconciliation_policy,
        ), sort_keys=True)
        rows = book[sheet].iter_rows(min_row=header_row + 1, values_only=False)
        with db:
            prior = db.execute('''SELECT id,configuration FROM batch
                                  WHERE workspace_id=? AND digest=? AND kind=? AND sheet=? ORDER BY created LIMIT 1''',
                               ('local', digest, kind, sheet)).fetchone()
            if prior and prior['configuration'] != config:
                old, new = json.loads(prior['configuration']), json.loads(config)
                def interpretation(value):
                    policy = value.get('reconciliation_policy') or {}
                    return (value.get('header_row'), value.get('mapping'), value.get('currency'),
                            value.get('direction'), value.get('date_orders'), policy.get('field'))
                if interpretation(old) != interpretation(new):
                    raise ValueError('This source sheet is already imported with different settings. Correct the existing import or delete it before importing with different settings.')
                return prior['id']
            inserted = db.execute('''
                INSERT INTO batch VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(workspace_id,digest,kind,sheet,configuration) DO NOTHING
            ''', (batch_id, 'local', filename, digest, kind, sheet, now, config, content))
            if not inserted.rowcount:
                existing = db.execute('SELECT id FROM batch WHERE workspace_id=? AND digest=? AND kind=? AND sheet=? AND configuration=?',
                                      ('local', digest, kind, sheet, config)).fetchone()
                if kind == 'bank':
                    for audit in db.execute('SELECT event FROM audit WHERE batch_id=? ORDER BY rowid DESC', (existing['id'],)):
                        try:
                            event = json.loads(audit['event'])
                        except (ValueError, TypeError):
                            continue
                        if isinstance(event, dict) and event.get('event') == 'Bank validation warnings':
                            if event.get('validation_version') == BANK_VALIDATION_VERSION:
                                break
                            validate_bank_batch(db, existing['id'], mapping, now)
                            break
                    else:
                        validate_bank_batch(db, existing['id'], mapping, now)
                return existing['id']
            fingerprints = set()
            for row_number, cells in enumerate(rows, header_row + 1):
                values = tuple(getattr(cell, 'value', cell) for cell in cells)
                raw = {label: values[i] if i < len(values) else None for i, label in enumerate(labels)}
                if not populated_row(values):
                    normalized, errors, warnings = {}, [], ['Blank row retained; excluded from records']
                    accepted = False
                else:
                    formats = {label: cell.number_format for label, cell in zip(labels, cells)
                               if getattr(cell, 'number_format', None) not in (None, 'General')}
                    normalized, errors, warnings = normalize(
                        raw, mapping, kind, currency, direction, date_orders=date_orders, formats=formats,
                        currency_basis=currency_basis, date_bases=date_bases,
                        conflicting_currency_headers=conflicting_currency_headers, excel_epoch=getattr(book, 'epoch', None),
                        reconciliation_policy=reconciliation_policy)
                    normalized['reconciliation_basis'].update(scope='batch', decided_at=now)
                    normalized['extra_fields'] = {column: {'value': value, 'meaning': (analysis or {}).get('extras', {}).get(column, 'Additional source information')}
                                                  for column, value in raw.items() if column not in mapping.values() and value is not None}
                    fingerprint = json.dumps({'fields': {key: normalized.get(key) for key in FIELDS[kind]},
                                              'source': raw}, sort_keys=True, default=str)
                    if fingerprint in fingerprints:
                        normalized['diagnostics'].append({'severity': 'non-critical', 'field': 'record', 'message': 'Potential duplicate within this import; kept as a separate record'})
                    fingerprints.add(fingerprint)
                    normalized['source'] = {'filename': filename, 'sheet': sheet, 'row': row_number, 'batch_id': batch_id}
                    accepted = not errors
                db.execute('INSERT INTO record VALUES (?,?,?,?,?,?,?)', (str(uuid.uuid4()), batch_id, row_number, json.dumps(raw, default=str), json.dumps(normalized, default=str), json.dumps(dict(errors=errors, warnings=warnings, diagnostics=normalized.get('diagnostics', []))), int(accepted)))
            if kind == 'invoice':
                refresh_invoice_duplicates(db, batch_id)
            else:
                validate_bank_batch(db, batch_id, mapping, now)
                reconcile_bank_relationships(db, now)
            db.execute('INSERT INTO audit VALUES (?,?,?,?)', (str(uuid.uuid4()), batch_id, now, 'Import committed'))
        return batch_id
    finally:
        book.close()


def correct_record(db, record_id, corrections, *, reconciliation_field=None):
    from normalization import currency_code, parse_date
    from record_schema import MONEY_FIELDS
    from decimal import InvalidOperation
    if (not corrections and reconciliation_field is None) or any(field not in FIELDS['invoice'] for field in corrections):
        raise ValueError('Choose valid invoice fields to correct.')
    with db:
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM allocation WHERE state IN ('proposed','confirmed') AND invoice_record_id=?", (record_id,)).fetchone():
            raise ValueError('Allocated records cannot be corrected while the allocation is active.')
        row = db.execute('SELECT record.*, batch.configuration, batch.kind, batch.original AS workbook_bytes, batch.filename FROM record JOIN batch ON batch.id=record.batch_id WHERE record.id=?', (record_id,)).fetchone()
        if row is None or row['kind'] != 'invoice':
            raise ValueError('Invoice record is unavailable.')
        previous = json.loads(row['normalized'])
        if not previous:
            raise ValueError('Blank rows cannot be corrected.')
        config = json.loads(row['configuration'])
        mapping = dict(config['mapping'])
        policy = config.get('reconciliation_policy')
        confirmed = previous.get('reconciliation_basis', {})
        original = json.loads(row['original'])
        saved = {field: info['corrected_value'] for field, info in previous.get('provenance', {}).items()
                 if info.get('status') == 'corrected'}
        saved.update(corrections)
        for field, value in corrections.items():
            if value is None or not str(value).strip():
                raise ValueError('Correction values cannot be blank.')
            try:
                if field in MONEY_FIELDS:
                    money_for_field(field, value)
                elif field.endswith('_date'):
                    parse_date(value, config.get('date_orders', {}).get(field))
                elif field == 'currency':
                    currency_code(value)
            except (ValueError, InvalidOperation) as error:
                raise ValueError(f'{field}: {error}') from None
        book = workbook(row['workbook_bytes'], row['filename'])
        try:
            cells = next(book[previous['source']['sheet']].iter_rows(
                min_row=row['row_number'], max_row=row['row_number'], values_only=False))
            raw = {label: getattr(cell, 'value', cell) for label, cell in zip(original, cells)}
            for field, value in saved.items():
                if field not in mapping:
                    mapping[field] = f'Correction: {field}'
                raw[mapping[field]] = value
            if reconciliation_field is not None:
                policy = invoice_policy(mapping, reconciliation_field)
                policy['scope'] = 'record'
                policy['decided_at'] = datetime.now(timezone.utc).isoformat()
            elif confirmed.get('scope') == 'record' or (
                    confirmed.get('method') == 'human-confirmed' and
                    (policy or {}).get('method') != 'human-confirmed'):
                policy = {key: value for key, value in confirmed.items()
                          if key not in ('source_column', 'value')}
            elif policy is not None:
                policy = {**policy, 'scope': 'batch', 'decided_at': confirmed.get('decided_at')}
            formats = {label: cell.number_format for label, cell in zip(original, cells)
                       if getattr(cell, 'number_format', None) not in (None, 'General')}
            for field in saved:
                formats.pop(mapping[field], None)
            normalized, errors, warnings = normalize(
                raw, mapping, 'invoice', config.get('currency'), config.get('direction'),
                date_orders=config.get('date_orders'), currency_basis=config.get('currency_basis'),
                formats=formats, conflicting_currency_headers=(
                    config.get('currency_evidence', {}).get('header_currencies', {})
                    if config.get('currency_evidence', {}).get('conflicting') else {}),
                excel_epoch=getattr(book, 'epoch', None), reconciliation_policy=policy)
        finally:
            book.close()
        now = datetime.now(timezone.utc).isoformat()
        original = json.loads(row['original'])
        for field, value in saved.items():
            column = config['mapping'].get(field)
            old = previous.get('provenance', {}).get(field, {})
            normalized['provenance'][field] = {
                'status': 'corrected', 'source_column': column,
                'original_value': original.get(column) if column else None,
                'corrected_value': value,
                'corrected_at': now if field in corrections else old.get('corrected_at'),
                'actor': 'user'}
        basis = normalized['reconciliation_basis']
        basis['source_column'] = config['mapping'].get(basis['field'])
        normalized['source'] = previous['source']
        normalized['extra_fields'] = previous.get('extra_fields', {})
        for item in previous.get('diagnostics', []):
            if item.get('field') == 'record':
                normalized['diagnostics'].append(item)
        db.execute('UPDATE record SET normalized=?, issues=?, accepted=? WHERE id=?',
                   (json.dumps(normalized, default=str), json.dumps(dict(errors=errors, warnings=warnings, diagnostics=normalized['diagnostics'])), int(not errors), record_id))
        refresh_invoice_duplicates(db, row['batch_id'])
        supersede_reviews(db, record_id, now)
        event = {'event': 'Record corrected', 'record_id': record_id, 'fields': corrections}
        if reconciliation_field is not None:
            event['reconciliation_basis'] = basis
        db.execute('INSERT INTO audit VALUES (?,?,?,?)',
                   (str(uuid.uuid4()), row['batch_id'], now, json.dumps(event)))
    return not errors


def supersede_reviews(db, record_id, now):
    """Invalidate decisions based on a record's previous values, retaining audit history."""
    reviews = db.execute("SELECT * FROM allocation_review WHERE (invoice_record_id=? OR bank_record_id=?) AND status IN ('pending','rejected')", (record_id, record_id)).fetchall()
    for review in reviews:
        db.execute("UPDATE allocation_review SET status='superseded' WHERE id=?", (review['id'],))
        event = json.dumps({'event': 'Allocation review superseded by correction', 'review_id': review['id'],
                            'previous_status': review['status'], 'record_id': record_id})
        for batch in {review['invoice_batch'], review['bank_batch']}:
            db.execute('INSERT INTO audit VALUES (?,?,?,?)', (str(uuid.uuid4()), batch, now, event))


def correct_bank_record(db, record_id, corrections):
    """Apply bank corrections and revalidate the statement atomically."""
    from normalization import currency_code
    from record_schema import MONEY_FIELDS

    if not corrections or any(field not in FIELDS['bank'] for field in corrections):
        raise ValueError('Choose valid bank fields to correct.')
    with db:
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM allocation WHERE state IN ('proposed','confirmed') AND bank_record_id=?", (record_id,)).fetchone():
            raise ValueError('Allocated records cannot be corrected while the allocation is active.')
        row = db.execute('SELECT record.*, batch.configuration, batch.kind, batch.original AS workbook_bytes, '
                         'batch.filename FROM record JOIN batch ON batch.id=record.batch_id WHERE record.id=?',
                         (record_id,)).fetchone()
        if row is None or row['kind'] != 'bank':
            raise ValueError('Bank record is unavailable.')
        previous = json.loads(row['normalized'])
        if not previous:
            raise ValueError('Blank rows cannot be corrected.')
        config = json.loads(row['configuration'])
        mapping = dict(config['mapping'])
        split = any(field in mapping for field in ('debit', 'credit'))
        if ('signed_amount' in corrections and split) or (
                any(field in corrections for field in ('debit', 'credit')) and
                any(field in mapping for field in ('signed_amount', 'unsigned_amount'))):
            raise ValueError('Correct the mapped transaction amount fields for this statement.')
        saved = {field: info['corrected_value'] for field, info in previous.get('provenance', {}).items()
                 if info.get('status') == 'corrected' and field in FIELDS['bank']}
        saved.update(corrections)
        for field, value in corrections.items():
            if value is None or not str(value).strip():
                continue
            try:
                if field in MONEY_FIELDS:
                    money_for_field(field, value)
                elif field.endswith('_date'):
                    parse_date(value, config.get('date_orders', {}).get(field))
                elif field == 'currency':
                    currency_code(value)
            except ValueError as error:
                raise ValueError(f'{field}: {error}') from None
        original = json.loads(row['original'])
        book = workbook(row['workbook_bytes'], row['filename'])
        try:
            cells = next(book[previous['source']['sheet']].iter_rows(
                min_row=row['row_number'], max_row=row['row_number'], values_only=False))
            raw = {label: getattr(cell, 'value', cell) for label, cell in zip(original, cells)}
            for field, value in saved.items():
                if field not in mapping:
                    mapping[field] = f'Correction: {field}'
                raw[mapping[field]] = value
            formats = {label: cell.number_format for label, cell in zip(original, cells)
                       if getattr(cell, 'number_format', None) not in (None, 'General')}
            for field in saved:
                formats.pop(mapping[field], None)
            currency_evidence = config.get('currency_evidence', {})
            date_bases = {field: ('User-selected date convention' if field in config.get('date_overrides', {})
                                  else 'Unambiguous evidence in the source date column')
                          for field in config.get('date_orders', {})}
            normalized, errors, warnings = normalize(
                raw, mapping, 'bank', config.get('currency'), config.get('direction'),
                date_orders=config.get('date_orders'), currency_basis=config.get('currency_basis'),
                date_bases=date_bases,
                formats=formats, conflicting_currency_headers=(
                    currency_evidence.get('header_currencies', {}) if currency_evidence.get('conflicting') else {}),
                excel_epoch=getattr(book, 'epoch', None))
        finally:
            book.close()
        now = datetime.now(timezone.utc).isoformat()
        for field, value in saved.items():
            column = config['mapping'].get(field)
            old = previous.get('provenance', {}).get(field, {})
            normalized['provenance'][field] = {
                'status': 'corrected', 'source_column': column,
                'original_value': original.get(column) if column else None,
                'corrected_value': value,
                'corrected_at': now if field in corrections else old.get('corrected_at'), 'actor': 'user'}
        normalized['source'] = previous['source']
        normalized['reconciliation_basis'].update(scope='batch',
                                                  decided_at=previous.get('reconciliation_basis', {}).get('decided_at'))
        normalized['extra_fields'] = previous.get('extra_fields', {})
        for item in previous.get('diagnostics', []):
            if item.get('field') == 'record':
                normalized['diagnostics'].append(item)
        db.execute('UPDATE record SET normalized=?, issues=?, accepted=? WHERE id=?',
                   (json.dumps(normalized, default=str),
                    json.dumps(dict(errors=errors, warnings=warnings, diagnostics=normalized['diagnostics'])),
                    int(not errors), record_id))
        validate_bank_batch(db, row['batch_id'], config['mapping'], now)
        reconcile_bank_relationships(db, now)
        supersede_reviews(db, record_id, now)
        event = {'event': 'Record corrected', 'record_id': record_id, 'fields': corrections}
        db.execute('INSERT INTO audit VALUES (?,?,?,?)',
                   (str(uuid.uuid4()), row['batch_id'], now, json.dumps(event)))
        return bool(db.execute('SELECT accepted FROM record WHERE id=?', (record_id,)).fetchone()[0])


def refresh_invoice_duplicates(db, batch_id):
    rows = db.execute('SELECT id, normalized, issues FROM record WHERE batch_id=?', (batch_id,)).fetchall()
    counts = {}
    for row in rows:
        value = json.loads(row['normalized']).get('invoice_number')
        if value:
            key = value.strip().casefold()
            counts[key] = counts.get(key, 0) + 1
    message = 'Invoice identifier appears more than once in this import'
    for row in rows:
        normalized = json.loads(row['normalized'])
        if not normalized:
            continue
        issues = json.loads(row['issues'])
        diagnostics = [item for item in normalized.get('diagnostics', []) if item.get('message') != message]
        value = normalized.get('invoice_number')
        if value and counts.get(value.strip().casefold(), 0) > 1:
            diagnostics.append({'field': 'invoice_number', 'severity': 'non-critical', 'message': message})
        normalized['diagnostics'] = diagnostics
        issues['diagnostics'] = diagnostics
        db.execute('UPDATE record SET normalized=?, issues=? WHERE id=?',
                   (json.dumps(normalized, default=str), json.dumps(issues), row['id']))


def reconcile_bank_relationships(db, now):
    """Reverse allocations invalidated by confirmed bank reversals, preserving history."""
    from matching import reverse_allocation_in_transaction
    states = relationship_states(db)
    confirmed_targets = {link['target_record_id'] for state in states.values()
                         for link in state['relationships']
                         if link['type'] == 'reversal' and link['state'] == 'confirmed'}
    active = db.execute("""SELECT a.id, a.bank_record_id, b.batch_id FROM allocation a
                           JOIN record b ON b.id=a.bank_record_id
                           WHERE a.state IN ('proposed','confirmed')""").fetchall()
    for row in active:
        if row['bank_record_id'] in confirmed_targets:
            reverse_allocation_in_transaction(db, row['id'], row['bank_record_id'], now,
                                              reason='Confirmed source bank reversal')
        elif states.get(row['bank_record_id'], {}).get('blockers'):
            event = {'event': 'Bank relationship requires allocation review', 'allocation_id': row['id'],
                     'bank_record_id': row['bank_record_id'], 'reasons': states[row['bank_record_id']]['blockers']}
            db.execute('INSERT INTO audit VALUES (?,?,?,?)', (str(uuid.uuid4()), row['batch_id'], now, json.dumps(event)))
