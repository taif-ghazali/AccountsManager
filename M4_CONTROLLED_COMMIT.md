# Controlled allocation review in LedgerLens

Start the regular application in synthetic review mode from PowerShell.

```powershell
$env:LEDGERLENS_SYNTHETIC_REVIEW = '1'
python -m streamlit run app.py
```

Imports and reconciliation share the dedicated SQLite file `data/synthetic-review.sqlite` in this mode. Import synthetic invoices and bank records on the Imports page. In the Reconciliation Workbench, select both imports and choose **Continue reconciliation**. Select the AI provider checkbox if unresolved synthetic records should be sent to the configured provider. Offline runs still generate deterministic proposals.

Open a proposal to inspect identifiers, amounts, current balances, projected balances, graph references, model reasoning and validation. Sign in as an authorized reviewer, approve or reject, then choose **Commit approved allocation** to execute an approved group. The workbench refreshes settlement status and balances after execution. Failed financial checks leave the proposal available for inspection and rejection.

Continue reuses decisions for the selected imports. Fresh creates a new decision scope against current ledger balances. Earlier approvals cannot execute in the new scope. Proposal rows retain their originating outcomes and graph evidence. The commit service takes an immediate SQLite write lock, checks for changed records and active allocations, repeats group validation, then uses the existing allocation execution service. A savepoint allows partial writes to roll back while the failure event is recorded under the same lock. Successful retries return the original allocation IDs.

The application enables persistent controlled commits only for the dedicated synthetic ledger. Approval, rejection, withdrawal and reviewer-initiated commits require an authenticated and allowlisted reviewer. Historical self-reported development approvals cannot be committed; validate and approve them again. Qualified autonomous allocations continue to use deterministic validation.

## Reviewer authentication

Configure a Streamlit OpenID Connect provider in `.streamlit/secrets.toml` using the `[auth]` settings supported by `st.login`, and install the `streamlit[auth]` dependency. Configure `LEDGERLENS_REVIEWERS` on the server as a JSON array of exact issuer and subject pairs, for example:

```powershell
$env:LEDGERLENS_REVIEWERS = '[{"iss":"https://identity.example","sub":"reviewer-subject"}]'
```

The issuer and subject come from the provider's verified identity token, not from a reviewer-entered name or an email address. The allowlist defaults to empty, so review actions fail closed until configured. Use the workbench sign-in button. The server process and its environment must be controlled by the deployment operator; these checks do not protect against someone with direct code execution or database write access on that server.

Run the workflow checks with `python -m pytest -q test_m4_commit.py`. The Streamlit test imports synthetic records, opens the workbench, approves and commits a partial payment, then verifies persisted balances and duplicate submissions from separate connections.
The staged proposal stores a digest of the selected imports, their allocations and customer aliases. A change can invalidate approvals for other proposals in the same imports. Choose Continue reconciliation to generate proposals against the updated data.
