"""Diagnostic partition planning only; output is never used to send or commit."""
import json

from ai_allocation import request_payload
from knowledge_graph import _project, read_snapshot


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
        for edge in graph['edges']:
            if edge['source'] in ids and edge.get('target'):
                union(edge['source'], edge['target'])
        # Repeated source transaction identifiers can conflict even when the
        # relationship resolver cannot establish a duplicate relationship.
        by_transaction_id = {}
        for bank in context['transactions']:
            transaction_id = str(bank['normalized'].get('transaction_id') or '').strip().casefold()
            if transaction_id:
                if transaction_id in by_transaction_id:
                    union(bank['record_id'], by_transaction_id[transaction_id])
                    graph['edges'].append({'source': bank['record_id'], 'target': by_transaction_id[transaction_id],
                                           'type': 'shared_transaction_identifier', 'classification': 'possible_conflict',
                                           'evidence': {'transaction_id': transaction_id}})
                else:
                    by_transaction_id[transaction_id] = bank['record_id']
        members = {}
        for rid in ids:
            members.setdefault(find(rid), set()).add(rid)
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
            reasons = [b for b in graph['blockers'] if b['record_id'] in group_ids]
            if content_chars > max_content_chars:
                reasons.append({'reason': 'Connected group exceeds content character budget; no split proposed'})
            if estimated_token_budget is not None and estimated_tokens > estimated_token_budget:
                reasons.append({'reason': 'Estimated request exceeds token budget; no split proposed'})
            dependencies = [e for e in graph['edges'] if e['source'] in group_ids or e.get('target') in group_ids]
            groups.append({'record_ids': sorted(group_ids), 'dependencies': dependencies, 'blockers': reasons,
                           'request_content_characters': content_chars, 'serialized_request_utf8_bytes': request_bytes,
                           'estimated_tokens_including_output_reserve': estimated_tokens,
                           'partition_status': 'held' if reasons else 'candidate_only'})
        return {'version': 1, 'graph': graph, 'groups': groups,
                'limitations': ['Shadow diagnostics only; no provider requests or financial writes.',
                    'Graph components do not prove financial independence; missing relationships may connect groups.',
                    'Token estimate uses serialized UTF-8 bytes plus output reserve, not a provider tokenizer.',
                    'Records outside the selected imports are not comprehensively searched for all possible dependencies.']}
