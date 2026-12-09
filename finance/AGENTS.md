# finance — Agent Guide

Bank account aggregation via the **GoCardless Bank Account Data API**
(`https://bankaccountdata.gocardless.com/api/v2/`). Lets users link
bank accounts, share them read-only with other users, sync booked
transactions, and get spending-limit alerts.

## External API client (`services/gocardless.py`)

`GoCardlessClient` — minimal raw-HTTP `requests` client (no SDK):

- Bearer token from `token/new/` cached per-instance with a 60s expiry
  margin; 30s request timeout.
- Failures raise `GoCardlessError(status_code, body)` — API ops map
  it to `502 {error: 'upstream_error'}`; `requisition_callback`
  still surfaces it via `messages.error`.
- `GoCardlessError.dead_requisition_status` classifies terminal
  consent errors — `'EX'` (401 + `AccessExpiredError` body marker)
  or `'SU'` (409 + `suspend` in summary/detail), `None` otherwise.
  Both the HTTP status AND the body marker are required so a random
  401/409 can never kill a consent. Callers stamp
  `Requisition.status` via `services/requisitions.mark_requisition_dead`
  (idempotent, logs once) — every `status='LN'` filter then skips
  the dead consent, and sync reports the existing
  `requisitionNotLinked` outcome.
- `fetch_balances_parallel` uses `ThreadPoolExecutor` (max 8 workers);
  per-account failures are captured in results, not raised. Each
  result carries `dead_status` (`None` for ok/HTTPError branches)
  so callers can mark-and-skip without the exception object.
- Credentials come from `settings.GOCARDLESS_SECRET_ID` /
  `GOCARDLESS_SECRET_KEY`.

## Consent/link flow

1. Connect page (SPA `/finance/connect/`): user picks country →
   `GET /api/finance/institutions/?country=…` →
   `POST /api/finance/connect/` creates end-user agreement
   (**730 days history, 180 days access = API maximum**, scopes
   balances/details/transactions) + requisition with `redirect_url =
   {BASE_URL}/finance/callback/` → API returns `{link}` and the
   browser navigates to it (fetch never follows it);
   `requisition_id` stored in session.
2. `requisition_callback` (`/finance/callback/`, the one remaining
   Django view in `views.py`): reads `session['requisition_id']`,
   refetches requisition, proceeds only when `status == 'LN'`
   (linked). For each returned account id, an existing `Account`
   row with that id is handled by `_reattach_account`: rows under
   a dead (non-`LN`) requisition with the same owner + institution
   are repointed to the new requisition in place — **stable-ID
   institutions like Swedbank return the same GoCardless account
   ids across relinks**, so without this the row stays stranded
   on the dead consent and every `status='LN'` fetch set skips it
   forever. Rows under a still-`LN` requisition or with an
   owner/institution mismatch are left untouched (mismatch logs a
   warning); a `UserAccountPreference` is only ever created for
   the caller's own accounts. Unknown ids fetch details
   (iban/name/currency) and go through `_link_account` — most
   institutions are requisition-scoped so a relink returns NEW
   ids, and a normalized (spaces stripped, uppercased) IBAN
   matching exactly one same-owner, same-institution `Account`
   under a non-`LN` requisition rewrites `account_id`/
   `requisition` in place, preserving transactions, shares,
   limits, alerts and prefs (name/currency refresh, keeping
   stored values when the payload omits them or says `XXX`).
   Zero/ambiguous matches and missing IBANs create a new row (>1
   logs a warning). Then redirect to `finance:accounts` (the SPA).

Dead consents: `Requisition.status` mirrors GoCardless's lifecycle —
`EX`/`SU` are terminal and stamped by `mark_requisition_dead` when
any fetch path hits a terminal consent error. All fetch sets are
LN-scoped (`sync_transactions`, `sync_bank_transactions`,
`check_balance_alerts`, `refresh_balances`'s call-site filter — NOT
`_balance_check_accounts`, which stays unfiltered so GET
`/balances/` still lists stored balances), and each transaction
sync keeps a per-run `dead` dict so sibling accounts under a
just-dead requisition are skipped without another API call.

## Data model & access control

- `Requisition` — consent object; status lifecycle CR → … → LN.
- `Account` — owned by `owner`, linked via `requisition`.
- `AccountShare` — grants another user read access.
- `UserAccountPreference` — per-user `included_in_balance_check` toggle
  (created automatically on link/share) plus `excluded`: the
  per-account hide flag flipped from the Accounts page's
  "Excluded" switch (`POST
  /api/finance/accounts/<id>/toggle-excluded/`). An excluded
  account (and its transactions) is visible ONLY on the Accounts
  page — `Account.objects.visible_for(user)` /
  `Transaction.objects.visible_for(user)` (`managers.py`) are the
  `for_user` sets minus the caller's excluded accounts —
  strictly per-user, a co-viewer's flag can never hide a shared
  account — and every
  read path except `GET /accounts/` uses them: transactions,
  category overview (the viewer's own exclusions hide accounts
  from shared `?owner=` views; the sharer's do NOT — a share
  keeps showing accounts the sharer excluded), limits (spend
  sums via `_spend_queryset`, month list, form options),
  balances, transaction mutations (404), rule
  categorization/preview, and the manual `sync` endpoint
  (excluded accounts are paused — the scheduled
  `sync_bank_transactions` job still syncs them since sync is
  per-account across viewers, so re-including picks the cursor
  back up). Exclusion is a display preference, not a kill
  switch: `check_balance_alerts` keeps firing on excluded
  accounts (its notifications link to the Accounts page — the
  only place they're visible — and alerts whose user lost
  access entirely, e.g. a revoked AccountShare, stay silent),
  and `evaluate_spending_limits` counts their real spend (via
  `respect_exclusion=False`) so configured notifications
  still go out. The limits page's own progress and recomputed
  history read 0 from excluded accounts, but recorded
  `LimitEvaluation` months always show the real spend — the
  audit trail of why a notification fired (so a breach push can
  link to a page that visibly reads 0 until the month rolls
  over — cosmetic, accepted). A
  `TransactionLimit`'s configured account list still names
  excluded accounts (config fidelity — editing preserves
  them), though a NEW limit can't pick excluded accounts
  since the form only lists visible ones.
- `CategoryOverviewShare` — grants another user read access to the
  sharer's category overview (`/finance/categories/?owner=<sharer>`)
  plus its transaction drill-down (`/api/finance/…?owner=`). One row
  per (sharer, viewer); an empty `accounts` M2M = the sharer's whole
  `for_user` view, otherwise only those accounts — shared-in
  accounts may be re-shared. `_resolve_overview_user` (api.py)
  intersects the stored set with `for_user(sharer)` per request, so
  a revoked `AccountShare` shrinks the view automatically; the view
  is annotated with the sharer's taxonomy and the drill-down is
  read-only. Share/unshare via
  `POST /api/finance/categories/overview/share|unshare/`; the first
  share creates a `Notification` for the recipient.
- `Transaction` — synced bank transactions; `amount < 0` = outgoing.
  `status` is the transactions-list group the entry came from
  (`booked`, `pending`, or any other group the API returns — Berlin
  Group spec also allows `info`). Pending entries lack
  `transactionId`/`bookingDate`: sync synthesizes a deterministic
  `pending-<digest>` id (stable across syncs while the entry stays
  pending) and fills `booking_date` from `value_date`; non-booked
  groups are snapshots, so rows that leave the list are deleted —
  a pending hold is replaced by the booked row once it settles.
  Unique per `(account, transaction_id)`. Raw bank data only —
  categorization is per-user (below). Banks disagree on date
  semantics: Swedbank puts the card-purchase date in `value_date`
  and the posting date in `booking_date`, other banks reverse it —
  so user-facing dates/filters/spend sums go through
  `TransactionQuerySet.with_occurrence_date()` which annotates the
  earlier of the two as `occurrence_date` (transaction list, date
  filters, category overview, limit windows, monthly history,
  rule-preview diffs). `booking_date` stays the sync cursor since
  GoCardless' `date_from` filters `bookingDate` server-side.
- `UserTransactionCategory` — one user's category assignment for a
  transaction, unique per `(user, transaction)`. Owner and sharers
  each have their own rows; `is_manual` is a per-user override rules
  never touch. `excluded_amount` is the per-user "not counted" part
  of the amount — the counted remainder (sign preserved, clamped at
  zero) is exposed via `annotate_counted_amount`. A `post_delete`
  receiver on `AccountShare`
  (`signals.py`, wired via `FinanceConfig.ready`) deletes the
  ex-viewer's rows when a share is revoked. No row = uncategorized
  for that user — sharers never see the owner's categories.
- `TransactionLimit` — per-user outgoing spending limits covering
  one or more `accounts` (M2M — the SPA form checks accounts, a
  same-category limit must not overlap another's accounts, enforced
  as a 409 in `save_limit` since unique constraints can't span a
  M2M). One window kind: the current calendar month
  (`limit_monthly`). `category` is optional —
  when set, only the limit user's own category assignments count.
  `alerted_monthly_at` is the last-notified stamp for push alerts:
  set the first time a breach notification is sent in a calendar
  month — the limit then stays silent for the rest of that month
  even if spend dips back under the threshold, and alerts again on
  the next month's first breached run. The stamp is written only
  after a handled send (`send_limit_alert` returns False when
  every push fails), so a bad push day can't eat the month's only
  alert. Reset only when the threshold is removed, so a re-added
  threshold can alert that same month. Month math
  (`monthly_period_start`), spend sums (`spent_in_window`), display
  stats (`limit_window_stats`) and the per-past-month breakdown
  (`monthly_history`) live in `services/limits.py`, shared by the
  limits endpoint and `evaluate_spending_limits`. The SPA limits
  page shows a progress bar for the month plus expandable
  past-month history — clicking a
  categorized limit's window stat or history month drills into the
  matching transactions below (`?limit=&window=` plus
  `category`/`account=<csv>`/`from`/`to` filters in the URL) via
  the shared `TransactionDrilldown` panel — and an
  "Overview" month dropdown (`?month=YYYY-MM` on
  `GET /api/finance/limits/`) re-evaluates the month as of the
  selected month's last day (`as_of` in `limit_window_stats`); rows
  are edited via `?edit=<id>` client-side and deleted via
  `POST /api/finance/limits/<id>/delete/`.
- `LimitEvaluation` — one row per `(limit, calendar month)` written
  by `evaluate_spending_limits`: the current month's row refreshes
  every run; the just-ended month is backfilled with the full-month
  total while keeping its recorded threshold. `monthly_history`
  prefers recorded rows and falls back to recomputed spend for
  months that predate the first evaluation.
- `BalanceAlert` — per `(user, account)` low-balance threshold
  (`threshold` may be negative for overdraft alerts). Sharers set
  their own. `alerted_at` is the last-notified stamp: set each time
  the breach notification goes out, and the alert re-fires once it
  is older than `ALERT_REPEAT_AFTER` (~daily) while the balance
  stays below threshold. Cleared once the balance is back
  at/above the threshold so the next drop alerts again. Managed via
  `POST /api/finance/accounts/<id>/balance-alert/` (+ `/delete/`)
  from the Accounts page bell; `AccountOut.balance_alert` carries
  the caller's threshold and the Balances cards show a read-only
  badge.
- `Notification` — in-app alert row (title/body/url/read_at),
  finance-scoped for now. `check_balance_alerts` writes one per
  breach so users with zero push subscriptions still see the alert:
  `GET /api/finance/notifications/` returns unread rows which
  `App.tsx` drains into toasts on SPA load, then marks them read
  via `POST /api/finance/notifications/read/`. Rows are kept
  (audit trail).
- `PushSubscription` — one row per subscribed browser (`endpoint`
  unique); feeds Web Push spending alerts via `services/push.py`
  (`send_limit_alert`, uses `VAPID_PRIVATE_KEY`/`VAPID_SUBJECT`
  settings; 403/404/410 responses delete stale rows; pushes go
  out with a 12h TTL + `Urgency: high` — the pywebpush default
  ttl=0 makes FCM silently drop alerts to offline browsers).
  Browsers
  subscribe via `POST /api/finance/push/subscribe/` (+
  `unsubscribe/`). There is no standalone subscribe UI — the
  `usePushSubscription` hook's `ensureSubscribed` gates every
  alerting opt-in (a limit's alerts switch, the balance-check
  switch, the balance-alert save): it checks `Notification`
  permission plus the browser subscription and prompts only when
  needed, so a denied permission or an unsupported browser leaves
  the resource disabled; no-op when `VAPID_*` settings are
  empty. There is no UI path to unsubscribe a browser — stale
  `PushSubscription` rows die via the push-response cleanup.
- `Category` — per-user, unique on `(user, name)`, optional hex
  color, `is_excluded` flag (transactions contribute nothing to
  totals/share/limits but stay visible and keep their own overview
  row). Every user gets a seeded "Excluded" category: the
  `post_save` receiver calls `ensure_excluded_category` (which
  re-flags an existing same-named row rather than duplicating it).
- `CategoryRule` — per-user auto-categorization rule. Counterparty
  condition: `counterparty_pattern` + `counterparty_match_type`
  against the name field picked by `counterparty_scope`
  (`debtor`/`creditor`/`any`); description condition:
  `description_pattern` + `description_match_type` against
  remittance info. Match types are
  contains/equals/starts_with/ends_with, case-insensitive; the two
  conditions combine via `operator` (AND/OR).
  `description_exclusion` vetoes the match when its text appears in
  remittance info. `excluded_amount` (nullable) is copied onto each
  matched transaction's assignment row. Evaluated in
  `(priority, pk)` order — **first match wins**.

**Always** query accounts/transactions through
`Account.objects.for_user(user)` / `Transaction.objects.for_user(user)`
(owned OR shared, `managers.py`) — never bare `objects.all()` in views.
Ownership-only checks (e.g. sharing) use `owner=request.user`.
User-facing reads (everything except the Accounts page and
account-level mutations like share/alert/toggles) use the
`visible_for(user)` variants, which also drop accounts the user
flagged `excluded`.

## Management commands → Cloud Run jobs

- `sync_bank_transactions` (`--dry-run`): incremental sync per
  `status='LN'` account using `Max(booking_date)` of **booked**
  rows as `date_from` (pending value dates can't push the cursor
  forward and skip real bookings); `update_or_create` on
  transaction id for every status group in the payload; per-account
  failures are logged and don't abort the run. A terminal
  `GoCardlessError` marks the requisition dead
  (`mark_requisition_dead`) and remaining same-requisition
  accounts are skipped that run. Synced rows are
  auto-categorized per viewer — one pass writes the
  owner's `UserTransactionCategory` row plus each sharer's via
  `categorize_transaction()`.
- `evaluate_spending_limits`: sums negative amounts per active
  limit for the current calendar month via `services/limits.py`
  (filtered to the limit's category when set; excluded accounts
  DO count — exclusion only hides page reads, not configured
  alerts); logs
  `SPENDING_LIMIT_EXCEEDED ...` warnings and pushes at most one
  Web Push notification per limit per calendar month while
  breached to the user's `PushSubscription`s, and upserts that
  month's `LimitEvaluation` row each run.
- `check_balance_alerts` (`--dry-run`): fetches each alerted
  account's balance once (`fetch_balances_parallel`, deduped across
  users of shared accounts) — only `LN`-requisition accounts are
  alerted on, and a `dead_status` fetch result marks the
  requisition dead — writes `Account.last_balance`/
  `balance_updated_at` like `POST /api/finance/balances/refresh/`,
  then evaluates each `BalanceAlert` — below threshold with no
  `alerted_at` or one older than `ALERT_REPEAT_AFTER` creates the
  in-app `Notification` row AND pushes via
  `send_limit_alert`, then stamps `alerted_at` unconditionally (the
  Notification row is the record of delivery). Alerts run only
  while the alert's user can still access the account (owned or
  shared-in — a revoked AccountShare silences leftovers), and
  excluded-account breaches link to `/finance/accounts/` instead
  of `/finance/balances/` since that's the only page still
  showing the account. Accounts whose fetch failed/429'd or whose
  currency mismatches are skipped — never alert on a stale stored
  balance. Logs `BALANCE_ALERT_TRIGGERED`.
- `reattach_relinked_accounts` (`--dry-run`): one-off repair for
  rows stranded before the callback's same-id reattach existed —
  for each `status='LN'` requisition (newest first, so the newest
  live consent wins when two list the same id) it refetches the
  requisition and repoints local rows still under a different
  non-`LN` requisition (same owner + institution required). The
  fresh upstream `status` wins over the local stamp: a non-`LN`
  response or a terminal `GoCardlessError` marks the requisition
  dead (`mark_requisition_dead` via a local account when one
  exists, else a direct status save) and skips it; other
  `GoCardlessError`s are logged and skipped.
  Idempotent — run once post-deploy, safe to re-run.
- Terraform (`terraform/cloud_run_jobs.tf`) runs these via one
  `all-jobs` Cloud Run job executing `run_all_jobs`
  (`django_apps/management/commands/run_all_jobs.py`), fired daily
  at 03:00 UTC by the `all-jobs-daily` Cloud Scheduler trigger —
  the command's `JOBS` list is the place to enable/disable the
  individual commands (`check_balance_alerts` and
  `evaluate_spending_limits` are enabled).

## Rules engine (`services/rules.py`)

- `rule_matches` / `first_matching_rule` are pure functions;
  `apply_rules(user)` re-categorizes **all** transactions the user
  can see (owned **and** shared — the assignment table keys by user,
  so a sharer's rules are meaningful on shared accounts). Call it
  after any ruleset mutation (rule save/delete/move, category
  delete); the SPA also re-runs it once per app mount by posting
  `/api/finance/rules/apply/` — the client-side replacement for
  the per-page-load call the pre-cutover shell view made (the
  shell HTML is edge-cached, so page GETs never reach Django).
- `categorize_transaction(tx, rules, user)` upserts/deletes that
  user's assignment row and skips `is_manual` rows.
- `preview_rule(user, data)` dry-runs a candidate rule over history
  and returns match/apply/change counts + a capped `changes` diff —
  it never writes, and the diff's old/new categories are the
  *previewing user's* assignments. Used by the SPA's rule drawer
  (`frontend/src/finance/components/RuleDrawer.tsx`), which posts
  debounced previews to `POST /api/finance/rules/preview/`. The
  drawer also opens from the transactions page — the row's category
  badge is a dropdown whose menu carries "Create rule from this
  transaction", prefilling the form with that transaction's
  counterparty + description (the route lazy-fetches
  `GET /api/finance/rules/` for the form's choice lists).
- Manual category assignment: the same badge menu posts
  `POST /api/finance/transactions/<id>/category/` (`{category}`,
  null = locked-uncategorized — the `UserTransactionCategory.category`
  FK is nullable) to write an `is_manual` row, and
  `…/category/clear/` unsets the flag and re-runs
  `categorize_transaction` for that one transaction so the badge
  immediately shows the rules' result. `TransactionOut` carries
  `category_is_manual` (the pencil marker); `GET
  /api/finance/transactions/?source=manual` is the audit filter
  ("Manual only" in the Category column header menu + a removable
  chip).
- Partial exclusion: `POST /api/finance/transactions/<id>/exclusion/`
  (`{excluded_amount}`, validated `0 ≤ v ≤ |amount|`, 0 clears)
  writes `is_manual` while preserving the category — "revert to
  automatic" resets both. `TransactionOut` carries
  `excluded_amount`/`counted_amount`; the SPA renders partial
  exclusions as struck-through raw amount + counted amount and
  mutes rows in `is_excluded` categories.

## Effective-category reads (`services/categories.py`)

- Every per-user read of a transaction's category goes through
  `annotate_effective_category(qs, user)` (adds
  `effective_category_id`) or `effective_category_for(tx, user)` —
  never query `category_assignments` ad hoc. There is intentionally
  no owner-fallback: a user sees exactly the taxonomy their own
  rules/limits operate on.

## Views & API (post-cutover)

- The UI is the React SPA (`frontend/src/finance/`, a lazy chunk
  of the unified `shell` Vite entry) served by the shared
  `react_app` shell at `/finance/` + a
  `<path:subpath>` catch-all, with named shell routes
  (`index`/`connect`/`accounts`/`transactions`/`balances`/`limits`/
  `rules`/`categories`) so `reverse('finance:…')` keeps working for
  `evaluate_spending_limits` push URLs and the
  callback's redirects. `/finance/app/*` 301-redirects to
  `/finance/*` (legacy strangler mount); non-GET/HEAD requests under
  `/finance/` 404 — the template views and their form-POST URLs are
  gone (`finance/templates/` and `finance/static/` deleted).
- `requisition_callback` (`/finance/callback/`) stays a Django view
  forever — it's the `redirect_url` configured in GoCardless
  requisitions, reads the session and mutates the DB, then
  redirects into the SPA.
- `GET /api/finance/categories/overview/` returns `periods` (the
  preset chips incl. `lastYear` — the round 12 months ending with
  last calendar month — and `lastCalendarYear`, the previous
  calendar year Jan–Dec; in January the two coincide) plus
  `monthly` (per-category spend per
  'YYYY-MM' month, per-currency totals row; excluded categories
  keep muted rows but feed no totals). The SPA renders the
  monthly matrix while a whole-month preset (`lastYear`,
  `lastCalendarYear`) is active.
- All reads/mutations are the django-ninja router in `api.py`
  (`/api/finance/…`). Unlike google_tasks, nothing delegates to
  `views.py` — finance views were form-POST + `messages` +
  redirect, so `api.py` implements mutations directly, reusing the
  same forms (`forms.py` — kept for API validation), `services/`
  functions and `for_user()` scoping. Mutation successes return
  `{success, message}` for the SPA to toast; errors are
  `{error, detail}` (GoCardlessError → 502, limit conflict → 409,
  form failures → 400).
- Tests: `tests.py` uses `make_*` factory helpers and mocks the
  GoCardless client; HTTP-layer tests post JSON to `/api/finance/`
  (`test_api.py` covers the API contract itself).
