"""Offline, amount-sensitive benchmark of staged deterministic proposals.

The optional legacy path is a diagnostic comparison, not the canonical score.
No model calls are made. Results do not alter the input fixture or ledger on disk.
"""
import argparse
import csv
import hashlib
import importlib.metadata
import json
import platform
import subprocess
from collections import Counter
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from benchmark_shadow import _import
from ledger import connect
from staged_orchestration import orchestrate

ROOT = Path(__file__).resolve().parent
DATA = ROOT / 'LedgerLens_V2_Bigger_Badder_Better'
INPUT_HASHES = {
    'invoices.csv': 'ffa2610975818732927949aa5bc2a599fa4c3a7d5818609fac4635f49069507b',
    'bank_transactions.csv': '5369f1c415d00f452473eec7a8efcff2a529035f98b731ebc2e12878690c50a3',
    'ground_truth_allocations.csv': '38da33396252c81c4a6b05def5b4247cdd45d8a2b48b674294a83e90ca68f390',
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def score(predictions, truth_rows):
    """Treat a wrong amount as both a false positive and missed expected edge."""
    truth = {}
    for row in truth_rows:
        key = (row['transaction_id'], row['invoice_id'])
        amount = Decimal(row['allocation_amount'])
        if key in truth or not amount.is_finite() or amount <= 0:
            raise ValueError('Duplicate or invalid ground-truth allocation')
        truth[key] = amount
    seen = Counter((tx, inv) for tx, inv, _ in predictions)
    matches = set()
    incorrect = []
    for tx, inv, amount in predictions:
        key = (tx, inv)
        amount = Decimal(str(amount))
        if not amount.is_finite() or amount <= 0:
            raise ValueError('Invalid proposed amount')
        if key in truth and truth[key] == amount and key not in matches:
            matches.add(key)
        else:
            incorrect.append({'transaction_id': tx, 'invoice_id': inv, 'amount': str(amount),
                              'reason': 'duplicate' if key in matches else
                              'wrong_amount' if key in truth else 'unexpected_pair'})
    missing = [{'transaction_id': tx, 'invoice_id': inv, 'expected_amount': str(truth[(tx, inv)])}
               for tx, inv in sorted(truth.keys() - matches)]
    correct = len(matches)
    return {'expected': len(truth), 'predictions': len(predictions), 'correct': correct,
            'false_positives': len(incorrect), 'false_negatives': len(missing),
            'precision': correct / len(predictions) if predictions else None,
            'recall': correct / len(truth) if truth else None,
            'duplicate_relationships': sum(n - 1 for n in seen.values()),
            'incorrect': sorted(incorrect, key=lambda x: (x['transaction_id'], x['invoice_id'], x['amount'])),
            'missed': missing}


def evaluate(path='staged'):
    actual_hashes = {name: digest(DATA / name) for name in INPUT_HASHES}
    if actual_hashes != INPUT_HASHES:
        raise ValueError('Fixture hashes differ from the canonical dataset')
    db = connect(':memory:')
    try:
        invoice = _import(db, DATA / 'invoices.csv', 'invoice')
        bank = _import(db, DATA / 'bank_transactions.csv', 'bank')
        names = {row['id']: json.loads(row['normalized']).get('transaction_id') or
                 json.loads(row['normalized']).get('invoice_number')
                 for row in db.execute('SELECT id,normalized FROM record')}
        before = db.total_changes
        if path == 'staged':
            result = orchestrate(db, invoice, bank, provider=None, model='offline', lookback=30,
                                 lookahead=180, max_request_chars=100000, timeout=30)
            predictions = [(names[o['bank_record_id']], names[o['invoice_record_id']], o['amount'])
                           for o in result['outcomes'] if o['outcome'] == 'deterministic']
            if db.total_changes != before:
                raise RuntimeError('Staged evaluation unexpectedly wrote to the ledger')
            state = 'deterministic proposals; not accepted or committed'
        elif path == 'legacy':
            from ai_allocation import run
            def empty_provider(payload, *, timeout):
                return {'proposals': []}
            with patch('ai_allocation.model_proposals', return_value=([], {'model': 'offline', 'response_id': None})), \
                 patch('ai_allocation.ai_config', return_value=('offline', '', 'offline')), \
                 patch('staged_orchestration.configured_provider', return_value=(empty_provider, 'offline')):
                run(db, invoice, bank, mode='continue', deterministic=True)
            predictions = [(names[r['bank_record_id']], names[r['invoice_record_id']], r['amount_decimal'])
                           for r in db.execute("SELECT bank_record_id,invoice_record_id,amount_decimal FROM allocation WHERE state='confirmed'")]
            state = 'confirmed allocations in an in-memory ledger; offline empty provider'
        else:
            raise ValueError('Unknown path')
        with (DATA / 'ground_truth_allocations.csv').open(encoding='utf-8-sig', newline='') as stream:
            metrics = score(predictions, list(csv.DictReader(stream)))
        try:
            revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True, stderr=subprocess.DEVNULL).strip()
        except (OSError, subprocess.CalledProcessError):
            revision = None
        versions = {}
        for name in ('openpyxl', 'streamlit', 'pandas'):
            try:
                versions[name] = importlib.metadata.version(name)
            except importlib.metadata.PackageNotFoundError:
                versions[name] = None
        return {'benchmark': 'ledgerlens-staged-deterministic-v1', 'path': path, 'state': state,
                'configuration': {'lookback_days': 30, 'lookahead_days': 180, 'max_request_chars': 100000,
                                  'provider': 'none' if path == 'staged' else 'offline empty stub',
                                  'import_mapping': 'benchmark_shadow._import', 'mode': 'empty in-memory ledger'},
                'input_sha256': actual_hashes, 'git_head': revision, 'python': platform.python_version(),
                'platform': platform.platform(), 'dependency_versions': versions,
                'source_sha256': {p.name: digest(p) for p in sorted(ROOT.glob('*.py')) if not p.name.startswith('test_')},
                'metrics': metrics,
                'predictions': sorted([{'transaction_id': tx, 'invoice_id': inv, 'amount': str(Decimal(str(amount)))}
                                       for tx, inv, amount in predictions], key=lambda x: (x['transaction_id'], x['invoice_id'], x['amount']))}
    finally:
        db.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--path', choices=('staged', 'legacy'), default='staged')
    parser.add_argument('--output', required=True, type=Path, help='New output file; historical reports are never overwritten')
    args = parser.parse_args()
    report = evaluate(args.path)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2)
        stream.write('\n')
    m = report['metrics']
    print(json.dumps({k: m[k] for k in ('expected', 'predictions', 'correct', 'false_positives', 'false_negatives', 'precision', 'recall')}))
    if m['precision'] != 1.0:
        raise SystemExit(1)
