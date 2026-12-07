"""Offline claim inventory; fixture truth is used only after orchestration."""
import json
import os
import re
import runpy
import shutil
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def advice_items(text, invoice_name):
    items = []
    if not isinstance(text, str):
        return items
    for token in re.split(r'[;\n]', text):
        match = re.fullmatch(r'\s*([^:;=]+?)\s*[:=]\s*(?:([A-Za-z]{3})\s+)?(\d+(?:\.\d{1,2})?)(?:\s+([A-Za-z]{3}))?\s*', token)
        if match and match.group(1).strip().casefold() == invoice_name.casefold():
            items.append({'field': 'remittance_advice', 'excerpt': token.strip(),
                          'amount': match.group(3), 'currency': match.group(2) or match.group(4)})
    return items


def main():
    # The earlier benchmark writes a report relative to the current directory.
    # Run it in a temporary directory so the existing report is not replaced.
    with tempfile.TemporaryDirectory() as work:
        shutil.copyfile(ROOT / 'joint_and_missed_audit.json', Path(work) / 'joint_and_missed_audit.json')
        original = Path.cwd()
        try:
            os.chdir(work)
            state = runpy.run_path(str(ROOT / 'benchmark_m33.py'))
        finally:
            os.chdir(original)

    result, context = state['r'], state['context']
    names, directory, rows = state['names'], state['directory'], state['rows']
    scenarios = [s for s in rows(directory / 'scenario_catalog.csv') if s['scenario_type'] == 'many_to_many']
    invoice_names = {x.strip() for s in scenarios for x in s['invoice_ids'].split(';')}
    invoice_ids = {rid for rid, name in names.items() if name in invoice_names}
    invoices = {i['record_id']: i for i in context['invoices']}
    banks = {b['record_id']: b for b in context['transactions']}
    handling = {e['decision']['edge_index']: e for e in result['dependency_evaluations']}
    handling.update({e['decision']['edge_index']: e for e in result['itemized_advice_evaluations']})
    records = []
    for d in result['dependency_decisions']:
        if d['target'] not in invoice_ids or d['type'] not in ('reference_candidate', 'possible_shared_capacity'):
            continue
        bank, invoice = banks.get(d['source']), invoices.get(d['target'])
        if not bank or not invoice:
            continue
        edge = result['graph']['edges'][d['edge_index']]
        evidence = edge.get('evidence', {})
        evaluation = handling.get(d['edge_index'])
        instructions = [i for i in bank.get('evidence_consistency', {}).get('instructions', [])
                        if i['invoice_record_id'] == d['target']]
        instructions += advice_items(bank['normalized'].get('remittance_advice'), names[d['target']])
        if evaluation and evaluation['handling'] == 'non_actionable_transaction':
            classification = 'ineligible transaction'
        elif (evaluation and evaluation['handling'] == 'informational_superseded') or d['decision'] == 'EXCLUDE':
            classification = 'superseded incidental match'
        elif evaluation:
            classification = evaluation['handling']
        elif d['type'] == 'possible_shared_capacity':
            classification = 'unverified claim'
        elif evidence.get('match') == 'fuzzy':
            classification = 'weak fuzzy match'
        elif evidence.get('match') == 'inferred':
            classification = 'inferred reference'
        elif edge.get('independent_advice_claim') and any(i.get('amount') for i in instructions):
            classification = 'explicit remittance-advice allocation'
        elif d['decision'] == 'INCLUDE':
            classification = 'corroborated reference'
        else:
            classification = 'explicit invoice reference (unverified)'
        records.append({'transaction': names[d['source']], 'invoice': names[d['target']],
                        'classification': classification, 'decision': d['decision'],
                        'financial_relevance': evaluation['reason'] if evaluation else d['reason'],
                        'evidence': evidence, 'instructions': instructions,
                        'payment_amount': bank['normalized'].get('signed_amount'),
                        'payment_remaining': (bank.get('balance') or {}).get('remaining'),
                        'payment_date': bank['normalized'].get('transaction_date'),
                        'value_date': bank['normalized'].get('value_date'),
                        'invoice_remaining': (invoice.get('balance') or {}).get('remaining'),
                        'invoice_date': invoice['normalized'].get('invoice_date')})
    metrics = dict(state['metrics'])
    metrics['precision'] = len(state['correct']) / len(state['actual']) if state['actual'] else None
    metrics['recall'] = len(state['correct']) / len(state['truth']) if state['truth'] else None
    metrics['remaining_missed_pairs'] = len(state['truth']) - len(state['correct'])
    baseline = json.loads((ROOT / 'm33_shadow_results.json').read_text(encoding='utf-8'))
    baseline_pairs = {(p['transaction'], p['invoice']) for p in baseline['proposals']}
    baseline_transactions = {t for t, _ in baseline_pairs}
    new_pairs = set(state['actual']) - baseline_pairs
    metrics['new_deterministic_transactions'] = len({t for t, _ in state['actual']} - baseline_transactions)
    metrics['new_correct_allocation_pairs'] = len(new_pairs & state['correct'])
    item_holds = [{'transaction': names.get(h['bank_record_id'], h['bank_record_id']),
                   'invoice': names.get(h['invoice_record_id'], h['invoice_record_id']),
                   'reasons': h['reasons']} for h in result['itemized_advice_holds']]
    audit = {'scope': 'Observed candidate and same-party links to invoices in many-to-many scenarios; classifications describe evidence, not proof of allocation.',
             'counts_by_relationship': dict(Counter(r['classification'] for r in records)),
             'metrics': metrics, 'many_to_many_cases': {k: v for k, v in state['cases'].items() if v['cohort'] == 'many_to_many'},
             'itemized_advice_holds': item_holds, 'remaining_misses': state['result']['misses'],
             'relationships': records}
    output = ROOT / 'competing_claim_audit.json'
    output.write_text(json.dumps(audit, indent=2, default=str), encoding='utf-8')
    print('Claim classifications:', audit['counts_by_relationship'])
    print('Audit:', output)


if __name__ == '__main__':
    main()
