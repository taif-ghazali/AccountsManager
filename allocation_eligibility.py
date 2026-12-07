"""Shared checks for an allocation edge; callers retain workflow-specific decisions."""
from record_schema import bank_status_allows_allocation
from bank_relationships import bank_relationship_state
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from collections import Counter
from fractions import Fraction
from customer_identity import same_customer
from matching import payment_context


def assess_edge(db, invoice, bank, amount, banks, lookback, lookahead):
    """Return review reasons and a fatal reason without mutating the ledger."""
    reasons = list(bank.get('evidence_consistency', {}).get('problems', []))
    if not invoice:
        return reasons + ['Unresolved invoice reference'], None
    i, b = invoice['normalized'], bank['normalized']
    relationships = bank.get('bank_relationships')
    if relationships is None:
        relationships = bank_relationship_state(db, bank['record_id'])
    if relationships['blockers']:
        return reasons, 'Bank transaction relationship prevents allocation or requires review'
    if not bank_status_allows_allocation(b):
        return reasons, 'Source transaction status prevents allocation or requires review'
    stated = [item['amount'] for item in bank.get('evidence_consistency', {}).get('instructions', [])
              if item['invoice_record_id'] == invoice['record_id'] and item['amount'] is not None]
    try:
        value = Decimal(str(amount))
        if not value.is_finite() or value <= 0:
            raise ValueError()
    except (ValueError, TypeError, InvalidOperation):
        return reasons, 'Invalid allocation amount'
    if any(Decimal(item) != value for item in stated):
        reasons.append('Proposal amount conflicts with the explicit payment instruction')
    discovered = bank.get('reference_candidates', [])
    explicit = {c['invoice_record_id'] for c in discovered if c['match'] in ('exact', 'normalized')}
    selected = next((c for c in discovered if c['invoice_record_id'] == invoice['record_id']), None)
    if explicit and invoice['record_id'] not in explicit:
        reasons.append('Payment references a different invoice')
    if selected and (selected['match'] in ('inferred', 'fuzzy') or selected['collision']):
        reasons.append('Invoice reference is inferred, fuzzy, or collides with another invoice')
    if bank.get('unrecognized_references'):
        reasons.append('Payment contains an unrecognized invoice reference')
    if b.get('transaction_id') and sum(candidate['normalized'].get('transaction_id') == b['transaction_id'] for candidate in banks.values()) > 1:
        reasons.append('Transaction identifier is duplicated in this import')
    if not same_customer(db, i.get('counterparty'), b.get('counterparty') or b.get('payer_name')):
        reasons.append('Counterparty missing or differs; confirm identity')
    if i.get('currency') != b.get('currency'):
        reasons.append('Currency mismatch')
    try:
        signed = Decimal(str(b.get('signed_amount')))
        if not signed.is_finite() or not signed or i.get('direction') not in ('receivable', 'payable') or (i['direction'] == 'receivable') != (signed > 0):
            raise ValueError()
    except (InvalidOperation, ValueError, TypeError):
        return reasons, 'Invalid payment amount or direction'
    try:
        anchor, txn = date.fromisoformat(i['invoice_date']), date.fromisoformat(b['transaction_date'])
        dates = [txn] + ([date.fromisoformat(b['value_date'])] if b.get('value_date') else [])
        if not any(anchor - timedelta(days=lookback) <= d <= anchor + timedelta(days=lookahead) for d in dates):
            reasons.append('Outside configured date window')
    except (ValueError, TypeError, KeyError, OverflowError):
        reasons.append('Invalid or missing date')
    if invoice.get('balance'):
        problem, _ = payment_context(i, b, Decimal(invoice['balance']['original']))
        if problem:
            reasons.append(problem)
    if not invoice['accepted'] or not bank['accepted'] or not invoice.get('balance') or not bank.get('balance') or not invoice['balance']['valid'] or not bank['balance']['valid']:
        return reasons, 'Ineligible record or invalid balance'
    return reasons, None


def plan_financial_group(entries, invoices, banks):
    """Plan amounts for a group without choosing among competing relationships.

    Returns one amount per input edge and a mapping of input indices to errors.
    A sole proposal for an invoice may leave excess as unapplied credit. Multiple
    proposals for the same invoice must fit together without ordering or FIFO.
    """
    amounts = [None] * len(entries)
    errors = {}
    seen = {}
    invoice_counts = Counter(entry['invoice_record_id'] for entry in entries)
    for index, entry in enumerate(entries):
        inv, bank = entry['invoice_record_id'], entry['bank_record_id']
        pair = (inv, bank)
        if pair in seen:
            errors[index] = errors[seen[pair]] = 'Duplicate allocation relationship'
            continue
        seen[pair] = index
        if inv not in invoices or bank not in banks:
            errors[index] = 'Allocation record is missing or ineligible'
            continue
        try:
            amount = Decimal(str(entry['amount']))
            outstanding = Decimal(invoices[inv]['balance']['remaining'])
            available = Decimal(banks[bank]['balance']['remaining'])
            if not amount.is_finite() or amount <= 0 or not outstanding.is_finite() or not available.is_finite():
                raise ValueError()
            if amount > available:
                errors[index] = f'Amount exceeds remaining payment balance for {bank}'
                continue
            effective = min(amount, outstanding) if invoice_counts[inv] == 1 else amount
            if effective <= 0:
                errors[index] = f'No remaining invoice balance for {inv}'
                continue
            amounts[index] = effective
        except (InvalidOperation, ValueError, TypeError, KeyError):
            errors[index] = 'Invalid allocation amount or balance'
    invoice_totals, bank_totals = {}, {}
    for index, entry in enumerate(entries):
        if index in errors or amounts[index] is None:
            continue
        inv, bank = entry['invoice_record_id'], entry['bank_record_id']
        invoice_totals[inv] = invoice_totals.get(inv, Fraction(0)) + Fraction(amounts[index])
        # A distribution cannot promise more than the payment even if one invoice
        # has less outstanding; that discrepancy requires a decision, not an order.
        bank_totals[bank] = bank_totals.get(bank, Fraction(0)) + Fraction(Decimal(str(entry['amount'])))
    over = {rid for rid, total in invoice_totals.items() if total > Fraction(Decimal(invoices[rid]['balance']['remaining']))}
    over.update(rid for rid, total in bank_totals.items() if total > Fraction(Decimal(banks[rid]['balance']['remaining'])))
    for index, entry in enumerate(entries):
        affected = sorted({entry['invoice_record_id'], entry['bank_record_id']} & over)
        if affected and index not in errors:
            errors[index] = f'Combined proposals exceed available balance for {affected}'
    return amounts, errors


def assess_distribution_evidence(bank, amounts):
    """Classify whether a payment has a complete, explicit distribution."""
    explicit = bank.get('explicit_distribution')
    strong = [c for c in bank.get('reference_candidates', []) if c['match'] in ('exact', 'normalized')]
    if (len(amounts) > 1 or len(strong) > 1) and not explicit:
        return ['A complete explicit distribution is required']
    if explicit and {rid: Decimal(value) for rid, value in explicit['amounts'].items()} != amounts:
        return ['Allocation group does not match the complete explicit distribution']
    return []


def automatic_approval(financial_errors, evidence_errors, approval_blockers):
    """Return independent classifications and an automatic/review decision."""
    financial_errors = list(financial_errors)
    evidence_errors = list(evidence_errors)
    approval_blockers = list(approval_blockers)
    return {'financial_eligible': not financial_errors, 'evidence_sufficient': not evidence_errors,
            'approval': 'automatic' if not (financial_errors or evidence_errors or approval_blockers) else 'review',
            'reasons': financial_errors + evidence_errors + approval_blockers}
