"""External, manually verified benchmark manifests. No dataset discovery."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile
import time

from ai_mapping import MAPPING_VERSION, detect_columns, worksheet_context, worksheet_sample
from ledger import connect, detect_header_row, import_excel, table_headers, workbook
from server_config import groq_config


def read_manifest(path):
    path = Path(path).resolve()
    manifest = json.loads(path.read_text(encoding='utf-8-sig'))
    if manifest.get('version') != 1 or not isinstance(manifest.get('cases'), list) or not manifest['cases']:
        raise ValueError('Use manifest version 1 with a nonempty cases list.')
    ids = set()
    for case in manifest['cases']:
        required = {'id', 'file', 'sheet', 'header_row', 'kind', 'currency', 'direction',
                    'mapping', 'expected', 'verified_by', 'verified_at'}
        if not required <= case.keys() or not case['verified_by'] or not case['verified_at']:
            raise ValueError('Every case needs inputs, expected outcomes and manual verification metadata.')
        if case['id'] in ids:
            raise ValueError('Case IDs must be unique.')
        ids.add(case['id'])
        if case['kind'] not in ('invoice', 'bank') or type(case['header_row']) is not int or case['header_row'] < 1:
            raise ValueError('Invalid record type or header row.')
        if not isinstance(case['mapping'], dict) or not isinstance(case['expected'], dict):
            raise ValueError('Mapping and expected outcomes must be objects.')
        expected = case['expected']
        if not {'row_count', 'accepted_count', 'rows'} <= expected.keys():
            raise ValueError('Expected outcomes must include row_count, accepted_count and rows.')
        if not isinstance(expected['rows'], list) or len(expected['rows']) != expected['row_count']:
            raise ValueError('Expected rows must enumerate every retained source row, including blanks.')
        numbers = [row['row_number'] for row in expected['rows']]
        if len(set(numbers)) != len(numbers):
            raise ValueError('Expected row numbers must be unique.')
        for row in expected['rows']:
            if type(row.get('accepted')) is not bool or not isinstance(row.get('values'), dict):
                raise ValueError('Each expected row needs a boolean accepted flag and values object.')
    return manifest


def run_benchmark(manifest_path, mode='import'):
    if mode not in ('import', 'ai'):
        raise ValueError('Mode must be import or ai.')
    manifest_path = Path(manifest_path).resolve()
    manifest = read_manifest(manifest_path)
    key, model = groq_config() if mode == 'ai' else ('', None)
    if mode == 'ai' and not key:
        raise ValueError('Groq is not configured.')
    results = []
    for case in manifest['cases']:
        started = time.monotonic()
        report = {'id': case['id'], 'checks': [], 'status': 'error'}
        def check(name, expected, actual):
            report['checks'].append({'name': name, 'expected': expected, 'actual': actual,
                                     'passed': type(expected) is type(actual) and expected == actual})
        try:
            source_path = (manifest_path.parent / case['file']).resolve()
            content = source_path.read_bytes()
            report['source_sha256'] = hashlib.sha256(content).hexdigest()
            if case.get('sha256') and case['sha256'] != report['source_sha256']:
                raise ValueError('Source digest differs from the verified manifest.')
            mapping, kind, direction, analysis = case['mapping'], case['kind'], case['direction'], None
            if mode == 'ai':
                book = workbook(content, source_path.name)
                try:
                    headers = table_headers(book, case['sheet'], case['header_row'])
                    rows, metadata = worksheet_sample(book[case['sheet']], case['header_row'], len(headers))
                    context = worksheet_context(book[case['sheet']], case['header_row'], headers,
                                                detect_header_row(book[case['sheet']]))
                    analysis = detect_columns(headers, rows, 'auto', key, model, case['sheet'],
                                              filename=source_path.name, sheets=book.sheetnames,
                                              metadata=metadata, header_row=case['header_row'],
                                              workbook_context=context)
                finally:
                    book.close()
                mapping, kind = analysis['mapping'], analysis['kind']
                direction = analysis['invoice_direction'] if kind == 'invoice' else 'bank'
                check('classification.kind', case['kind'], kind)
                check('classification.direction', case['direction'], direction)
                check('mapping', case['mapping'], mapping)
                if 'requires_confirmation' in case:
                    check('requires_confirmation', case['requires_confirmation'], analysis['requires_confirmation'])
                report['usage'] = analysis.get('usage', {})
                if kind is None:
                    raise ValueError('AI could not classify the document for import.')
            with tempfile.TemporaryDirectory(prefix='ledgerlens-benchmark-') as directory:
                db = connect(Path(directory) / 'benchmark.sqlite')
                try:
                    batch = import_excel(db, content, source_path.name, case['sheet'], case['header_row'],
                                         mapping, kind, case['currency'], direction, analysis=analysis,
                                         reconciliation_field=case.get('reconciliation_field'))
                    records = db.execute('SELECT * FROM record WHERE batch_id=? ORDER BY row_number', (batch,)).fetchall()
                    expected = case['expected']
                    check('row_count', expected['row_count'], len(records))
                    check('accepted_count', expected['accepted_count'], sum(row['accepted'] for row in records))
                    actual_rows = {row['row_number']: row for row in records}
                    check('row_numbers', sorted(row['row_number'] for row in expected['rows']), sorted(actual_rows))
                    for row in expected['rows']:
                        number = row['row_number']
                        if number not in actual_rows:
                            continue
                        actual = actual_rows[number]
                        check(f'row.{number}.accepted', row['accepted'], bool(actual['accepted']))
                        normalized = json.loads(actual['normalized'])
                        for field, value in row['values'].items():
                            check(f'row.{number}.{field}.present', True, field in normalized)
                            check(f'row.{number}.{field}', value, normalized.get(field))
                        if 'diagnostics' in row:
                            check(f'row.{number}.diagnostics', row['diagnostics'],
                                  json.loads(actual['issues']).get('diagnostics', []))
                    check('original_bytes_preserved', True,
                          db.execute('SELECT original FROM batch WHERE id=?', (batch,)).fetchone()[0] == content)
                finally:
                    db.close()
            report['status'] = 'passed' if all(item['passed'] for item in report['checks']) else 'failed'
        except Exception as error:
            report['error'] = str(error)
        report['elapsed_seconds'] = round(time.monotonic() - started, 3)
        results.append(report)
    return {'report_version': 1, 'mode': mode, 'model': model, 'mapping_version': MAPPING_VERSION,
            'manifest_sha256': hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
            'summary': {status: sum(case['status'] == status for case in results)
                        for status in ('passed', 'failed', 'error')},
            'cases': results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--mode', choices=('import', 'ai'), default='import',
                        help='ai sends source headers and five rows to configured Groq')
    parser.add_argument('--output', type=Path, required=True, help='New report file; existing files are never overwritten')
    args = parser.parse_args()
    # Reserve an output path before any paid API calls. Exclusive creation protects datasets and expectations.
    try:
        with args.output.open('x', encoding='utf-8') as output:
            result = run_benchmark(args.manifest, args.mode)
            json.dump(result, output, ensure_ascii=False, indent=2, allow_nan=False)
    except (ValueError, OSError) as error:
        parser.exit(2, str(error) + '\n')
    return int(any(case['status'] != 'passed' for case in result['cases']))


if __name__ == '__main__':
    raise SystemExit(main())
