"""Customer-facing formatting and visual presentation helpers without changing persisted values."""
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
import html
import streamlit as st
from record_schema import MONEY_FIELDS


THEME_CSS = """
<style>
/* Core layout & typography */
.block-container {
    padding-top: 1.75rem !important;
    padding-bottom: 3rem !important;
    max-width: 1280px !important;
}
h1, h2, h3, h4 {
    color: #0F172A !important;
    letter-spacing: -0.015em !important;
    font-weight: 600 !important;
}
/* Tabular numerals for financial figures */
[data-testid="stMetricValue"],
[data-testid="stDataFrame"],
.ll-tabular {
    font-variant-numeric: tabular-nums;
}
/* Subtle metric card styling */
[data-testid="stMetric"] {
    background-color: #F8FAFC;
    border: 1px solid #E2E8F0;
    border-radius: 8px;
    padding: 0.85rem 1rem;
}
[data-testid="stMetricLabel"] {
    color: #475569 !important;
    font-size: 0.8rem !important;
    font-weight: 500 !important;
}
[data-testid="stMetricValue"] {
    color: #0F172A !important;
    font-size: 1.45rem !important;
    font-weight: 600 !important;
}
/* Expanders & containers */
[data-testid="stExpander"] {
    border: 1px solid #E2E8F0 !important;
    border-radius: 8px !important;
    background-color: #FFFFFF !important;
}
[data-testid="stSidebar"] {
    background-color: #F8FAFC !important;
    border-right: 1px solid #E2E8F0 !important;
}
/* Brand & header blocks */
.ll-page-header {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 1rem;
    padding-bottom: 0.9rem;
    margin-bottom: 1.25rem;
    border-bottom: 1px solid #E2E8F0;
}
.ll-page-title {
    font-size: 1.55rem;
    font-weight: 650;
    color: #0F172A;
    margin: 0;
    line-height: 1.25;
}
.ll-page-subtitle {
    font-size: 0.88rem;
    color: #475569;
    margin: 0.25rem 0 0 0;
}
.ll-section-label {
    font-size: 0.73rem;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: #64748B;
    margin-bottom: 0.35rem;
}
/* Status pills */
.ll-badge {
    display: inline-flex;
    align-items: center;
    gap: 0.35rem;
    padding: 0.22rem 0.65rem;
    border-radius: 999px;
    font-size: 0.76rem;
    font-weight: 600;
    white-space: nowrap;
    border: 1px solid transparent;
}
.ll-badge-ok {
    background: #ECFDF5;
    color: #065F46;
    border-color: #A7F3D0;
}
.ll-badge-warn {
    background: #FFFBEB;
    color: #92400E;
    border-color: #FDE68A;
}
.ll-badge-err {
    background: #FEF2F2;
    color: #991B1B;
    border-color: #FECACA;
}
.ll-badge-neutral {
    background: #F1F5F9;
    color: #334155;
    border-color: #CBD5E1;
}
/* KPI Grid (HTML-only so AppTest st.metric assertions stay intact) */
.ll-kpi-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 0.85rem;
    margin: 0.5rem 0 1.15rem 0;
}
@media (max-width: 900px) {
    .ll-kpi-grid {
        grid-template-columns: repeat(2, minmax(0, 1fr));
    }
}
.ll-kpi-card {
    background: #F8FAFC;
    border: 1px solid #E2E8F0;
    border-radius: 8px;
    padding: 0.9rem 1.05rem;
}
.ll-kpi-title {
    font-size: 0.76rem;
    font-weight: 600;
    color: #64748B;
    text-transform: uppercase;
    letter-spacing: 0.04em;
}
.ll-kpi-value {
    font-size: 1.35rem;
    font-weight: 650;
    color: #0F172A;
    margin-top: 0.25rem;
    font-variant-numeric: tabular-nums;
}
.ll-kpi-sub {
    font-size: 0.78rem;
    color: #475569;
    margin-top: 0.25rem;
    font-variant-numeric: tabular-nums;
}
.ll-progress-track {
    width: 100%;
    height: 6px;
    background: #E2E8F0;
    border-radius: 999px;
    overflow: hidden;
    margin-top: 0.45rem;
}
.ll-progress-fill {
    height: 100%;
    background: #1E40AF;
    border-radius: 999px;
}
/* Header chips */
.ll-chip-row {
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
    margin: 0.35rem 0 0.75rem 0;
}
.ll-chip {
    background: #F1F5F9;
    border: 1px solid #CBD5E1;
    color: #1E293B;
    border-radius: 6px;
    padding: 0.18rem 0.55rem;
    font-size: 0.78rem;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
/* Sidebar brand & summary */
.ll-sidebar-brand {
    padding-bottom: 0.75rem;
    margin-bottom: 0.75rem;
    border-bottom: 1px solid #E2E8F0;
}
.ll-sidebar-title {
    font-size: 1.15rem;
    font-weight: 700;
    color: #0F172A;
    letter-spacing: -0.02em;
    margin: 0;
}
.ll-sidebar-sub {
    font-size: 0.78rem;
    color: #64748B;
    margin: 0.15rem 0 0 0;
}
.ll-sidebar-card {
    background: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 8px;
    padding: 0.75rem 0.85rem;
    margin-top: 0.85rem;
    font-size: 0.8rem;
    color: #334155;
}
.ll-sidebar-row {
    display: flex;
    justify-content: space-between;
    padding: 0.22rem 0;
    border-bottom: 1px solid #F1F5F9;
    font-variant-numeric: tabular-nums;
}
.ll-sidebar-row:last-child {
    border-bottom: none;
}
</style>
"""


def apply_theme():
    st.markdown(THEME_CSS, unsafe_allow_html=True)


def render_page_header(title, subtitle, badge_text=None, badge_tone='neutral'):
    badge_html = ''
    if badge_text:
        tone = badge_tone if badge_tone in ('ok', 'warn', 'err', 'neutral') else 'neutral'
        badge_html = f'<span class="ll-badge ll-badge-{tone}">{html.escape(badge_text)}</span>'
    st.markdown(
        f"""<div class="ll-page-header">
            <div>
                <h1 class="ll-page-title">{html.escape(title)}</h1>
                <p class="ll-page-subtitle">{html.escape(subtitle)}</p>
            </div>
            {badge_html}
        </div>""",
        unsafe_allow_html=True,
    )


def render_sidebar_summary(db, provider, model, has_key):
    counts = {'invoice': 0, 'bank': 0}
    for row in db.execute("SELECT kind, count(*) AS c FROM batch WHERE workspace_id='local' GROUP BY kind"):
        if row['kind'] in counts:
            counts[row['kind']] = row['c']
    active_allocs = db.execute(
        "SELECT count(*) FROM allocation WHERE workspace_id='local' AND state='confirmed'"
    ).fetchone()[0]
    pending_reviews = db.execute(
        "SELECT count(*) FROM allocation_review WHERE status='pending'"
    ).fetchone()[0]
    ai_status = f'{provider} ({model.split("/")[-1]})' if has_key else 'Offline deterministic'
    st.sidebar.markdown(
        f"""<div class="ll-sidebar-card">
            <div class="ll-section-label">Workspace Ledger</div>
            <div class="ll-sidebar-row"><span>Invoice registers</span><strong>{counts['invoice']}</strong></div>
            <div class="ll-sidebar-row"><span>Bank statements</span><strong>{counts['bank']}</strong></div>
            <div class="ll-sidebar-row"><span>Active allocations</span><strong>{active_allocs}</strong></div>
            <div class="ll-sidebar-row"><span>Pending reviews</span><strong>{pending_reviews}</strong></div>
            <div class="ll-sidebar-row"><span>Routing mode</span><strong>{html.escape(ai_status)}</strong></div>
        </div>""",
        unsafe_allow_html=True,
    )


def render_header_chips(values):
    chips = []
    for idx, val in enumerate(values, 1):
        label = str(val).strip() if val is not None and str(val).strip() else 'Unnamed'
        chips.append(f'<span class="ll-chip">{idx}: {html.escape(label)}</span>')
    if chips:
        st.markdown('<div class="ll-chip-row">' + ''.join(chips) + '</div>', unsafe_allow_html=True)


def _format_currency_totals(totals_by_ccy):
    if not totals_by_ccy:
        return '0.00'
    parts = [f"{ccy} {amount:,.2f}" for ccy, amount in sorted(totals_by_ccy.items())]
    return ' · '.join(parts)


def render_reconciliation_kpis(invoice_items, bank_items, stored_count, pending_reviews):
    total_inv = len(invoice_items)
    settled_inv = sum(1 for i in invoice_items if i['settlement_status'] == 'settled')
    partial_inv = sum(1 for i in invoice_items if i['settlement_status'] == 'partially settled')
    unsettled_inv = sum(1 for i in invoice_items if i['settlement_status'] == 'unsettled')

    allocated_by_ccy = defaultdict(Decimal)
    remaining_by_ccy = defaultdict(Decimal)
    original_by_ccy = defaultdict(Decimal)
    for item in invoice_items:
        if item['valid'] and item['currency']:
            ccy = item['currency']
            allocated_by_ccy[ccy] += item['allocated']
            remaining_by_ccy[ccy] += item['remaining']
            original_by_ccy[ccy] += item['original']

    total_orig = sum(original_by_ccy.values(), Decimal(0))
    total_alloc = sum(allocated_by_ccy.values(), Decimal(0))
    pct = int(round((total_alloc / total_orig) * 100)) if total_orig > 0 else 0

    unallocated_banks = sum(1 for b in bank_items if b['valid'] and b['remaining'] > 0)

    st.markdown(
        f"""<div class="ll-kpi-grid">
            <div class="ll-kpi-card">
                <div class="ll-kpi-title">Invoice Settlement</div>
                <div class="ll-kpi-value">{settled_inv} / {total_inv} settled</div>
                <div class="ll-kpi-sub">{partial_inv} partial · {unsettled_inv} unsettled</div>
                <div class="ll-progress-track"><div class="ll-progress-fill" style="width: {min(100, max(0, pct))}%;"></div></div>
            </div>
            <div class="ll-kpi-card">
                <div class="ll-kpi-title">Reconciled Value ({pct}%)</div>
                <div class="ll-kpi-value">{html.escape(_format_currency_totals(allocated_by_ccy))}</div>
                <div class="ll-kpi-sub">Open balance: {html.escape(_format_currency_totals(remaining_by_ccy))}</div>
            </div>
            <div class="ll-kpi-card">
                <div class="ll-kpi-title">Confirmed Allocations</div>
                <div class="ll-kpi-value">{stored_count}</div>
                <div class="ll-kpi-sub">{unallocated_banks} bank txns with open balance</div>
            </div>
            <div class="ll-kpi-card">
                <div class="ll-kpi-title">Exceptions Queue</div>
                <div class="ll-kpi-value">{pending_reviews}</div>
                <div class="ll-kpi-sub">{'Requires human review' if pending_reviews else 'No pending exceptions'}</div>
            </div>
        </div>""",
        unsafe_allow_html=True,
    )


def field_label(field):
    return field.replace('_', ' ').title().replace(' Id', ' ID')


def mapping_review(mapping, analysis):
    rows = []
    for field, column in mapping.items():
        detected = analysis.get('mapping', {}).get(field) == column
        confidence = analysis.get('field_confidence', {}).get(field)
        issues = [issue['message'] for issue in analysis.get('issues', [])
                  if issue['field'] == field and issue['severity'] != 'informational']
        reason = ' '.join(issues) or analysis.get('notes', {}).get(field, '')
        if not detected:
            review = 'User selected'
        elif issues or confidence == 'low':
            review = 'Needs review'
        elif confidence == 'medium':
            review = 'Suggested'
        elif analysis.get('mapping_origins', {}).get(field) == 'ai' or (analysis.get('model') and field not in analysis.get('mapping_origins', {})):
            review = 'AI suggested'
        else:
            review = 'Automatically resolved'
        origin = analysis.get('mapping_origins', {}).get(field)
        source = ('User selected' if not detected else
                  'AI suggested' if origin == 'ai' or (origin is None and analysis.get('model')) else 'Deterministic')
        rows.append({'LedgerLens field': field_label(field), 'Excel column': column,
                     'Source': source, 'Review': review,
                     'Details': reason if detected else 'Mapping changed by user'})
    return rows


def display_value(field, value):
    if value is None:
        return ''
    if field in MONEY_FIELDS:
        try:
            return format(Decimal(value), ',f')
        except (InvalidOperation, ValueError):
            return str(value)
    if field.endswith('_date'):
        try:
            return date.fromisoformat(value).strftime('%d %b %Y')
        except (ValueError, TypeError):
            return str(value)
    return str(value)


def validation_message(diagnostic):
    field = diagnostic.get('field', 'record')
    label = field_label(field)
    message = diagnostic.get('message', 'Review this value.')
    if diagnostic.get('code') in ('balance_mismatch', 'narration_direction'):
        return f'{label} · {message} Review the original statement and transaction details.'
    if field in MONEY_FIELDS:
        action = 'Check the amount and its currency. Correct the field below when it requires attention.'
        impact = 'A valid amount is needed for reliable financial totals.'
    elif field.endswith('_date'):
        action = 'Check the date and enter an unambiguous value when correction is needed.'
        impact = 'The date affects when this record is recognized.'
    elif field == 'currency':
        action = 'Check the currency and correct the field when needed.'
        impact = 'Amounts need a known currency.'
    elif field == 'direction':
        action = 'Choose receivable or payable in the import settings.'
        impact = 'Direction identifies which party owes the money.'
    else:
        action = 'Review the source row and selected columns.'
        impact = 'This information affects how the record is interpreted.'
    if diagnostic.get('severity') == 'informational':
        return f'{label} · {message}'
    return f'{label} · {message} {impact} {action}'
