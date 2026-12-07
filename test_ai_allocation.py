import json
import tempfile
import unittest
from unittest.mock import patch
from decimal import Decimal
from pathlib import Path

from ai_allocation import run, build_context, request_payload
from allocation_intelligence import decide, withdraw_rejection
from matching import deallocate, confirm_allocation
from ledger import import_excel, correct_bank_record, connect
from allocation_balances import balances
from test_allocation_intelligence import AllocationIntelligenceTests


class AIAllocationTests(AllocationIntelligenceTests):
    # Inherit only the fixture helpers, not the previous deterministic tests.
    test_partial_group_excess_and_rerun_after_reversal = None
    test_consolidated_payment_and_ambiguous_split = None
    test_exceptions_and_user_decisions = None

    def test_unreferenced_model_proposal_requires_review_and_repeat_is_idempotent(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'October settlement', 40, '2026-01-02', 'INR')])
        inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        proposal = {'invoice_record_id': inv, 'bank_record_id': bank, 'reference': 'INV-2401', 'amount': '40',
                    'relationship_type': 'partial settlement', 'evidence': ['October settlement', 'Acme'],
                    'explanation': 'The payment describes a settlement for Acme.', 'confidence': 'high',
                    'inconsistencies': [], 'recommendation': 'automatic'}
        with patch('ai_allocation.model_proposals', return_value=([proposal], {'model': 'test', 'response_id': 'r'})):
            outcome = run(self.db, *batches)
            self.assertFalse(outcome['executed'])
            self.assertEqual(len(outcome['review']), 1)
            self.assertFalse(run(self.db, *batches)['executed'])
        self.assertEqual(balances(self.db, batches[0])[0]['remaining'], Decimal('100'))
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation_review').fetchone()[0], 1)
        outcomes = json.loads(self.db.execute('SELECT outcomes_json FROM ai_allocation_run WHERE id=?', (outcome['run_id'],)).fetchone()[0])
        self.assertTrue(any(item.get('decision') == 'HUMAN_REVIEW' for item in outcomes))

    def test_invalid_model_response_and_failure_write_nothing(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-2401', 40, '2026-01-02', 'INR')])
        with patch('ai_allocation.model_proposals', return_value=([{'invoice_record_id': 'invented', 'bank_record_id': 'invented'}], {'model': 'test', 'response_id': 'r'})):
            self.assertEqual(len(run(self.db, *batches)['rejected']), 1)
        with patch('ai_allocation.model_proposals', side_effect=ValueError('AI unavailable')):
            with self.assertRaisesRegex(ValueError, 'unavailable'):
                run(self.db, *batches)
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 0)

    def test_conflicting_counterparty_goes_to_review(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Other', 'INV-2401', 40, '2026-01-02', 'INR')])
        inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        proposal = {'invoice_record_id': inv, 'bank_record_id': bank, 'reference': 'INV-2401', 'amount': '40',
                    'relationship_type': 'partial', 'evidence': ['INV-2401'], 'explanation': 'Reference identifies invoice.',
                    'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}
        with patch('ai_allocation.model_proposals', return_value=([proposal], {'model': 'test', 'response_id': 'r'})):
            outcome = run(self.db, *batches)
        self.assertEqual(len(outcome['review']), 1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 0)

    def test_invented_partial_amount_requires_review(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-2401', 40, '2026-01-02', 'INR')])
        inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        proposal = {'invoice_record_id': inv, 'bank_record_id': bank, 'reference': 'INV-2401', 'amount': '10',
                    'relationship_type': 'partial', 'evidence': ['INV-2401'], 'explanation': 'Reference',
                    'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}
        with patch('ai_allocation.model_proposals', return_value=([proposal], {'model':'test', 'response_id':'r'})):
            result = run(self.db, *batches)
        self.assertFalse(result['executed'])
        self.assertEqual(len(result['review']), 1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM allocation').fetchone()[0], 0)

    def test_descriptive_evidence_and_excess_credit(self):
        batches = self.datasets([('INV-2401', 'Acme', 20, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'NEFT/INV-2401/FINAL', 30, '2026-01-02', 'INR')])
        inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        proposal = {'invoice_record_id': inv, 'bank_record_id': bank, 'reference': 'INV-2401', 'amount': '30',
                    'relationship_type': 'final payment', 'evidence': ['Invoice INV-2401 for Acme; payment T1: NEFT/INV-2401/FINAL'],
                    'explanation': 'The payment identifies the invoice.', 'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}
        with patch('ai_allocation.model_proposals', return_value=([proposal], {'model': 'test', 'response_id': 'r'})):
            self.assertEqual(len(run(self.db, *batches)['executed']), 1)
        self.assertEqual(balances(self.db, batches[0])[0]['settlement_status'], 'settled')
        self.assertEqual(balances(self.db, batches[1])[0]['remaining'], Decimal('10'))

    def test_descriptive_evidence_without_transaction_citation_requires_review(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'NEFT/INV-2401/ADV1', 40, '2026-01-02', 'INR')])
        inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        proposal = {'invoice_record_id': inv, 'bank_record_id': bank, 'reference': 'INV-2401', 'amount': '40',
                    'relationship_type': 'advance', 'evidence': ['Invoice INV-2401 with a payment'],
                    'explanation': 'Advance payment.', 'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}
        with patch('ai_allocation.model_proposals', return_value=([proposal], {'model': 'test', 'response_id': 'r'})):
            self.assertEqual(len(run(self.db, *batches)['review']), 1)
        self.assertEqual(balances(self.db, batches[0])[0]['settlement_status'], 'unsettled')

    def test_review_approval_reversal_and_reprocessing(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-2401 ADV1', 40, '2026-01-02', 'INR')])
        inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        p = {'invoice_record_id': inv, 'bank_record_id': bank, 'reference': 'INV-2401', 'amount': '40',
             'relationship_type': 'advance', 'evidence': ['INV-2401 ADV1', 'Acme'], 'explanation': 'Advance for Acme.',
             'confidence': 'medium', 'inconsistencies': [], 'recommendation': 'review'}
        meta = {'model': 'test', 'response_id': 'r', 'raw_response': {'choices': []}}
        with patch('ai_allocation.model_proposals', return_value=([p], meta)):
            self.assertEqual(len(run(self.db, *batches)['review']), 1)
        review = self.db.execute('SELECT id FROM allocation_review').fetchone()[0]
        decide(self.db, review, 'approved', '40')
        previous = self.db.execute('SELECT id FROM allocation').fetchone()[0]
        deallocate(self.db, previous, inv)
        p.update(confidence='high', recommendation='automatic')
        with patch('ai_allocation.model_proposals', return_value=([p], meta)):
            self.assertEqual(len(run(self.db, *batches)['executed']), 1)
            self.assertEqual(len(run(self.db, *batches)['executed']), 0)
        self.assertEqual([r[0] for r in self.db.execute('SELECT state FROM allocation ORDER BY rowid')], ['reversed', 'confirmed'])
        last = self.db.execute('SELECT * FROM ai_allocation_run ORDER BY rowid DESC LIMIT 1').fetchone()
        self.assertEqual(json.loads(last['outcomes_json'])[0]['reason'], 'Active allocation already exists')
        self.assertEqual(json.loads(last['response_json']), meta['raw_response'])
        self.assertEqual(last['status'], 'completed')

    def test_failed_and_empty_runs_record_diagnostics(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-2401', 40, '2026-01-02', 'INR')])
        with patch('ai_allocation.model_proposals', return_value=([], {'model': 'test', 'response_id': 'r', 'raw_response': {'choices': []}})):
            run(self.db, *batches)
        with patch('ai_allocation.model_proposals', side_effect=ValueError('provider failed')):
            with self.assertRaises(ValueError):
                run(self.db, *batches)
        rows = self.db.execute('SELECT * FROM ai_allocation_run ORDER BY rowid').fetchall()
        self.assertEqual([r['status'] for r in rows], ['completed', 'failed'])
        self.assertEqual(json.loads(rows[0]['proposals_json']), [])
        self.assertIn('messages', json.loads(rows[0]['request_json']))
        self.assertEqual(rows[1]['error'], 'provider failed')

    def test_malformed_provider_response_is_saved(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-2401', 40, '2026-01-02', 'INR')])
        body = {'choices': [{'finish_reason': 'stop', 'message': {'content': 'not json'}}]}
        with patch('ai_allocation.ai_config', return_value=('openrouter', 'example', 'model')), \
             patch('ai_allocation.request_completion', return_value=body):
            with self.assertRaises(ValueError):
                run(self.db, *batches)
        row = self.db.execute('SELECT * FROM ai_allocation_run').fetchone()
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(json.loads(row['response_json']), body)

    def test_reimport_with_different_analysis_reuses_existing_batch(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-2401', 40, '2026-01-02', 'INR')])
        row = self.db.execute('SELECT * FROM batch WHERE id=?', (batches[0],)).fetchone()
        config = json.loads(row['configuration'])
        again = import_excel(self.db, row['original'], row['filename'], row['sheet'], config['header_row'],
                             config['mapping'], 'invoice', config['currency'], config['direction'], analysis={'new': 'analysis'})
        self.assertEqual(again, batches[0])
        self.assertEqual(self.db.execute('SELECT count(*) FROM record WHERE batch_id=?', (batches[0],)).fetchone()[0], 1)

    def test_correction_supersedes_rejected_review_and_allows_new_review(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Other', 'INV-2401', 40, '2026-01-02', 'INR')])
        inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        p = {'invoice_record_id': inv, 'bank_record_id': bank, 'reference': 'INV-2401', 'amount': '40',
             'relationship_type': 'partial', 'evidence': ['INV-2401'], 'explanation': 'Reference.',
             'confidence': 'medium', 'inconsistencies': [], 'recommendation': 'review'}
        with patch('ai_allocation.model_proposals', return_value=([p], {'model': 'test', 'response_id': 'r'})):
            run(self.db, *batches)
            decide(self.db, self.db.execute('SELECT id FROM allocation_review').fetchone()[0], 'rejected')
            correct_bank_record(self.db, bank, {'payer_name': 'Acme'})
            self.assertEqual(len(run(self.db, *batches)['review']), 1)
        statuses = [row[0] for row in self.db.execute('SELECT status FROM allocation_review ORDER BY rowid')]
        self.assertEqual(statuses, ['superseded', 'pending'])

    def test_deallocate_restores_balance_and_ai_can_reconsider(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-2401 ADV', 40, '2026-01-02', 'INR')])
        inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        allocation = confirm_allocation(self.db, inv, bank, '25')
        context = build_context(self.db, *batches, 30, 180)
        request = json.loads(request_payload(context, 'test')['messages'][1]['content'])
        self.assertEqual(len(request['active_allocations']), 1)
        self.assertEqual(balances(self.db, batches[0])[0]['remaining'], Decimal('75'))
        deallocate(self.db, allocation, inv)
        self.assertEqual(balances(self.db, batches[0])[0]['remaining'], Decimal('100'))
        self.assertEqual(balances(self.db, batches[1])[0]['remaining'], Decimal('40'))
        context = build_context(self.db, *batches, 30, 180)
        request = json.loads(request_payload(context, 'test')['messages'][1]['content'])
        self.assertEqual(request['active_allocations'], [])
        self.assertEqual(request['prior_decisions'], [])
        p = {'invoice_record_id': inv, 'bank_record_id': bank, 'reference': 'INV-2401', 'amount': '40',
             'relationship_type': 'advance', 'evidence': ['INV-2401 ADV'], 'explanation': 'Payment for invoice.',
             'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}
        with patch('ai_allocation.model_proposals', return_value=([p], {'model': 'test', 'response_id': 'r'})):
            self.assertEqual(len(run(self.db, *batches)['executed']), 1)
            self.assertFalse(run(self.db, *batches)['executed'])

    def test_withdraw_explicit_rejections_for_pair_and_preserve_audit(self):
        batches = self.datasets([('INV-2401', 'Acme', 100, '2026-01-01', 'INR')],
                                [('T1', 'Acme', 'INV-2401', 40, '2026-01-02', 'INR')])
        inv, bank = [self.db.execute('SELECT id FROM record WHERE batch_id=?', (batch,)).fetchone()[0] for batch in batches]
        for suffix in ('one', 'two'):
            self.db.execute('INSERT INTO allocation_review VALUES (?,?,?,?,?,?,?,?,?)',
                (suffix, *batches, inv, bank, suffix, '40', '[]', 'pending'))
        self.db.commit()
        decide(self.db, 'one', 'rejected')
        decide(self.db, 'two', 'rejected')
        request = json.loads(request_payload(build_context(self.db, *batches, 30, 180), 'test')['messages'][1]['content'])
        self.assertEqual(len(request['prior_decisions']), 1)
        self.assertEqual(request['prior_decisions'][0]['status'], 'rejected')
        proposal = {'invoice_record_id': inv, 'bank_record_id': bank, 'reference': 'INV-2401', 'amount': '40',
                    'relationship_type': 'partial', 'evidence': ['INV-2401'], 'explanation': 'Referenced invoice.',
                    'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}
        with patch('ai_allocation.model_proposals', return_value=([proposal], {'model': 'test', 'response_id': 'r'})):
            self.assertFalse(run(self.db, *batches)['executed'])
        self.assertEqual(withdraw_rejection(self.db, 'one'), 2)
        request = json.loads(request_payload(build_context(self.db, *batches, 30, 180), 'test')['messages'][1]['content'])
        self.assertEqual(request['prior_decisions'], [])
        self.assertEqual([x[0] for x in self.db.execute('SELECT status FROM allocation_review')], ['withdrawn', 'withdrawn'])
        with patch('ai_allocation.model_proposals', return_value=([proposal], {'model': 'test', 'response_id': 'r'})):
            self.assertEqual(len(run(self.db, *batches)['executed']), 1)
        audit = [json.loads(x[0]) for x in self.db.execute('SELECT event FROM audit WHERE json_valid(event)')]
        self.assertTrue(any(x.get('event') == 'Allocation review rejected' for x in audit if isinstance(x, dict)))
        self.assertTrue(any(x.get('event') == 'Allocation rejection withdrawn' for x in audit if isinstance(x, dict)))

    def test_reopened_database_reports_reversed_state(self):
        with tempfile.TemporaryDirectory() as directory:
            db = connect(Path(directory) / 'ledger.sqlite')
            invoice = import_excel(db, b'ID,Amount,Date\nINV-1,100,2026-01-01\n', 'i.csv', 'CSV', 1,
                {'invoice_number': '1: ID', 'invoice_amount': '2: Amount', 'invoice_date': '3: Date'}, 'invoice', 'INR', 'receivable')
            bank = import_excel(db, b'ID,Amount,Date\nT1,40,2026-01-02\n', 'b.csv', 'CSV', 1,
                {'transaction_id': '1: ID', 'signed_amount': '2: Amount', 'transaction_date': '3: Date'}, 'bank', 'INR', None)
            invoice_id = db.execute('SELECT id FROM record WHERE batch_id=?', (invoice,)).fetchone()[0]
            bank_id = db.execute('SELECT id FROM record WHERE batch_id=?', (bank,)).fetchone()[0]
            allocation = confirm_allocation(db, invoice_id, bank_id, '25')
            deallocate(db, allocation, bank_id)
            db.close()
            db = connect(Path(directory) / 'ledger.sqlite')
            try:
                request = json.loads(request_payload(build_context(db, invoice, bank, 30, 180), 'test')['messages'][1]['content'])
                self.assertEqual(request['active_allocations'], [])
                self.assertEqual(request['prior_decisions'], [])
                self.assertEqual(request['invoices'][0]['remaining'], '100.00')
                self.assertEqual(request['transactions'][0]['remaining'], '40.00')
            finally:
                db.close()


if __name__ == '__main__':
    unittest.main()
