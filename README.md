# openIMIS Backend Ledger reference module

This repository holds the files of the openIMIS Backend Ledger reference module.
It is dedicated to be deployed as a module of [openimis-be_py](https://github.com/openimis/openimis-be_py).

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0)

# Ledger Module

This module handles accounting journal entries, periods, analytic tagging, deployment configuration, and party/funder balances.
It builds on top of [Hordak](https://github.com/Hordak/hordak) for double-entry bookkeeping.

---

## Conditions for creating a `LedgerEntryMeta`

A `LedgerEntryMeta` row is created only when `LedgerEntryService.post()` completes successfully. The following conditions must **all** be satisfied before and during that call.

### 1. Upstream signal prerequisites

Ledger listens to the financial events the producer modules send from their own
`financial_events` module (Django signals, connected in `bind_service_signals()`). It
reads only the documented keyword arguments of each event, never the producer's
service internals. A producer that does not publish an event yet is skipped with a
warning, and that event is not posted.

Each handler runs in its own savepoint and never raises: a failure is logged and
recorded as an `UnmappedFinancialEvent`, and the claim, invoice or payroll operation
that sent the event continues.

Each financial event handler (`ledger/signals/__init__.py`) performs preliminary validations before calling `LedgerEntryService.post()`.

| Event / Signal | Required business conditions |
|---------------|------------------------------|
| **claim_valuated** (`claim.financial_events.claim_valuated`: `claim`, `amount`, `user`) | – Amount is not zero.<br>– A journal of type `purchase` with default debit and credit accounts exists.<br>– An open `AccountingPeriod` covers `claim.date_claimed`.<br>– Party tag for the health facility exists or is created.<br>– If a `Payer` exists for the claim's location, a funder tag is resolved/created. |
| **invoice_issued** (`invoice.financial_events.invoice_issued`: `invoice`, `amount`, `user`) | – Amount is not zero.<br>– A journal of type `sales` with default debit and credit accounts exists.<br>– Open period covers the invoice date.<br>– The invoice's third party is an insuree.<br>– Party tag for the insuree (family) exists or is created. |
| **invoice_paid** (`invoice.financial_events.invoice_paid`: `invoice`, `payment`, `amount`, `date`, `user`) | – Amount is not zero.<br>– A journal of type `treasury` with default debit and credit accounts exists.<br>– Open period covers the payment date.<br>– The invoice's third party is an insuree.<br>– Party tag for that insuree exists or is created. |
| **payroll_disbursed** (`payroll.financial_events.payroll_disbursed`: `payroll`, `benefits`, `amount`, `date`, `user`) | – Amount is not zero.<br>– A journal of type `treasury` with default debit and credit accounts exists.<br>– Open period covers `date`.<br>– (Optional) party tag for the payroll's payment point manager is resolved if available. |
| **payment_point_reconciled** (`payroll.financial_events.payment_point_reconciled`: `payroll`, `benefits`, `amount`, `date`, `user`) | – Amount is not zero.<br>– A journal of type `treasury` with default debit and credit accounts exists.<br>– Open period covers `date`.<br>– If `variance` is non-zero, a `DeploymentConfiguration` with a retained earnings account must exist.<br>– (Optional) party tag for the payroll's payment point manager is resolved if available. |

If any of these initial checks fail, the event is stored as an `UnmappedFinancialEvent` (when appropriate) and no `LedgerEntryMeta` is created.
If no audit user can be resolved, a warning with the event reference is logged instead, and the originating operation continues.

### 2. `LedgerEntryService.post()` validations

Once the signal handler calls `post()`, the service enforces a second set of conditions:

| Condition | Error raised if violated |
|-----------|--------------------------|
| `user` must be provided | `ValidationError("User is required to post ledger entries")` |
| `accounting_period.status` must be `STATUS_OPEN` | `ClosedPeriodException("Cannot post into a non-open accounting period")` |
| `len(legs) >= 2` | `ValidationError("At least two legs required")` |
| Every leg dictionary contains an `"account"` key | `MissingAccountMappingException("Missing account mapping")` |
| Sum of all `leg["amount"]` values must equal `Decimal("0")` (balanced) | `ValidationError("Ledger entry must be balanced")` |
| A `DeploymentConfiguration` record must exist | `MissingDeploymentConfigurationException` |

If all validations pass, the service performs atomically:

1. Creates a `Transaction`.
2. Creates and saves the `LedgerEntryMeta` with the transaction, journal, period, event type, and source reference.
3. Creates each `Leg` using the provided account and amount (converted to the configured `currency_code`).
4. Attaches `LegTag` objects for the provided `tags` dictionary (keys are leg indices, values are lists of `AnalyticValue`). Each leg may have at most one tag per axis.
5. Updates `AccountBalanceSnapshot` for each leg.
6. Updates `PartyLedgerBalance` only for tags whose axis is `PARTY` (funder tags are ignored).
7. If `operating_mode` is `REPLICATED`, schedules a `replicate_entry` Celery task `on_commit`.

Thus, a `LedgerEntryMeta` is created only after every condition above is met.

---

## Models

### AccountingPeriod
Lifecycle management for accounting periods: `STATUS_OPEN` → `STATUS_LOCKED` → `STATUS_CLOSED`.  
* Opening: requires `start_date ≤ end_date`, no overlapping periods, and chronological order after the latest existing period.
* Locking: only the earliest open period may be locked.
* Closing: only the earliest non-closed period may be closed; requires a `DeploymentConfiguration` and a retained earnings account that is not of type income or expense.
* Reopening: only a locked period may be reopened (a closed period cannot).

### LedgerJournal
Defines a journal with a unique `type` (e.g. purchase, sales, treasury) and default debit/credit accounts. Used by `resolve_mapping()` to obtain the correct accounts.

### AnalyticAxis
Categorises analytic entries; currently supports two codes: `PARTY` and `FUNDER`.

### AnalyticValue
Concrete value for an analytic axis, identified by `external_reference`, `party_type`, and/or `funder_code`. Examples: a specific health facility, insured family, payment point manager, or funder.

### LegTag
Attaches an `AnalyticValue` to a specific `Leg` of a transaction. One leg may have at most one tag per axis.  
The `LegTag` table references `hordak_leg(id, accounting_period_id)` via a raw SQL composite foreign key (not expressible as a Django `ForeignKey`).

### LedgerEntryMeta
Metadata for a journal entry: which journal, accounting period, event type, and timestamp. Its creation is the endpoint of the posting flow.

### DeploymentConfiguration
Global configuration:
- `operating_mode`: `LOCAL` or `REPLICATED`.
- `external_system`: target for replication (Odoo / Sage).
- `currency_code`: currency for all monetary amounts.
- `retained_earnings_account`: used when closing a period (must not be income/expense).

### UnmappedFinancialEvent
Stores events that fail upstream validation (missing journal, no open period, etc.) for later manual review.

### PartyLedgerBalance
Running totals per party per accounting period. Only updated from `PARTY`-axis tags.

### AccountBalanceSnapshot
Running totals per account per accounting period.

### ManualReviewQueueItem
Items awaiting manual review (e.g., unreconciled transactions). Can be resolved via `ManualReviewService`.

---

## Services

### LedgerEntryService
`post(journal, accounting_period, source_event_type, source_event_reference, legs, tags=None, user=None)`  
Validates all conditions described above and creates the `LedgerEntryMeta`, legs, tags, snapshots, and party balances.

Private helpers:
- `_update_account_snapshot(accounting_period, leg, username)` – updates or creates an `AccountBalanceSnapshot` for the leg’s account in the period.
- `_update_party_balance(accounting_period, leg, username)` – updates `PartyLedgerBalance` for each `PARTY`-axis tag attached to the leg.

### PeriodService
Manages the accounting period lifecycle.

- `open(start_date, end_date, name, code, user)`  
  Creates a new open period after validating dates, overlap, and chronological order. Requires a valid core `User`.

- `lock(period, user)`  
  Transitions an open period to locked. Only the earliest open period may be locked. Requires the period to be `STATUS_OPEN`.

- `close(period, user)`  
  Transitions a locked period to closed. Requires a `DeploymentConfiguration` and a valid retained earnings account (not income or expense). Automatically creates a closing transaction that reverses all income/expense balances into retained earnings. Only the earliest non‑closed period may be closed.

- `reopen(period, user)`  
  Transitions a locked period back to open. Closed periods cannot be reopened.

### ManualReviewService
`resolve(review_item, correcting_entry, note, user)`  
Marks a `ManualReviewQueueItem` as resolved, links it to a correcting transaction, and stores a note. Raises `ValidationError` if already resolved.

---

## Signals / Event Handlers

The module connects its handlers to the producer modules' financial events in `ledger/signals/__init__.py`.

| Producer signal | Handler | Journal type |
|-----------------|---------|--------------|
| `claim.financial_events.claim_valuated` | `on_claim_valuated` | `purchase` |
| `invoice.financial_events.invoice_issued` | `on_invoice_issued` | `sales` |
| `invoice.financial_events.invoice_paid` | `on_invoice_paid` | `treasury` |
| `payroll.financial_events.payroll_disbursed` | `on_payroll_disbursed` | `treasury` |
| `payroll.financial_events.payment_point_reconciled` | `on_payment_point_reconciled` | `treasury` |

Each handler:
- Validates event‑specific conditions (as listed in the first table).
- Resolves the journal and default accounts via `resolve_mapping()`.
- Finds an open `AccountingPeriod` for the transaction date.
- Resolves or creates party/funder `AnalyticValue`s.
- Builds the `tags` dictionary (always attaching party tags to both legs when available).
- Calls `LedgerEntryService.post()`.

For `payment_point_reconciled`, if a non‑zero `variance` is given, two additional legs are added to the retained earnings account.

---

## GraphQL API

Exposed via `ledger/schema.py`.

### Queries
- `partyLedgerBalance`
- `analyticValue`
- `deploymentConfiguration`
- `accountingPeriods`
- `manualReviewQueue`
- `accounts`
- `ledgerEntries` (filterable by `party` or `funder` UUID)
- `ledgerJournal`
- `journalTypes`
- `funderActivityReport` (aggregated debit/credit/balance for a funder within a period)

All queries require authentication and the `gql_query_ledger_perms` permission (unless overridden in `LedgerConfig`).

### Mutations
- `createDeploymentConfiguration`
- `openAccountingPeriod`
- `lockAccountingPeriod`
- `closeAccountingPeriod`
- `reopenAccountingPeriod`
- `createAccount`
- `updateAccount`
- `resolveManualReview`
- `createJournal`
- `updateJournal`
- `createJournalType`
- `deleteJournal`
- `deleteAccount`
- `deleteAccountingPeriod`

All mutations enforce appropriate permissions and user authentication (see `LedgerConfig.gql_query_ledger_perms` and `gql_mutation_ledger_perms`).

---

## Dependencies
- Django ORM
- Hordak (double-entry accounting)
- djmoney

## Database
The models map to tables prefixed with `tbl` (except `hordak_leg` and `hordak_transaction` which belong to Hordak).  
Note: `LegTag` is partitioned and references `hordak_leg(id, accounting_period_id)` via a raw SQL composite foreign key (not expressible as a Django FK).

## Tanzania Relative Pricing (Performance-Based Implementation)

The default claim valuation handler (`on_claim_valuated`) posts the `amount` the claim module sends with `claim_valuated`, which is `claim.valuated`. The claim module sends the event only when a claim is stored as VALUATED, so claims with relative prices that the claim batch valuates later are not posted. The handler assumes this amount is final once the claim reaches `STATUS_VALUATED`. This assumption works for most implementations (approximately 99% of cases) where valuation amounts are fixed after valuation.

In Tanzania, which implements performance-based relative pricing, claim prices can change **after** the claim has been valuated. As a result, the automatic ledger entry posted at `claim_valuated` time may not reflect later price adjustments. Such adjustments require a different accounting treatment and should be managed outside this default signal (for example, by posting a separate adjusting entry when the final price is known).

Implementations with similar dynamic pricing mechanisms should review whether the `claim_valuated` signal should be disabled or extended to handle price revisions, rather than relying on the one-time entry created here.
