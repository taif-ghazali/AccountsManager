import json
from unittest.mock import patch
from ai_allocation import build_context, evidence_is_grounded, run
from test_ai_allocation import AIAllocationTests


class EvidenceTests(AIAllocationTests):
    def records_for_evidence(self):
        batches = self.datasets([('INV-2401', 'Acme', 120, '2026-01-01', 'INR')],
            [('T1', 'Acme', 'NEFT/ACME/INV-2401/ADV1', 40, '2026-01-02', 'INR'),
             ('T2', 'Acme', 'NEFT/ACME/INV-2401/PART2', 35, '2026-01-03', 'INR'),
             ('T3', 'Acme', 'NEFT/ACME/INV-2401/FINAL', 45, '2026-01-04', 'INR')])
        context = build_context(self.db, *batches, 30, 180)
        return batches, context['invoices'][0], context['transactions']

    def proposal(self, invoice, bank, evidence):
        return {'invoice_record_id': invoice['record_id'], 'bank_record_id': bank['record_id'],
                'reference': 'INV-2401', 'amount': bank['normalized']['signed_amount'],
                'relationship_type': 'partial', 'evidence': evidence, 'explanation': 'Referenced payment',
                'confidence': 'high', 'inconsistencies': [], 'recommendation': 'automatic'}

    def test_labeled_source_values_match_normalized_whitespace_and_case(self):
        _, invoice, banks = self.records_for_evidence()
        p = self.proposal(invoice, banks[0], ['invoice_number: inv-2401, counterparty:  ACME, invoice_amount: 120',
                                               'narration:  neft/acme/inv-2401/adv1, signed_amount: 40.0'])
        self.assertTrue(evidence_is_grounded(p, invoice, banks[0]))
        self.assertTrue(evidence_is_grounded(self.proposal(invoice, banks[0], ['NEFT/ACME/INV-2401/ADV1']), invoice, banks[0]))

    def test_fabricated_and_wrong_transaction_evidence_fails(self):
        _, invoice, banks = self.records_for_evidence()
        for evidence in (['invoice_number: INV-2401', 'narration: NEFT/ACME/INV-2401/PART2'],
                         ['invoice_number: INV-2401', 'narration: NEFT/ACME/INV-2401/ADV1', 'signed_amount: 999'],
                         ['invoice_number: INV-2401', 'narration: NEFT/ACME/INV-2401/ADV1', 'transaction_id: T2'],
                         ['invoice_number: INV-2401', 'narration: NEFT/ACME/INV-2401/ADV1', 'fabricated: yes']):
            with self.subTest(evidence=evidence):
                self.assertFalse(evidence_is_grounded(self.proposal(invoice, banks[0], evidence), invoice, banks[0]))

    def test_sequence_reprocesses_only_old_evidence_reviews(self):
        batches, invoice, banks = self.records_for_evidence()
        proposals = []
        for bank in banks:
            narration = bank['normalized']['narration']
            p = self.proposal(invoice, bank, ['invoice_number: INV-2401, counterparty: Acme, invoice_amount: 120.00',
                                              f'narration: {narration}, signed_amount: {bank["normalized"]["signed_amount"]}'])
            proposals.append(p)
            self.db.execute('INSERT INTO allocation_review VALUES (?,?,?,?,?,?,?,?,?)',
                ('review-' + bank['record_id'], *batches, invoice['record_id'], bank['record_id'], bank['record_id'],
                 p['amount'], json.dumps(['AI evidence could not be verified in the source records', 'AI evidence: old']), 'pending'))
        self.db.commit()
        with patch('ai_allocation.model_proposals', return_value=(proposals, {'model': 'test', 'response_id': 'r'})):
            result = run(self.db, *batches)
        self.assertEqual(len(result['executed']), 3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM allocation_review WHERE status='pending'").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM allocation_review WHERE status='superseded'").fetchone()[0], 3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM allocation WHERE state='confirmed'").fetchone()[0], 3)

    def test_non_evidence_review_is_not_superseded(self):
        batches, invoice, banks = self.records_for_evidence()
        bank = banks[0]
        p = self.proposal(invoice, bank, ['invoice_number: INV-2401', 'narration: NEFT/ACME/INV-2401/ADV1'])
        self.db.execute('INSERT INTO allocation_review VALUES (?,?,?,?,?,?,?,?,?)',
            ('review', *batches, invoice['record_id'], bank['record_id'], 'ref', '40',
             json.dumps(['Counterparty mismatch']), 'pending'))
        self.db.commit()
        with patch('ai_allocation.model_proposals', return_value=([p], {'model': 'test', 'response_id': 'r'})):
            result = run(self.db, *batches)
        self.assertEqual(len(result['review']), 1)
        self.assertEqual(self.db.execute("SELECT status FROM allocation_review WHERE id='review'").fetchone()[0], 'pending')
