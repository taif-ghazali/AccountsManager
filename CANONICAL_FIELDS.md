# Canonical record dictionary

This contract applies to accepted rows. Rejected rows may have missing or invalid required values. Unavailable business values are JSON `null`. An explicit zero is a known amount. Empty or unavailable source cells never establish that an invoice was unpaid, paid in full, or outstanding for its full face value.

Amounts are parsed and derived with Python `Decimal` and persisted as decimal strings in SQLite JSON to retain precision. Read them as `Decimal` for arithmetic. Dates are calendar dates stored as ISO `YYYY-MM-DD` strings. Identifiers and other text are normalized strings. **Required** fields must resolve for acceptance, **recommended** fields supply reconciliation evidence, and **optional** fields supply additional context. Requirements are evaluated per row.

## Invoice

| Field | Type | Requirement | Meaning and reconciliation use |
| --- | --- | --- | --- |
| `invoice_number` | Text | Identity alternative | Issuer's invoice reference, often present in bank narration. |
| `document_type` | Text | Optional | Source document class, such as invoice or credit note. Gives amount and sign context. |
| `invoice_amount` | Decimal | Required | The source's stated invoice amount. Its tax and adjustment treatment depends on the source. |
| `gross_amount` | Decimal | Optional | A separately reported gross amount. |
| `subtotal` | Decimal | Optional | Intermediate total before applicable tax or adjustments as reported by the source. |
| `credit_adjusted_amount` | Decimal | Optional | A reported amount after applying credits. |
| `tax_amount` | Decimal | Optional | Reported tax component. |
| `discount_amount` | Decimal | Optional | Reported discount component, with source sign retained. |
| `reported_paid` | Decimal | Optional | Cumulative amount reported paid at the source's cutoff. Payment evidence requires cutoff review. |
| `reported_outstanding` | Decimal | Optional | Balance reported due at the source's cutoff. Exposure evidence requires cutoff review. |
| `invoice_date` | Date | Recommended | Issue date. Supports matching windows. |
| `due_date` | Date | Recommended | Expected payment date. Supports timing review. |
| `balance_as_of_date` | Date | Recommended when balances are reported | Cutoff for the reported paid and outstanding observations. |
| `payment_terms` | Text | Optional | Terms stated by the issuer. |
| `related_invoice` | Text | Optional | Reference to a related invoice, such as the original document linked by a credit note. |
| `place_of_supply` | Text | Optional | Place of supply explicitly stated on the invoice. |
| `shipping_address` | Text | Optional | Delivery address stated in the source. |
| `direction` | Enum | Required | `receivable` or `payable` from the workspace's perspective. Confirmed per import and carried into each invoice. |

At least one of `invoice_number`, `reference`, `counterparty`, or `external_id` is required. `invoice_amount`, `reported_paid`, and `reported_outstanding` each preserve a distinct source observation. Their relationships depend on the cutoff and accounting treatment.

`reconciliation_basis` records the selected field, source column, normalized value, method, state and rationale. A source label that explicitly identifies the payment basis can resolve competing totals. Statistical inference can automatically select gross when column meanings support it, document types are consistent, at least 20 distinct complete observations have differing totals, exclusive support is at least 90%, the lead is at least 80 percentage points, and no more than 10% match neither candidate. Weaker qualifying evidence produces a recommendation requiring confirmation. These thresholds are policy settings and the evidence is retained with each decision. A missing or invalid selected basis blocks the affected record, and its amount can be corrected inline. An unresolved basis is flagged for review. Users can confirm a basis at import or on an individual record. Paid plus outstanding is checked to a tolerance of 0.01 units against the chosen basis. In reported paid and outstanding fields, the explicit markers `NIL` and `ZERO` normalize to decimal zero and retain source provenance.

## Bank transaction

`transaction_status` is `posted`, `pending`, `reversed`, `reversal`, `cancelled`, or null when missing or unsupported. The source value is retained in field provenance. Missing, null, and blank status remains eligible subject to other checks, including for historical records; no posted status is fabricated. Unsupported explicit values require review, and pending, reversed, reversal, and cancelled statuses block allocation. A bank reversal is distinct from reversing a LedgerLens allocation.

| Field | Type | Requirement | Meaning and reconciliation use |
| --- | --- | --- | --- |
| `transaction_id` | Text | Recommended | Bank's transaction identifier. When absent, a populated bank reference other than a common missing-value marker is used, with derived provenance; the reference remains unchanged. Supports identification and duplicate review. |
| `transaction_date` | Date | Required | Transaction or booking date identified by the source. Primary matching date. |
| `value_date` | Date | Recommended | Effective date used by the bank. Alternative timing evidence. |
| `signed_amount` | Decimal | Required | Movement in the workspace's bank account. Positive means inflow, negative means outflow. Primary amount evidence. |
| `debit` | Decimal | Amount input | Nonnegative outflow amount in a split representation. |
| `credit` | Decimal | Amount input | Nonnegative inflow amount in a split representation. |
| `unsigned_amount` | Decimal | Amount input | Nonnegative magnitude paired with a recognized DR/CR transaction type. |
| `transaction_type` | Text | Required for unsigned input | Source transaction type. DR/DEBIT and CR/CREDIT set the sign when paired with unsigned amount. |
| `transaction_direction` | Enum | Derived | `inflow` or `outflow` from the sign. Zero and unavailable amounts have null direction. |
| `bank_account` | Text | Recommended | Workspace bank account identifier. Useful for distinguishing statements. |
| `bank_name` | Text | Optional | Institution serving the workspace account. |
| `running_balance` | Decimal | Optional | Statement balance after the movement. Useful for statement validation. |
| `fee_amount` | Decimal | Optional | Reported bank fee, with source sign retained. Useful when reconciling net settlements. |
| `payment_channel` | Text | Optional | Channel such as transfer or cheque. Supports interpretation of references. |

Use one amount input representation per import. A split debit/credit row permits at most one nonzero side. A blank side contributes zero to the derivation only, and its canonical debit or credit field remains null.

## Shared fields

| Field | Type | Requirement | Meaning and reconciliation use |
| --- | --- | --- | --- |
| `external_id` | Text | Invoice identity alternative, recommended for bank when present | Source system's additional record identifier. |
| `counterparty` | Text | Invoice identity alternative, recommended for bank | Other party's displayed name. Useful for entity comparison. |
| `counterparty_account` | Text | Recommended when present | Other party's account identifier. Supports entity comparison. |
| `counterparty_tax_id` | Text | Recommended when present | Other party's tax identifier. Supports entity comparison. |
| `currency` | Three-letter code | Required | Denomination for monetary values. Explicit row currency takes precedence over the import fallback. Matching must account for currency. |
| `description` | Text | Recommended | Description of the transaction, goods, or services. Can contain match references. |
| `notes` | Text | Optional | Comments recorded with the source row. |
| `payment_instructions` | Text | Optional | Instructions for making payment. May supply reference clues. |
| `reference` | Text | Invoice identity alternative, recommended for bank | General cross-reference such as a transfer reference or remittance identifier. |
| `purchase_order` | Text | Recommended when present | Purchase order identifier shared across documents. |
| `project` | Text | Optional | Source project code or label. |
| `contract` | Text | Optional | Source contract identifier or label. |
| `payer_name` | Text | Optional | Specifically identified payer, which may differ from the stated counterparty. |
| `location` | Text | Optional | General location stated in the source. |
| `branch` | Text | Optional | Branch name, identifier, or branch location stated in the source. |

## Provenance and compatibility

The batch stores the original workbook bytes and import settings. Each retained row stores its original cells under position-prefixed labels. Normalized rows carry source coordinates, field provenance, availability and diagnostics, and preserve unmapped values under `extra_fields`. Blank rows retain their original cells and SQLite row number. The workbook bytes preserve Excel-specific types, styling and formulas.

Schema version 4 adds optional context fields, currency and date evidence in batch
configuration, and Excel number formats where available in field provenance. Dates
that need a convention retain their source value and a diagnostic. The internal
JSON download includes the saved evidence and overrides. Older batch and row JSON
remains readable without a SQLite migration or backfill. A reimport using the current schema
creates a separate batch under the existing configuration-based identity.

Schema version 5 extends automatic date parsing to timestamps, two-digit years, and numeric Excel dates using the workbook epoch. Two-digit years use 00–68 for 2000–2068 and 69–99 for 1969–1999, recorded in provenance. Numeric dates require an Excel workbook date system. Full-column evidence resolves numeric day/month conventions. Unresolved ambiguity retains the original value and a diagnostic.

Schema version 6 represents monetary values with at least two fractional digits, preserving additional source precision. Existing stored imports retain their original schema version and values.

Bank schema version 12 derives a missing transaction identifier from an available reference. Existing stored imports retain their original values; reimport to apply this rule to them.


Bank transaction relationship fields `duplicate_of_transaction_id` and `reverses_transaction_id` preserve explicit source identifiers, while `remittance_advice` preserves supporting text and provenance. Relationships are resolved from persistent records within the workspace, requiring a unique identifier, matching currency and compatible bank-account context. Across batches both account identifiers must be supplied and agree; within a batch both may be absent. Exact opposite amounts and reversal status establish a reversal; duplicate amounts must match. Unresolved links, chains, self-links, and multiple reversal entries require review. Source relationship entries are never ordinary payments. An original referenced by an account-compatible reversal is held from allocation even when the link needs review. Confirmed reversal links reverse active LedgerLens allocations with retained allocation evidence and audit events; uncertain links leave existing allocations intact and flag them for review.

Remittance advice is AI context, not an authoritative distribution instruction. When an AI proposal cites it, approval requires review.
