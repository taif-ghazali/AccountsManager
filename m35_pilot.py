"""Prepare or replay a bounded, explicitly approved synthetic-fixture pilot.

Preparation performs no network calls and writes no ledger state. Live replay
requires the reviewed manifest hash and an explicit data-suitability flag.
"""
import argparse
import hashlib
import itertools
import json
import uuid
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from benchmark_shadow import _import
from stress_evaluation import rows
from ledger import connect
from matching import validate_allocation_group
from server_config import ai_config
from staged_orchestration import orchestrate

ROOT = Path(__file__).resolve().parent
FIXTURE = ROOT / 'LedgerLens_V2_Bigger_Badder_Better'
PREPARED = ROOT / 'm35_pilot_prepared.json'
RESULT = ROOT / 'm35_pilot_results.json'
LIMIT = 5


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def fixture_hashes():
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(FIXTURE.glob('*.csv'))}


def request_details(payload):
    content = json.loads(payload['messages'][1]['content'])
    banks = content['transactions']
    invoices = {i['record_id']: i for i in content['invoices']}
    tags = set()
    permitted = set(content['permitted_ids']['transactions'])
    for bank in banks:
        if bank['record_id'] not in permitted:
            continue
        candidates = bank.get('reference_candidates', [])
        if bank.get('remittance_advice'):
            tags.add('remittance advice')
            advice = bank['remittance_advice'].casefold()
            exact = [c for c in candidates if c['match'] in ('exact', 'normalized')]
            if any(invoices.get(c['invoice_record_id'], {}).get('invoice_number', '').casefold() not in advice for c in exact):
                tags.add('partial advice or reference mismatch')
        if bank.get('evidence_consistency', {}).get('problems') or bank.get('unrecognized_references'):
            tags.add('conflicting or unrecognized evidence')
        if len(candidates) > 1 or any(c['match'] in ('fuzzy', 'inferred') or c['collision'] for c in candidates):
            tags.add('ambiguous references')
    claims = Counter(c['invoice_record_id'] for b in banks for c in b.get('reference_candidates', [])
                     if c['match'] in ('exact', 'normalized'))
    if any(n > 1 for n in claims.values()):
        tags.add('shared invoice claims')
    tags.add('deterministic options exhausted')
    return {'tags': sorted(tags), 'transaction_ids': sorted(b['transaction_id'] for b in banks),
            'target_transaction_ids': sorted(b['transaction_id'] for b in banks if b['record_id'] in permitted),
            'invoice_numbers': sorted(i['invoice_number'] for i in invoices.values()),
            'transaction_count': len(banks), 'invoice_count': len(invoices)}


def eligible_targets(payload):
    """Find payments with at least one date/currency-compatible candidate."""
    ctx = json.loads(payload['messages'][1]['content'])
    invoices = {i['record_id']: i for i in ctx['invoices']}
    eligible = []
    for b in ctx['transactions']:
        candidates = [invoices[c['invoice_record_id']] for c in b.get('reference_candidates', [])
                      if c['invoice_record_id'] in invoices]
        if not candidates:
            candidates = list(invoices.values())
        possible = False
        for i in candidates:
            try:
                signed, remaining = Decimal(b['signed_amount']), Decimal(b['remaining'])
                if not signed.is_finite() or not remaining.is_finite() or remaining <= 0 or not signed:
                    continue
                if not b.get('currency') or b['currency'] != i.get('currency'):
                    continue
                if (i.get('direction') == 'receivable') != (signed > 0) or i.get('direction') not in ('receivable', 'payable'):
                    continue
                anchor = date.fromisoformat(i['invoice_date'])
                dates = [date.fromisoformat(b['transaction_date'])]
                if b.get('value_date'):
                    dates.append(date.fromisoformat(b['value_date']))
                if not any(-ctx['date_window']['lookback_days'] <= (d-anchor).days <= ctx['date_window']['lookahead_days'] for d in dates):
                    continue
                possible = True
                break
            except (KeyError, ValueError, TypeError, ArithmeticError):
                continue
        if possible:
            eligible.append(b['record_id'])
    return eligible


def financially_possible(payload):
    return bool(eligible_targets(payload))


def select_requests(candidates, limit=LIMIT):
    """Greedily cover evidence types without duplicated transaction contexts."""
    priorities = ['partial advice or reference mismatch', 'shared invoice claims',
                  'conflicting or unrecognized evidence', 'ambiguous references',
                  'deterministic options exhausted']
    chosen, used = [], set()
    for tag in priorities:
        for candidate in candidates:
            details = candidate['details']
            tx = set(details['transaction_ids'])
            if tag not in details['tags'] or tx & used or not financially_possible(candidate['request']):
                continue
            chosen.append(candidate)
            used.update(tx)
            break
        if len(chosen) >= limit:
            break
    return chosen


def unresolved_competitors(entries, report):
    """Do not approve one side of an omitted unresolved capacity claim."""
    pairs = {(e['bank_id'], e['invoice_id']) for e in entries}
    invoice_ids = {invoice for _, invoice in pairs}
    independent = {e['decision']['edge_index'] for e in report['dependency_evaluations']}
    independent.update(e['decision']['edge_index'] for e in report.get('itemized_advice_evaluations', []))
    return [d for d in report['dependency_decisions']
            if d['target'] in invoice_ids and d['type'] in ('reference_candidate', 'possible_shared_capacity')
            and d['decision'] != 'EXCLUDE' and d['edge_index'] not in independent
            and (d['source'], d['target']) not in pairs]


def normalize_pilot_response(payload, response):
    """Check pilot-only fields, then pass the existing schema to orchestration."""
    if not isinstance(response, dict) or set(response) != {'proposals'} or not isinstance(response['proposals'], list):
        raise ValueError('Pilot response must contain only a proposals array')
    content = json.loads(payload['messages'][1]['content'])
    targets = set(content['permitted_ids']['transactions'])
    banks = {b['record_id']: b for b in content['transactions']}
    totals, unapplied, normalized = {}, {}, []
    for proposal in response['proposals']:
        if not isinstance(proposal, dict):
            raise ValueError('Pilot proposal must be an object')
        bank_id = proposal.get('bank_record_id')
        if not isinstance(bank_id, str) or bank_id not in targets or bank_id not in banks:
            raise ValueError('Pilot proposal targets a context-only or unknown payment')
        if not isinstance(proposal.get('uncertainty'), str) or not proposal['uncertainty'].strip():
            raise ValueError('Pilot proposal requires an uncertainty explanation')
        try:
            remainder = Decimal(proposal['unapplied_amount']) if isinstance(proposal.get('unapplied_amount'), str) else None
            if remainder is None or not remainder.is_finite() or remainder < 0:
                raise ValueError()
            amount = Decimal(proposal['amount']) if isinstance(proposal.get('amount'), str) else None
            if amount is not None and (not amount.is_finite() or amount <= 0):
                raise ValueError()
            if proposal.get('invoice_record_id') is not None and amount is None:
                raise ValueError()
        except (ValueError, TypeError, ArithmeticError):
            raise ValueError('Pilot amounts must be finite decimal strings with a nonnegative unapplied amount') from None
        if bank_id in unapplied and unapplied[bank_id] != remainder:
            raise ValueError('Inconsistent unapplied amounts for one payment')
        unapplied[bank_id] = remainder
        totals[bank_id] = totals.get(bank_id, Decimal()) + (amount or Decimal())
        normalized.append({k: v for k, v in proposal.items() if k not in ('unapplied_amount', 'uncertainty')})
    for bank_id, total in totals.items():
        remaining = Decimal(str(banks[bank_id]['remaining']))
        if not remaining.is_finite() or total + unapplied[bank_id] != remaining:
            raise ValueError('Proposed and unapplied amounts do not equal the remaining payment')
    return {'proposals': normalized}


def main():
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--live', action='store_true', help='Transmit only reviewed requests after explicit authorization')
    modes.add_argument('--verify-replay', action='store_true', help='Check prepared requests can be reproduced without network calls')
    parser.add_argument('--approved-sha256', help='SHA-256 of the exact prepared manifest')
    parser.add_argument('--confirm-synthetic', action='store_true', help='Confirm all data is synthetic and appropriate for the endpoint')
    args = parser.parse_args()
    if args.live and (not args.confirm_synthetic or not args.approved_sha256):
        parser.error('Live mode requires explicit synthetic-data confirmation and the approved manifest SHA-256')

    before_hashes = fixture_hashes()
    provider, key, model = ai_config()
    approved = None
    if args.live or args.verify_replay:
        raw = PREPARED.read_bytes()
        if args.live and hashlib.sha256(raw).hexdigest() != args.approved_sha256:
            raise ValueError('Prepared manifest hash differs from the explicitly approved hash')
        approved = json.loads(raw)
        if approved['fixture_hashes'] != before_hashes or approved['provider'] != provider or approved['model'] != model:
            raise ValueError('Fixture or provider changed since review')
        if args.live and not key:
            raise ValueError('Configured provider credential is missing')

    db = connect(':memory:')
    # Stable fixture-only record IDs allow exact reviewed payloads to be replayed
    # after a separate approval turn. This patch ends immediately after import.
    sequence = itertools.count(1)
    with patch('ledger.uuid.uuid4', side_effect=lambda: uuid.UUID(int=next(sequence))):
        invoice_batch = _import(db, FIXTURE / 'invoices.csv', 'invoice')
        bank_batch = _import(db, FIXTURE / 'bank_transactions.csv', 'bank')
    names = {}
    for row in db.execute('SELECT id,normalized FROM record'):
        data = json.loads(row['normalized'])
        names[row['id']] = data.get('transaction_id') or data['invoice_number']
    candidates, calls = [], []
    selected_by_hash = {c['request_sha256']: c for c in approved['requests']} if approved else {}

    def capture(payload, *, timeout):
        # Keep the existing strict response contract; add pilot-specific
        # abstention, unapplied-amount and human-review instructions.
        payload['messages'][0]['content'] += ('\nFor this pilot, abstain when evidence is insufficient. '
            'Each proposal must additionally contain unapplied_amount (a nonnegative decimal string, the same '
            'for each proposal of the same payment) and uncertainty (a nonempty explanation string). '
            'Proposed amounts for each payment plus its unapplied_amount must equal its remaining balance. '
            'List conflicts in inconsistencies. All proposals require human review; recommend review. '
            'Return an empty proposals array to abstain.')
        payload['max_completion_tokens'] = 4096
        content = json.loads(payload['messages'][1]['content'])
        allowed = eligible_targets(payload)
        content['permitted_ids']['transactions'] = allowed
        payload['messages'][0]['content'] += ('\nOnly transaction IDs in permitted_ids.transactions may receive proposals. '
            'Other transactions are competing context only and must not receive proposals.')
        content['unresolved_questions'] = [
            {'bank_record_id': b['record_id'],
             'question': 'Which invoice amounts are explicitly supported, what conflicting claims require review, and how much remains unapplied? Abstain if unresolved.'}
            for b in content['transactions'] if b['record_id'] in allowed]
        payload['messages'][1]['content'] = json.dumps(content, ensure_ascii=False, separators=(',', ':'))
        request_hash = digest(payload)
        if approved and request_hash in selected_by_hash:
            if args.verify_replay:
                calls.append({'request_sha256': request_hash})
                return {'proposals': []}
            from stress_pilot import call_pilot
            audit = {'request_sha256': request_hash}
            calls.append(audit)
            try:
                response = call_pilot(payload, timeout, audit)
                proposals = response.get('proposals') if isinstance(response, dict) else None
                audit['structured_proposal_count'] = len(proposals) if isinstance(proposals, list) else None
                return normalize_pilot_response(payload, response)
            except ValueError as exc:
                audit['pilot_validation_error'] = str(exc)
                raise
        if not approved:
            candidates.append({'request_sha256': request_hash, 'request': payload,
                               'details': request_details(payload)})
        return {'proposals': []}

    writes = db.total_changes
    report = orchestrate(db, invoice_batch, bank_batch, provider=capture, model=model)
    assert db.total_changes == writes, 'Orchestration wrote to the ledger'
    assert fixture_hashes() == before_hashes, 'Fixture changed during evaluation'
    if not approved:
        selected = select_requests(candidates)
        wanted = next((rid for rid, name in names.items() if name == 'TXN-0331'), None)
        blocked = [o for o in report['outcomes'] if wanted in o.get('record_ids', [])
                   and o['outcome'] in ('needs_review', 'blocked')]
        txn0331 = {'requested': True, 'in_selected_request': any('TXN-0331' in c['details']['transaction_ids'] for c in selected),
                   'reasons': sorted({o['reason'] for o in blocked}),
                   'largest_dependency_record_count': max((len(o.get('record_ids', [])) for o in blocked), default=0)}
        target_invoices = {d['target'] for d in report['dependency_decisions']
                           if d['source'] == wanted and d['type'] == 'reference_candidate'
                           and d['decision'] == 'INCLUDE'}
        txn0331['direct_claimants'] = [
            {'transaction': names.get(d['source'], d['source']), 'invoice': names.get(d['target'], d['target']),
             'decision': d['decision'], 'reason': d['reason']}
            for d in report['dependency_decisions']
            if d['target'] in target_invoices and d['type'] in ('reference_candidate', 'possible_shared_capacity')
            and d['decision'] != 'EXCLUDE']
        txn0331['note'] = 'Diagnostic only; no request was assembled by dropping the rest of the dependency closure.'
        manifest = {'version': 1, 'mode': 'prepared_only', 'provider': provider, 'model': model,
                    'credential_configured': bool(key), 'fixture_hashes': before_hashes,
                    'synthetic_fixture_statement': 'The fixture README describes all records as synthetic; confirm suitability before transmission.',
                    'selection': {'maximum_requests': LIMIT, 'eligible_contexts': len(candidates),
                                  'selected_requests': len(selected), 'categories': sorted({t for c in selected for t in c['details']['tags']}),
                                  'tx_0331': txn0331,
                                  'method': 'Existing orchestrator closures; require payment date/currency feasibility; greedily cover evidence categories without repeated transactions.'},
                    'requests': selected, 'network_calls': 0, 'ledger_changes_after_import': db.total_changes - writes,
                    'live_results': None}
        PREPARED.write_bytes(json.dumps(manifest, indent=2, ensure_ascii=False).encode('utf-8'))
        print(json.dumps({'provider': provider, 'model': model, 'selection': manifest['selection'],
                          'manifest_sha256': hashlib.sha256(PREPARED.read_bytes()).hexdigest()}, indent=2))
    elif args.verify_replay:
        seen = [c['request_sha256'] for c in calls]
        missing = sorted(set(selected_by_hash) - set(seen))
        if missing or len(seen) != len(selected_by_hash):
            raise ValueError(f'Prepared requests did not reproduce exactly: missing={missing}, observed={len(seen)}')
        print(json.dumps({'reproduced_requests': len(seen), 'network_calls': 0,
                          'ledger_changes_after_import': db.total_changes - writes}, indent=2))
    else:
        # No model output is accepted on schema alone. Re-run the existing group
        # financial validator and retain every accepted item for human review.
        validations, accepted = [], []
        for call in calls:
            request = selected_by_hash[call['request_sha256']]
            request_content = json.loads(request['request']['messages'][1]['content'])
            ids = {b['record_id'] for b in request_content['transactions']}
            targets = set(request_content['permitted_ids']['transactions'])
            outcomes = [dict(o) for o in report['outcomes'] if 'proposal' in o
                        and ids.issubset(set(o.get('record_ids', [])))
                        and o.get('outcome') in ('validated', 'rejected', 'needs_review')]
            for outcome in outcomes:
                if isinstance(outcome['proposal'], dict) and outcome['proposal'].get('bank_record_id') not in targets:
                    outcome.update(outcome='rejected', reason='Transaction is context only and is not a permitted pilot target')
            eligible = [o for o in outcomes if o['outcome'] == 'validated']
            entries = [{'bank_id': o['proposal']['bank_record_id'], 'invoice_id': o['proposal']['invoice_record_id'],
                        'amount': o['proposal']['amount']} for o in eligible]
            error = None
            if entries:
                competitors = unresolved_competitors(entries, report)
                if competitors:
                    error = 'Unresolved competing invoice claims were not included in the proposed group'
                else:
                    try:
                        validate_allocation_group(db, entries, 30, 180, report['scope_id'])
                    except ValueError as exc:
                        error = str(exc)
            if entries and error is None:
                accepted.extend(entries)
            validations.append({'request_sha256': call['request_sha256'], 'outcomes': outcomes,
                                'group_financial_validation': error or ('passed' if entries else 'no proposals'),
                                'review_required': True})
        # Ground truth is opened only after all provider requests and validation.
        truth = {(r['transaction_id'], r['invoice_id']): Decimal(r['allocation_amount'])
                 for r in rows(FIXTURE / 'ground_truth_allocations.csv')}
        raw_pairs, raw_correct = 0, 0
        for call in calls:
            try:
                body = json.loads(call['response']['choices'][0]['message']['content'])
                proposals = body['proposals']
                if not isinstance(proposals, list):
                    continue
                for proposal in proposals:
                    if not isinstance(proposal, dict) or proposal.get('invoice_record_id') is None:
                        continue
                    raw_pairs += 1
                    try:
                        pair = (names.get(proposal.get('bank_record_id')), names.get(proposal.get('invoice_record_id')))
                        value = Decimal(str(proposal.get('amount')))
                        if value.is_finite() and pair in truth and truth[pair] == value:
                            raw_correct += 1
                    except (ArithmeticError, TypeError, ValueError):
                        pass
            except (KeyError, IndexError, TypeError, ValueError):
                continue
        evaluated = {(names[e['bank_id']], names[e['invoice_id']]): Decimal(e['amount']) for e in accepted}
        correct = {pair for pair, value in evaluated.items() if truth.get(pair) == value}
        selected_txs = {t for c in approved['requests'] for t in c['details']['target_transaction_ids']}
        expected = {pair for pair in truth if pair[0] in selected_txs}
        raw_count = sum(c.get('structured_proposal_count') or 0 for c in calls)
        rejected_count = sum(o['outcome'] == 'rejected' for v in validations for o in v['outcomes'])
        group_rejected = sum(len([o for o in v['outcomes'] if o['outcome'] == 'validated'])
                             for v in validations if v['group_financial_validation'] not in ('passed', 'no proposals'))
        rejected_count += sum(c.get('structured_proposal_count') or 0 for c in calls if c.get('pilot_validation_error'))
        successful = {c['request_sha256'] for c in calls if 'error' not in c and
                      'pilot_validation_error' not in c and 'response' in c}
        abstained = sum(v['request_sha256'] in successful and not any(o.get('proposal') for o in v['outcomes'])
                        for v in validations)
        usage = [c.get('usage') for c in calls]
        tokens = {field: (sum(u[field] for u in usage) if usage and all(isinstance(u, dict) and
                  isinstance(u.get(field), (int, float)) for u in usage) else None)
                  for field in ('prompt_tokens', 'completion_tokens')}
        total_cost = (sum(u['cost'] for u in usage) if usage and all(isinstance(u, dict) and
                      isinstance(u.get('cost'), (int, float)) for u in usage) else None)
        metrics = {'raw_proposed_pairs': raw_pairs, 'raw_correct_pairs': raw_correct,
                   'raw_incorrect_pairs': raw_pairs - raw_correct,
                   'raw_proposal_precision': raw_correct / raw_pairs if raw_pairs else None,
                   'correct_validated_pairs': len(correct), 'incorrect_validated_pairs': len(evaluated) - len(correct),
                   'proposal_precision': len(correct) / len(evaluated) if evaluated else None,
                   'selected_expected_pairs': len(expected),
                   'selected_recall': len(correct) / len(expected) if expected else None,
                   'development_fixture_recall_contribution': len(correct) / len(truth) if truth else None,
                   'raw_proposals': raw_count, 'rejected_proposals': rejected_count + group_rejected,
                   'validation_rejection_rate': (rejected_count + group_rejected) / raw_count if raw_count else None,
                   'abstained_requests': abstained,
                   'abstention_rate': abstained / len(successful) if successful else None,
                   'request_count': len(calls),
                   'successful_request_count': len(successful), 'tokens': tokens,
                   'reported_total_cost': total_cost,
                   'cost_per_correct_allocation': total_cost / len(correct) if total_cost is not None and correct else None,
                   'cost_note': 'Use actual provider-reported billing; free endpoint is advertised as zero-priced, but actual usage/cost is unverified.'}
        result = {'manifest_sha256': args.approved_sha256, 'calls': calls, 'validations': validations, 'metrics': metrics,
                  'missing_request_hashes': sorted(set(selected_by_hash) - {c['request_sha256'] for c in calls}),
                  'ledger_changes_after_import': db.total_changes - writes,
                  'note': 'Compare against fixture truth only after all model responses and validation; independent evaluation remains outstanding.'}
        RESULT.write_text(json.dumps(result, indent=2, ensure_ascii=False, default=str), encoding='utf-8')
        print(json.dumps({'calls': len(calls), 'result': str(RESULT)}, indent=2))
    db.close()


if __name__ == '__main__':
    main()
