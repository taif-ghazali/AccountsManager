"""Diagnostic partition planning only; output is never used to send or commit."""
import json
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from ai_allocation import request_payload
from knowledge_graph import _project, read_snapshot
from reference_discovery import normalize


def plan_shadow(db, invoice_batch, bank_batch, *, model='shadow', lookback=30, lookahead=180,
                scope_id=None, max_content_chars=500000, estimated_token_budget=None):
    """Return conservative candidate components and request-size diagnostics.

    Component separation is not a financial independence guarantee. The token
    estimate is a UTF-8 byte count, not a tokenizer or provider limit. No group
    produced here is authorized for a provider call or allocation commit.
    """
    if type(max_content_chars) is not int or max_content_chars <= 0:
        raise ValueError('Character budget must be a positive integer.')
    if estimated_token_budget is not None and (type(estimated_token_budget) is not int or estimated_token_budget <= 0):
        raise ValueError('Token budget must be a positive integer.')
    with read_snapshot(db):
        graph, context = _project(db, invoice_batch, bank_batch, lookback, lookahead, scope_id)
        ids = {node['id'] for node in graph['nodes']}
        parent = {rid: rid for rid in ids}
        def find(x):
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x
        def union(a, b):
            a, b = find(a), find(b)
            if a != b:
                parent[max(a, b)] = min(a, b)
        decisions = []
        strong_by_bank = defaultdict(set)
        ref_by_bank = defaultdict(list)
        for edge in graph['edges']:
            if edge['type'] == 'reference_candidate':
                ref_by_bank[edge['source']].append(edge)
                if edge['category'] == 'strong':
                    strong_by_bank[edge['source']].add(edge['target'])
        blocked_records = {b['record_id'] for b in graph['blockers']}
        def decide(edge, decision, reason, *, connects=None):
            if connects is None:
                connects = decision == 'INCLUDE'
            item = {'source': edge['source'], 'target': edge.get('target'), 'type': edge['type'],
                    'category': edge['category'], 'decision': decision, 'reason': reason,
                    'connects': connects, 'edge_index': len(decisions)}
            decisions.append(item)
            if connects and item['source'] in ids and item['target'] in ids:
                union(item['source'], item['target'])
        for edge in graph['edges']:
            kind, source = edge['type'], edge['source']
            if kind == 'reference_candidate':
                exact_excerpts = {normalize(e['evidence']['excerpt']) for e in ref_by_bank[source]
                                  if e['target'] in strong_by_bank[source] and e['category'] == 'strong'}
                candidate_excerpt = normalize(edge['evidence']['excerpt'])
                independent_text = (edge['evidence']['field'] != 'transaction_id' and candidate_excerpt
                                    and candidate_excerpt not in exact_excerpts)
                if edge['category'] == 'strong':
                    decide(edge, 'INCLUDE', 'Corroborated explicit reference; preserve shared capacity')
                elif (edge['evidence']['match'] in ('fuzzy', 'inferred') and len(strong_by_bank[source]) == 1
                      and source not in blocked_records and not edge.get('independent_advice_claim')
                      and not independent_text
                      and not any(e.get('independent_advice_claim') and e['target'] not in strong_by_bank[source]
                                  for e in ref_by_bank[source])):
                    decide(edge, 'EXCLUDE', 'Incidental weak match superseded by one corroborated explicit reference')
                else:
                    explicit_claim = edge['evidence']['match'] in ('exact', 'normalized') or edge.get('independent_advice_claim')
                    decide(edge, 'HOLD', 'Explicit unverified or competing reference requires joint review' if explicit_claim
                           else 'Weak reference candidate requires boundary review', connects=bool(explicit_claim))
            elif kind == 'party_context':
                decide(edge, 'EXCLUDE', 'Identity context alone does not establish shared capacity')
            elif kind == 'allocation':
                decide(edge, 'INCLUDE' if edge['state'] in ('confirmed', 'proposed') else 'EXCLUDE',
                       'Active allocation shares capacity' if edge['state'] in ('confirmed', 'proposed') else 'Historical reversed allocation does not reserve capacity')
            elif kind == 'review':
                active = edge['scope'] == graph['scope_id'] and edge['state'] in ('pending', 'rejected')
                decide(edge, 'HOLD' if active else 'EXCLUDE', 'Current unresolved or rejected review' if active else 'Historical or resolved review', connects=active)
            else:
                confirmed = edge.get('state') == 'confirmed'
                decide(edge, 'INCLUDE' if confirmed else 'HOLD', 'Confirmed bank relationship' if confirmed else 'Unresolved bank relationship', connects=True)
        # If a payment lacks a verified reference, same-party open invoices are
        # plausible competitors. Identity alone never establishes an allocation.
        party_by_record = {e['source']: e['target'] for e in graph['edges'] if e['type'] == 'party_context'}
        invoices_by_party = defaultdict(list)
        for inv in context['invoices']:
            if party_by_record.get(inv['record_id']):
                invoices_by_party[party_by_record[inv['record_id']]].append(inv['record_id'])
        for bank in context['transactions']:
            rid = bank['record_id']
            if len(strong_by_bank[rid]) == 1 and rid not in blocked_records:
                continue
            existing = {e['target'] for e in ref_by_bank[rid]}
            for invoice_id in invoices_by_party.get(party_by_record.get(rid), []):
                if invoice_id not in existing:
                    edge = {'source': rid, 'target': invoice_id, 'type': 'possible_shared_capacity',
                            'classification': 'identity_context', 'category': 'conditional',
                            'evidence': {'reason': 'Unresolved payment and invoice share identity context'}}
                    graph['edges'].append(edge)
                    decide(edge, 'HOLD', 'Unresolved same-customer payment may compete for invoice capacity')
        # Repeated source transaction identifiers can conflict even when the
        # relationship resolver cannot establish a duplicate relationship.
        by_transaction_id = {}
        for bank in context['transactions']:
            transaction_id = str(bank['normalized'].get('transaction_id') or '').strip().casefold()
            if transaction_id:
                if transaction_id in by_transaction_id:
                    edge = {'source': bank['record_id'], 'target': by_transaction_id[transaction_id],
                                           'type': 'shared_transaction_identifier', 'classification': 'possible_conflict',
                                           'category': 'conditional', 'evidence': {'transaction_id': transaction_id}}
                    graph['edges'].append(edge)
                    decide(edge, 'HOLD', 'Repeated transaction identifier may indicate a duplicate', connects=True)
                else:
                    by_transaction_id[transaction_id] = bank['record_id']
        # Multiple payments claiming an invoice may exceed its capacity; do not
        # choose a winner or assume full payment amounts are the allocations.
        claims = defaultdict(set)
        for item in decisions:
            if item['type'] == 'reference_candidate' and item['connects']:
                claims[item['target']].add(item['source'])
        invoice_rows = {r['record_id']: r for r in context['invoices']}
        bank_rows = {r['record_id']: r for r in context['transactions']}
        shared_blockers = []
        for inv_id, bank_ids in claims.items():
            if len(bank_ids) < 2:
                continue
            try:
                capacity = Decimal(invoice_rows[inv_id]['balance']['remaining'])
                amounts = [Decimal(bank_rows[r]['balance']['remaining']) for r in bank_ids]
                if not capacity.is_finite() or any(not amount.is_finite() for amount in amounts) or sum(map(Fraction, amounts), Fraction(0)) > Fraction(capacity):
                    shared_blockers.append({'record_id': inv_id, 'reason': 'Multiple payment claims may compete for invoice capacity'})
            except (InvalidOperation, TypeError, KeyError):
                shared_blockers.append({'record_id': inv_id, 'reason': 'Shared invoice capacity cannot be established'})
        members = {}
        for rid in ids:
            members.setdefault(find(rid), set()).add(rid)
        group_by_record = {rid: root for root, group in members.items() for rid in group}
        boundary_dependencies = [d for d in decisions if d['decision'] == 'HOLD' and
                                 (d['source'] not in group_by_record or d['target'] not in group_by_record or
                                  group_by_record[d['source']] != group_by_record[d['target']])]
        groups = []
        for group_ids in sorted(members.values(), key=lambda g: sorted(g)):
            subcontext = dict(context)
            subcontext['invoices'] = [r for r in context['invoices'] if r['record_id'] in group_ids]
            subcontext['transactions'] = [r for r in context['transactions'] if r['record_id'] in group_ids]
            subcontext['previous_decisions'] = [d for d in context['previous_decisions'] if d['bank_record_id'] in group_ids]
            payload = request_payload(subcontext, model, max_content_chars=None)
            content_chars = len(payload['messages'][1]['content'])
            request_bytes = len(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
            # This deliberately coarse proxy includes output reservation; it is
            # not a claimed upper bound on provider tokenization.
            estimated_tokens = request_bytes + payload['max_completion_tokens']
            reasons = [b for b in graph['blockers'] + shared_blockers if b['record_id'] in group_ids]
            reasons += [{'record_id': d['source'], 'reason': d['reason'], 'target': d['target']}
                        for d in decisions if d['decision'] == 'HOLD' and
                        (d['source'] in group_ids or d['target'] in group_ids)]
            if content_chars > max_content_chars:
                reasons.append({'reason': 'Connected group exceeds content character budget; no split proposed'})
            if estimated_token_budget is not None and estimated_tokens > estimated_token_budget:
                reasons.append({'reason': 'Estimated request exceeds token budget; no split proposed'})
            dependencies = [d for d in decisions if d['decision'] != 'EXCLUDE' and (d['source'] in group_ids or d['target'] in group_ids)]
            groups.append({'record_ids': sorted(group_ids), 'dependencies': dependencies, 'blockers': reasons,
                           'request_content_characters': content_chars, 'serialized_request_utf8_bytes': request_bytes,
                           'estimated_tokens_including_output_reserve': estimated_tokens,
                           'partition_status': 'held' if reasons else 'candidate_only'})
        return {'version': 3, 'graph': graph, 'dependency_decisions': decisions, 'groups': groups,
                'boundary_dependencies': boundary_dependencies,
                'limitations': ['Shadow diagnostics only; no provider requests or financial writes.',
                    'Graph components do not prove financial independence; missing relationships may connect groups.',
                    'Token estimate uses serialized UTF-8 bytes plus output reserve, not a provider tokenizer.',
                    'Records outside the selected imports are not comprehensively searched for all possible dependencies.']}
