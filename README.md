# LedgerLens · Milestone 1

Run `python -m streamlit run app.py --server.address 127.0.0.1` from this folder.
Open http://localhost:8501. Download the sample workbook from the page and upload it.
Import the Invoices sheet as invoices and choose receivable for the sample. Import the Bank
sheet as bank transactions. Start a new session and choose an import from Import history
to inspect it, or confirm a new import to open its records immediately.

This pass implements a local SQLite database, XLSX ingestion, AI column mapping,
source inspection, validation, import history and preservation of the original workbook.
SQLite stores monetary amounts as decimal strings. Python Decimal validates amounts.
Reported paid/outstanding amounts remain reported observations pending cutoff review.
See the [canonical field dictionary](CANONICAL_FIELDS.md) for field meanings, required
values, provenance and JSON schema compatibility.
An allocation table reserves explicit invoice/payment relationships for later milestones.
Allocation confirmation and financial constraint enforcement will be implemented with matching.

The local screen uses one workspace. Workspace ownership is recorded on import batches.
Authentication and access control across multiple users remain future work.
Audit import events are append-only through database triggers.
Import batches and rows commit together. Exact retries with identical configuration reuse the batch.
Changed mappings create a new batch; detecting overlapping records across batches is future work.

Imports accept XLSX, Excel date cells and supported date text, decimal amounts, and signed
bank amounts, debit/credit columns, or amounts paired with DR/CR. Formula cells remain visible
in source data. Mapped numeric formulas require correction to values. Original workbook
bytes preserve formatting and formulas. LedgerLens fills missing currency from consistent
currency columns, monetary headers, amount text, or Excel formats. Explicit row currencies
take precedence. Conflicting evidence requires review, and a bare dollar sign alone
leaves the currency unknown.
Invoice direction is an import setting. AI interpretation of the workbook context proposes a direction that users can change.

## AI setup

Choose `AI_PROVIDER = "openrouter"` and set `OPENROUTER_API_KEY` in `.streamlit/secrets.toml` (ignored by Git) or the server environment. The default OpenRouter model is `nvidia/nemotron-3-ultra-550b-a55b`; set `OPENROUTER_MODEL` to override it. To use Groq instead, set `AI_PROVIDER = "groq"` and configure `GROQ_API_KEY` and optionally `GROQ_MODEL` (default `openai/gpt-oss-120b`). Environment variables override local settings.
Credentials and model selection are server-owned. There are no credential controls in the UI.

Import analysis first maps unambiguous recognized headers locally. When source
columns remain unused or invoice direction is unresolved, the configured model
receives a compact request with those candidate columns, representative values,
and the fixed mappings. High-confidence suggestions require source-grounded
evidence; medium-confidence suggestions require review; low-confidence or
conflicting suggestions remain unmapped. If the provider fails, the local
mappings remain available for manual review. The import screen shows the source
and review status for each mapping and reports unused source columns.

The Reconciliation Workbench enables **Experimental deterministic routing** by
 default for local testing. The checkbox can be turned off to use the AI-only
workflow. Both **Continue reconciliation** and **Start fresh reconciliation** use
the selected setting. Continue respects decisions in the current scope; Fresh
starts a separate decision-history scope while retaining active allocations and
current balances. Both modes apply the same financial and evidence checks.

For experimental routing, set `AI_PROVIDER` to `openrouter`, configure
`OPENROUTER_API_KEY`, and choose an NVIDIA Nemotron model in `OPENROUTER_MODEL`.
The workbench displays the active provider and model without displaying the key.
Deterministically resolved payments stay local; unresolved candidate records are
sent to the configured provider. The current development configuration can use
`nvidia/nemotron-3-ultra-550b-a55b:free` where available. A failed or incomplete
provider response is reported and does not commit the planned deterministic
allocations. Provider requests, responses and outcomes are stored in the local ledger.

After a run, the results show deterministic and AI routing counts, review and
unmatched counts, allocations created, and remaining balances. “AI returned no
proposal” means unresolved, not necessarily unmatched. Existing confirmed
allocations are not reversed by a fresh reconciliation.
These diagnostics contain financial data and are removed when either selected import is deleted.
Reversed allocations release their balances and can be proposed again. Active allocations remain protected against duplicates.
Within a reconciliation, explicitly rejected relationships remain excluded until the user selects
**Withdraw rejection** under **Rejected relationships**. Duplicate rejections for the same pair
in that reconciliation are withdrawn together; both decisions remain in the audit history.
The allocation request lists permitted internal invoice and bank IDs separately. Each allocation
proposal uses one ID from each list, an amount expressed as a decimal string, relationship type,
evidence, explanation, confidence, inconsistencies and recommendation; proposal and group IDs
may also be included. Legacy unmatched-invoice entries are logged separately, and invalid
proposals are isolated with their field-level reasons. Requests exceeding the supported size
are rejected rather than split across potential payment groups.
The separate existing reconciliation control remains available.
The app sends the selected sheet's headers, first five populated rows, up to three
representative later rows, available Excel cell types and formats, and deterministic
column suggestions to the configured Chat Completions provider with structured output. Users can
choose columns manually if the provider is unavailable.
Results are cached in the Streamlit session by the full workbook digest, sheet, header
row, record type, model and mapping version. Analyze again clears the cached result
and requests a new analysis. Temporary rate limits use at most three retries and
honor Retry-After within a 15-second per-delay budget.
The server reads the key from the local secrets file or environment. It is never stored in SQLite.
Returned fields and column references are validated locally. A source column can map to
one canonical field. Confidence is a model estimate for human review. Every imported
row undergoes deterministic validation.
Extra columns are available in normalized extra_fields with source labels and model meanings.
The schema also preserves the model response metadata and confirmed mapping in each batch.
Full workbook accuracy requires evaluation with real examples; sampling may miss unusual rows.

Run `python -m unittest discover -v` for synthetic unit and Streamlit app tests.
Groq calls are mocked and the tests use temporary SQLite databases. Held-out benchmark
evaluation can call `ledger.import_excel` with workbook bytes and confirmed mappings,
using a separate database via `ledger.connect(path)`.


## Iteration 2 import experience

The selected sheet is classified and mapped in one AI request using its filename,
available sheet names, header row and representative data. Supported
classifications are bank statements, sales invoices, purchase invoices and generic
invoices. Unknown documents require manual classification. The type and direction
controls provide overrides. Sales and purchase direction follows the AI's contextual
interpretation.

The default mapping table shows detected fields. The correction panel exposes
detected fields and essential missing inputs. Add mappings provides optional fields,
with business groups listed for orientation. Missing optional fields remain valid.
Missing essentials and consequential ambiguity require review. Medium-confidence
mappings are shown as suggestions. Confidence remains an uncalibrated model signal.
Model currency and date hints appear as suggestions. LedgerLens scans the full mapped
columns for evidence before automatically applying currency or date settings. Ambiguous
dates without a supported convention remain flagged unless the importer selects one.

Record details format populated amounts and dates without rounding their underlying
values. Original source retains the source cells and workbook download. Processing
details exposes the import analysis, configuration, normalized record and diagnostics.

A live synthetic bank check classified and mapped all five supplied columns in one
request, using 1,049 prompt tokens and 899 completion tokens (1,948 total). This is
one observed request. A before/after token comparison and held-out accuracy evaluation
remain pending. Model usage metadata is retained in each new analysis.

New imports use canonical record version 4. The SQLite table layout is unchanged.


## Iteration 3 import reliability

The uploader accepts XLSX and CSV. CSV recognizes comma, semicolon, tab and pipe
delimiters, UTF-8 (with or without a BOM), BOM-marked UTF-16 and Windows-1252 fallback.
Original bytes remain available for download. CSV rows use logical record numbers,
so a quoted field containing a newline belongs to one record. CSV is loaded into
memory. Encoding or delimiter ambiguity may require resaving the file as UTF-8
comma-separated CSV.

Uneven rows retain extra values under position-prefixed unnamed columns. Short rows
retain missing cells. Blank data rows remain inspectable and are excluded from
financial records. Empty files, empty selected headers and tables with no populated
data rows produce file-level errors. Select the header row explicitly for files with
preambles. Duplicate or missing individual labels remain distinguishable by position.

Invalid financial rows remain stored with diagnostics alongside accepted rows.
Import feedback reports rejected rows, blank rows and retained duplicate candidates.
Exact duplicates within a batch are flagged only when canonical values and source
cells agree. All candidates are retained. Identical retries reuse the existing batch
under the established configuration identity, which includes analysis metadata.
Overlapping files or refreshed analysis can produce separate batches.

Import writes remain atomic. Import History includes None to clear the displayed
selection. No database migration is required.


## Internal representation export

Select an import in Import History and use Download internal representation (JSON).
Export version 1 contains three sections.

- original_source contains the persisted filename, digest, byte size, selected sheet,
  header row and source cells with record identifiers and row references.
- normalized_representation contains the stored normalized JSON and validation
  diagnostics for every row, including rejected rows, blanks and duplicate warnings.
- persisted_representation contains the batch configuration, exact SQLite record
  values (including the original JSON strings), audit events and existing allocation
  references within the selected workspace.

Monetary values retain their decimal strings. Nulls and empty strings remain distinct.
The original file is available through its separate download. Export reads one SQLite
snapshot and uses stored records, including older schema versions, without recomputing
normalization. Application configuration and analysis metadata use explicit field
allowlists. Runtime credential configuration is never read by the exporter.

Held-out benchmark measurement and formal M1 acceptance are pending the externally
supplied datasets, expected outcomes and acceptance criteria. The external-manifest runner supports import-only and explicitly selected AI evaluation.
See [benchmark preparation and execution](BENCHMARK.md) for manual verification,
manifest fields and report interpretation.

Fully recognized tables with consistent document context use deterministic mapping before any AI request. Ambiguous mappings use the configured model. Session caching reuses analysis across import-control changes.

## Reconciliation workbench

The M3 workbench also supports explicit confirmation of individual allocation amounts.
Each confirmed relationship can use part of an invoice or payment, and multiple
relationships can share either record. The database checks active proposed and
confirmed totals with exact arithmetic, across imports, and rejects over-allocation.
Reversing a relationship restores its capacity. The existing automatic matcher still
only performs conservative one-to-one matching; grouped automatic matching remains
future work. Manual confirmation applies the selected invoice-relative window.
Reported paid and outstanding values remain observations and are not deducted from
the allocation balance; review their cutoff before confirming an allocation.
Database connections that write allocations must use `ledger.connect`, which registers
the financial validation function used by the SQLite triggers.

Import the invoice register and bank statement using Imports, then select both batches
in Reconciliation Workbench. Selections are explicit. The workbench previews eligibility
and candidates and executes matching on request. Confirmed allocations and evidence
persist in SQLite and link to the original records and their source rows.

An eligible row must pass import validation, have a currency and a finite nonzero
amount, and have no active allocation. Invoices require a positive selected
reconciliation basis, a direction, an invoice date and identifying information.
Reported payments are checked against their cutoff and remain separate observations.
Unclear or inconsistent observations leave the candidate unresolved. Bank rows require
a transaction date. The configurable inclusive window defaults to 30 days before and
180 days after the invoice date. Transaction or value date may qualify. Due dates are
context only. Full amounts and currencies must agree exactly, and receivables require
inflows while payables require outflows. An invoice identifier or counterparty must
appear as a whole identifier in bank details. Conflicting counterparties block matching.
Candidates sharing either record remain unresolved. Active allocations prevent
correction of their records. Reversing an allocation requires database-level handling
until a later review workflow is implemented.

## Development import-history reset

Set `LEDGERLENS_DEV_RESET=1` in the Streamlit server environment to expose
**Development: reset import history** in the sidebar on either page. The action is
hidden by default and never runs at startup. Review the displayed counts, type
`RESET IMPORT HISTORY`, then click **Reset import history**.

The reset clears the local workspace's invoice and bank batches (including their
stored original bytes and import configurations), records, saved validation results,
allocations, allocation evidence and associated audit events. It clears the current
session's uploaded file, mapping caches, import selection and workbench selections.
Other open sessions discard import state on their next rerun after detecting deleted
batches. Candidate, unmatched and ambiguous results are calculated from the selected
batches and disappear with those selections. A browser already showing a page must
rerun or refresh to display the reset.

Deletion uses one locked transaction in dependency order. The audit delete guard is
suspended inside that transaction and restored from its original definition before
commit. Verification checks that the relevant history is empty, foreign keys are
valid and the exact schema is preserved. Any failure rolls back data and trigger
changes. Workspaces, other workspaces' history, unrelated settings, source files on
disk, application code and all financial rules are preserved. The database is not
dropped or recreated. This action permanently deletes history; make a SQLite backup
before using it if the history may be needed again. Disable the environment flag
after development testing.
