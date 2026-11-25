"""Reproduce and independently analyze expanded V2 deterministic fallback routing."""
from collections import Counter, defaultdict
from decimal import Decimal
import csv, json
from pathlib import Path
from unittest.mock import patch
from openpyxl import load_workbook
from ai_allocation import build_context, current_scope, run
from benchmark_deterministic import import_csv
from deterministic_routing import plan_routes, plausible_invoice_ids
from ledger import connect
from matching import validate_allocation_group

root = Path(r'C:\Users\Taif Al Ghazali\Downloads')
db = connect(':memory:')
ib = import_csv(db, root / 'invoices_import (2).csv', 'invoice')
bb = import_csv(db, root / 'bank_transactions_import (2).csv', 'bank')
initial = build_context(db, ib, bb, 30, 180, 'legacy')
route = plan_routes(db, initial, 30, 180, 'legacy')
with patch('ai_allocation.model_proposals', return_value=([], {'model':'offline-stub','response_id':'offline'})):
    outcome = run(db, ib, bb, deterministic=True)
assert len(route['fallback_banks']) == outcome['routing']['sent_to_ai'] == 104

# Ground truth is read only after the independently routed run has completed.
book = load_workbook(root / 'LedgerLens_V2_Allocation_Directions_Manual_Review.xlsx', read_only=True, data_only=True)
ws = book['Ground_Truth_Allocations']; rows = ws.iter_rows(values_only=True); headers = next(rows)
truth, duplicates = defaultdict(list), []
for values in rows:
    row = dict(zip(headers, values))
    tid, inv, amount = row.get('bank_transaction_id') or row.get('transaction_id'), row.get('invoice_id'), row.get('expected_allocation_amount')
    if tid and inv and amount is not None and Decimal(str(amount)) > 0:
        if any(x[0] == str(inv) for x in truth[str(tid)]): duplicates.append((tid,inv))
        truth[str(tid)].append((str(inv), str(amount)))
ws = book['Transaction_Check']; rows = ws.iter_rows(values_only=True); headers = next(rows)
dispositions = {}
for values in rows:
    row = dict(zip(headers, values))
    tid = row.get('bank_transaction_id') or row.get('transaction_id')
    if tid is not None: dispositions[str(tid)] = str(row.get('expected_disposition') or '')
book.close()
post_scope=current_scope(db,ib,bb)
post = build_context(db, ib, bb, 30, 180, post_scope)
post_invoice = {r['normalized'].get('invoice_number'): r['record_id'] for r in post['invoices']}
post_bank = {r['record_id']: r for r in post['transactions']}
initial_invoices = {r['record_id']:r for r in initial['invoices'] if r['accepted'] and r['balance'] and r['balance']['valid'] and Decimal(r['balance']['remaining']) > 0}
processed = []
for bank in initial['transactions']:
    rid=bank['record_id']
    if rid not in route['fallback_banks']: continue
    tid=str(bank['normalized'].get('transaction_id'))
    candidates=bank['reference_candidates']
    strong=[c for c in candidates if c['match'] in ('exact','normalized')]
    weak=[c for c in candidates if c['match'] in ('fuzzy','inferred')]
    problems=bank.get('evidence_consistency',{}).get('problems',[])
    conflict=[x for x in problems if ('conflict' in x.lower() or 'different or partially overlapping' in x.lower() or 'duplicate or colliding' in x.lower())]
    incomplete=(len(strong)>1 and not bank.get('explicit_distribution')) or any('missing' in x.lower() or 'invalid' in x.lower() for x in problems)
    plausible=plausible_invoice_ids(db,bank,initial_invoices)
    expected=truth.get(tid,[])
    entries=[{'invoice_id':post_invoice.get(invoice), 'bank_id':rid, 'amount':amount} for invoice,amount in expected]
    local = False; local_reason='No expected positive allocation in ground truth'
    if entries:
        try:
            validate_allocation_group(db,entries,30,180,post_scope,context=post)
            local=True; local_reason='Individually passes the current group validation'
        except (ValueError,KeyError,TypeError) as error:
            local_reason=str(error)
    processed.append({'transaction_id':tid,'ground_truth_disposition':dispositions.get(tid,''),
        'no_discovered_candidate':not bool(candidates), 'no_strong_reference':not bool(strong),
        'fuzzy_or_inferred_candidate':bool(weak), 'fuzzy_candidate':any(c['match']=='fuzzy' for c in candidates), 'inferred_candidate':any(c['match']=='inferred' for c in candidates), 'weak_only':bool(weak) and not strong,
        'multiple_strong_invoices':len({c['invoice_record_id'] for c in strong})>1,
        'multiple_discovered_invoices':len({c['invoice_record_id'] for c in candidates})>1,
        'multiple_plausible_invoices':len(plausible)>1,
        'incomplete_or_unparsed_distribution':bool(incomplete),
        'conflict_flagged':bool(conflict), 'other_evidence_problem':bool(problems),
        'unrecognized_reference':bool(bank.get('unrecognized_references')),
        'locally_eligible_ground_truth':local, 'local_eligibility_reason':local_reason,
        'ground_truth_expected_edges':len(expected), 'strong_invoice_refs':'; '.join(c['invoice_identifier'] for c in strong),
        'problem_details':'; '.join(problems)})

locally_eligible = [r for r in processed if r['locally_eligible_ground_truth']]
all_entries=[]
for r in locally_eligible:
    bank=next(b for b in post['transactions'] if str(b['normalized'].get('transaction_id'))==r['transaction_id'])
    all_entries.extend({'invoice_id':post_invoice[invoice], 'bank_id':bank['record_id'], 'amount':amount} for invoice,amount in truth[r['transaction_id']])
try:
    if all_entries: validate_allocation_group(db,all_entries,30,180,post_scope,context=post)
    collective='passed'
except ValueError as error:
    collective='failed: '+str(error)
path=Path('routing_analysis_expanded_v2.csv')
with path.open('w',encoding='utf-8-sig',newline='') as f:
    writer=csv.DictWriter(f,fieldnames=list(processed[0]))
    writer.writeheader();writer.writerows(processed)
flags=['no_discovered_candidate','no_strong_reference','fuzzy_or_inferred_candidate','fuzzy_candidate','inferred_candidate','weak_only','multiple_strong_invoices','multiple_discovered_invoices','multiple_plausible_invoices','incomplete_or_unparsed_distribution','conflict_flagged','other_evidence_problem','unrecognized_reference','locally_eligible_ground_truth']
summary={k:sum(row[k] for row in processed) for k in flags}
# Controlled routing ablations: exclude selected unresolved bank records from the
# model input only for diagnosis, then rerun the unchanged planner. Never use the
# resulting hypothetical decisions to modify the reconciliation ledger.
fallback_records = {b['record_id']: b for b in initial['transactions'] if b['record_id'] in route['fallback_banks']}
no_candidate = {rid for rid, b in fallback_records.items() if not b['reference_candidates']}
review_truth_ids = {rid for rid, b in fallback_records.items() if dispositions.get(str(b['normalized'].get('transaction_id')), '').upper() == 'MANUAL_REVIEW'}
locally_eligible_ids = {rid for rid, b in fallback_records.items() if any(r['transaction_id'] == str(b['normalized'].get('transaction_id')) and r['locally_eligible_ground_truth'] for r in processed)}
def ablation(excluded):
    subset = dict(initial)
    subset['transactions'] = [b for b in initial['transactions'] if b['record_id'] not in excluded]
    variant = plan_routes(db, subset, 30, 180, 'legacy')
    return len(variant['resolved_banks'] & locally_eligible_ids)
summary['diagnostic_ablation'] = {'remove_no_discoverable_reference_releases_eligible':ablation(no_candidate),
    'remove_expected_review_cases_releases_eligible':ablation(review_truth_ids),
    'remove_both_releases_eligible':ablation(no_candidate | review_truth_ids)}
review_ids={r[0] for r in db.execute("SELECT DISTINCT bank_record_id FROM allocation_review WHERE status='pending'")}
summary['locally_eligible_with_pending_review'] = sum(1 for r in processed if r['locally_eligible_ground_truth'] and any(b['record_id'] in review_ids and str(b['normalized'].get('transaction_id')) == r['transaction_id'] for b in post['transactions']))
summary.update({'transactions':len(processed),'ground_truth_dispositions':dict(Counter(r['ground_truth_disposition'] for r in processed)),
 'local_ineligible_reasons':dict(Counter(r['local_eligibility_reason'] for r in processed if not r['locally_eligible_ground_truth'])),
 'locally_eligible_collective_check':collective, 'duplicate_ground_truth_edges':len(duplicates),
 'manually_reviewed':outcome['routing']['manual_review_transactions'], 'output':str(path.resolve())})
print(json.dumps(summary,indent=2))
db.close()
