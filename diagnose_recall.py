"""Trace canonical fixture misses without modifying matching or calling a provider."""
import json
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

from ai_allocation import build_context
from benchmark_shadow import _import
from canonical_benchmark import DATA, INPUT_HASHES, ROOT, digest, score
from ledger import connect
from staged_orchestration import orchestrate


def read_json(name):
    return json.loads((ROOT / name).read_text(encoding='utf-8'))


def main():
    import csv
    if {name: digest(DATA / name) for name in INPUT_HASHES} != INPUT_HASHES:
        raise ValueError('Canonical inputs changed')
    baseline = read_json('canonical_v1_baseline.json')
    legacy = read_json('canonical_v1_legacy.json')
    for report in (baseline, legacy):
        if report['input_sha256'] != INPUT_HASHES:
            raise ValueError('Benchmark report input mismatch')
        for name, expected in report['source_sha256'].items():
            if digest(ROOT / name) != expected:
                raise ValueError(f'Benchmark source mismatch: {name}')
    db = connect(':memory:')
    try:
        ib = _import(db, DATA / 'invoices.csv', 'invoice')
        bb = _import(db, DATA / 'bank_transactions.csv', 'bank')
        records = {r['id']: json.loads(r['normalized']) for r in db.execute('SELECT id,normalized FROM record')}
        names = {rid: n.get('transaction_id') or n.get('invoice_number') for rid, n in records.items()}
        ids = {v: k for k, v in names.items()}
        before = db.total_changes
        result = orchestrate(db, ib, bb, provider=None, model='offline', lookback=30, lookahead=180,
                             max_request_chars=100000, timeout=30)
        if db.total_changes != before:
            raise RuntimeError('Unexpected ledger writes')
        context = build_context(db, ib, bb, 30, 180, result['scope_id'])
        banks = {b['record_id']: b for b in context['transactions']}
        invoices = {i['record_id']: i for i in context['invoices']}
        predicted = [(names[o['bank_record_id']], names[o['invoice_record_id']], o['amount'])
                     for o in result['outcomes'] if o['outcome'] == 'deterministic']
        with (DATA / 'ground_truth_allocations.csv').open(encoding='utf-8-sig', newline='') as stream:
            truth = list(csv.DictReader(stream))
        scored = score(predicted, truth)
        if scored != baseline['metrics']:
            raise RuntimeError('Current run differs from canonical baseline')
        missed = {(r['transaction_id'], r['invoice_id']) for r in scored['missed']}
        legacy_pairs = {(r['transaction_id'], r['invoice_id']) for r in legacy['predictions']}
        legacy_only = missed & legacy_pairs
        groups = {rid: number for number, group in enumerate(result['partition_groups']) for rid in group}
        decisions = defaultdict(list)
        for d in result['dependency_decisions']:
            if d['type'] == 'reference_candidate':
                edge = result['graph']['edges'][d['edge_index']]
                decisions[(d['source'], d['target'])].append({
                    'decision': d['decision'], 'reason': d.get('reason'),
                    'category': edge.get('category'), 'evidence': edge.get('evidence')})
        outcomes = defaultdict(list)
        for o in result['outcomes']:
            if o['outcome'] == 'deterministic':
                continue
            for rid in o.get('record_ids', []):
                if rid in banks:
                    outcomes[rid].append({'stage': o['stage'], 'outcome': o['outcome'], 'reason': o.get('reason')})
        item_holds = defaultdict(list)
        for h in result['itemized_advice_holds']:
            item_holds[(h['bank_record_id'], h['invoice_record_id'])].extend(h['reasons'])
        deterministic_banks = {o['bank_record_id'] for o in result['outcomes'] if o['outcome'] == 'deterministic'}
        blockers = {b['record_id']: b for b in result['graph']['blockers']}
        truth_rows = {(r['transaction_id'], r['invoice_id']): r for r in truth}
        traces = []
        for tx, inv in sorted(missed):
            bank_id, inv_id = ids.get(tx), ids.get(inv)
            bank, invoice = banks.get(bank_id), invoices.get(inv_id)
            candidates = [c for c in (bank or {}).get('reference_candidates', []) if c.get('invoice_record_id') == inv_id]
            pair_decisions = decisions.get((bank_id, inv_id), [])
            observed = outcomes.get(bank_id, [])
            if not bank or not invoice:
                category = 'source or context unavailable'
            elif not candidates and not pair_decisions:
                category = 'reference candidate not observed'
            elif pair_decisions and all(d['decision'] == 'EXCLUDE' for d in pair_decisions):
                category = 'direct candidate excluded'
            elif any(o['stage'] == 'preparation' for o in observed):
                category = 'source eligibility blocked'
            elif bank_id in result['decision_holds']:
                category = 'legacy planner component withheld by unresolved dependency'
            elif item_holds.get((bank_id, inv_id)):
                category = 'itemized advice edge held during preflight'
            elif 'Outside configured date window' in str(result['route_reasons'].get(bank_id)) and 'Counterparty missing or differs' in str(result['route_reasons'].get(bank_id)):
                category = 'matching date and counterparty checks'
            elif 'Outside configured date window' in str(result['route_reasons'].get(bank_id)):
                category = 'matching date window'
            elif 'Counterparty missing or differs' in str(result['route_reasons'].get(bank_id)):
                category = 'matching counterparty check'
            elif 'Combined proposals exceed available balance' in str(result['route_reasons'].get(bank_id)):
                category = 'matching combined capacity check'
            elif any(o['stage'] == 'dependency' for o in observed):
                category = 'dependency closure held'
            elif any(o['stage'] == 'partial_advice' for o in observed) or bank_id in deterministic_banks:
                category = 'payment partly proposed; remaining relationship unresolved'
            elif any(o['stage'] == 'provider' for o in observed):
                category = 'routed to review without deterministic proposal'
            else:
                category = 'unclassified from exposed trace'
            trace = {'transaction_id': tx, 'invoice_id': inv,
                     'expected_amount': truth_rows[(tx, inv)]['allocation_amount'],
                     'scenario_id': truth_rows[(tx, inv)]['scenario_id'],
                     'expected_disposition': truth_rows[(tx, inv)]['expected_disposition'],
                     'legacy_only': (tx, inv) in legacy_only,
                     'category': category, 'same_shadow_partition': groups.get(bank_id) == groups.get(inv_id) if bank_id in groups and inv_id in groups else None,
                     'candidate_matches': [{k: c.get(k) for k in ('match', 'collision', 'source', 'field', 'reference')} for c in candidates],
                     'reference_decisions': pair_decisions,
                     'route_reason': result['route_reasons'].get(bank_id),
                     'component_hold_dependencies': [
                         {'type': result['dependency_decisions'][n]['type'],
                          'source': names.get(result['dependency_decisions'][n]['source']),
                          'target': names.get(result['dependency_decisions'][n]['target']),
                          'reason': result['dependency_decisions'][n].get('reason'),
                          'evidence': result['graph']['edges'][result['dependency_decisions'][n]['edge_index']].get('evidence'),
                          'source_normalized': records.get(result['dependency_decisions'][n]['source'])}
                         for n in result['decision_holds'].get(bank_id, [])],
                     'source_blocker': blockers.get(bank_id), 'invoice_blocker': blockers.get(inv_id),
                     'advice_parse': result['advice_audit'].get(bank_id),
                     'itemized_advice_holds': item_holds.get((bank_id, inv_id), []),
                     'outcomes': observed,
                     'payment_has_other_deterministic_proposal': bank_id in deterministic_banks}
            traces.append(trace)
        if len(traces) != 466 or len(legacy_only) != 159:
            raise RuntimeError('Unexpected canonical totals')
        report = {'method': 'Canonical no-provider run. Categories are first observable gates, not proven counterfactual causes; overlapping evidence is retained per relationship.',
                  'input_sha256': INPUT_HASHES, 'baseline_source_sha256': baseline['source_sha256'],
                  'counts': dict(Counter(t['category'] for t in traces)),
                  'legacy_only_counts': dict(Counter(t['category'] for t in traces if t['legacy_only'])),
                  'missed_relationships': len(traces), 'legacy_only_relationships': len(legacy_only),
                  'traces': traces}
        with (ROOT / 'recall_diagnosis.json').open('x', encoding='utf-8') as out:
            json.dump(report, out, indent=2, default=str)
            out.write('\n')
        print(json.dumps({k: report[k] for k in ('missed_relationships', 'legacy_only_relationships', 'counts', 'legacy_only_counts')}, indent=2))
    finally:
        db.close()


if __name__ == '__main__':
    main()
