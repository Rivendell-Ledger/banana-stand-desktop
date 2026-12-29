# Decisions

One line per judgment call. The desktop tree gained this file at Stand 2.0.1 P0 — the live
server tree's log is the long one (`/root/banana-stand/DECISIONS.md`); everything that touches
shared code is recorded in both.

## Budget, Cash Flow and Reports (P3, Stand 2.0.1) — 2026-12-29

- **One definition of money, three new screens.** Cash Flow and Reports read
  `app/spend.py` through `cashflow.rows_between`, which is `txns._where` — the ledger's own
  predicate — plus the canonical effective-date range. A filter cannot mean one thing on
  Cash Flow and another on the Transactions page, and the four tiles on both new screens are
  `spend.totals_from_rows` over exactly the rows the breakdowns group.
- **The Budget table is still the envelope engine.** `budgets.grid` gained `groups`, `pace_pct`,
  `income_section` and `panel_data` and lost nothing: `carried`, `remaining`, rollover,
  copy-previous, auto-budget, hide-from-budget, safe-to-spend and `left_to_budget_cents` all
  keep their old meaning (and their old tests). A group row's totals are the sum of its rows by
  construction, and `all_spent_cents` remains the month's canonical spend — the table's rows
  plus the "Not in this table" line add up to it.
- **Category-only budgeting, deliberately.** The Settings popover says so in one line: flexible
  group budgets would need a second definition of "planned", and the engine plans one envelope
  per category. Rollover stays a per-category flag on the envelope it belongs to.
- **Planned income is still `monthly_plans.expected_income_cents`, one number per month.** The
  Income section prints it against `spend.totals().income_cents` and lists the income
  categories' actuals underneath as information — there is no second plan to disagree with.
- **Every plan write is undoable, and the undo is exact.** `/budget/set` records the previous
  state of every month it touches in `budget_applies` and the toast's Undo replays it; "apply to
  all future months" writes 24 months and the same undo removes the months it created. A
  zero-cent plan deletes the row, exactly as the old form did.
- **The pace tick exists only in the month being lived in.** `pace_pct` answers None for a
  finished or a future month: a tick on a closed month is a second, wrong "actual".
- **Collapse state, "hide zero rows" and saved reports are database rows.**
  `ui_state(user_id, key, value)` holds the first two, `saved_reports` the third (a name plus the
  report's own query string, so the URL stays the source of truth — the same shape as the
  ledger's saved views). Nothing server-backed went into localStorage.
- **A group with nothing in it is one line, not an empty section.** It still offers its
  "Show N unbudgeted" reveal, so a plan can be started for a category that has never been used.
- **Cash Flow projects only the period in progress, and labels it.** `_pace` scales the
  in-progress bucket by days elapsed; the bars are outlined, dashed and captioned as a
  projection, and the tiles keep the actuals beside the projected figure. A finished period is
  never projected.
- **The chart's geometry is server-side SVG.** Axis labels live inside the blurred SVG (so
  privacy mode covers them), the bars are focusable `role="link"` groups with Enter/Space, and a
  data-table toggle carries the same numbers for a screen reader or a keyboard.
- **Reports is a range, not a month.** `range` presets plus `from`/`to` resolve to a period and
  the previous period of the same length; `?month=` still means that calendar month, so every
  pre-P3 link works. `flow=income` is the Income tab, `viz=` is still the view, `group=` is still
  the dimension (now category, group, merchant, tag or account).
- **The Sankey is four columns and it has to balance.** Income sources → Income → category
  groups → categories. "From savings" appears when spending ran past income, "Unspent" when it
  did not; a category is drawn only when it is big enough to carry a label (2% of the period),
  and the rest folds into its group's Other — eighteen unlabelled slivers read as confetti.
  `left_cents` (sources) always equals `right_cents` (groups); the category column is a further
  split, so it can be smaller by exactly the unspent money.
- **A tag can be on two rows of the same report.** Grouping by tag counts a transaction once per
  tag, so those rows can add up to more than the total; the page says so instead of hiding it.
- **Downloads are real files.** `/reports/chart.svg` renders the Sankey server-side with
  `Content-Disposition: attachment`; the PNG is drawn from that SVG in the browser onto a canvas
  (no library, no inline script); `/reports/view.csv` and `/budget/export.csv` state their own
  totals so a spreadsheet can be checked against the page.
- **The inline planned cell owns Enter.** The legacy whole-form save in `app.js` still serves the
  no-JS path (the hidden `cat_<id>` inputs are there for it), but it no longer fires from inside
  `.bud-editor` — it posted every other cell's last value over the one just typed.
- **`/cash-flow` is a page, and the placeholder URL redirects to it.** `/reports?from=cash-flow`
  302s to `/cash-flow` (keeping the view parameters it understands), so the P1 landing URL still
  resolves to the real screen instead of a notice.

## Transactions (P2, Stand 2.0.1) — 2026-12-29

- **One predicate for the list, the panel and the chart.** `txns._where` grew the multi-select
  filters (categories, merchants, accounts, tags, owners, amount band, reviewed, notes,
  attachments, split, recurring, hidden) and every consumer — the rows, the summary panel, the
  cash-flow series, the CSV — reads it. A filter cannot mean one thing on the page and another
  in the totals.
- **The summary panel is `spend.py`, not new maths.** Income/spending/net come from
  `spend.totals_from_rows` over the filtered row set, so the panel reconciles with Reports,
  Budget and Home by construction. The panel footnotes that transfers, hidden rows and pending
  charges are excluded — the panel's row *count* is the list's count, which is why the two can
  differ by exactly those rows.
- **Hidden is one flag, mirrored.** `transactions.hidden` is the drawer's eye and is written
  together with the long-standing `excluded` column, and `spend.LIVE` reads both. There is no
  second definition of "not money". A hidden row leaves the default list and appears on the
  Hidden tab; it is never deleted.
- **Day grouping is the effective date.** `COALESCE(authorized_on, posted_on)` — the P0
  expression — is what a day section is keyed by, and the day total is every row's signed
  amount (transfers and hidden included: it is what moved that day, not a spend figure).
- **The range preset is a preference, and its default is All time.** 022 declared
  `this_month` before the preset menu existed; the ledger has always opened on the whole
  history, so migration 023 moves that single untouched value to `all`. Choosing any preset
  (This month, Last 30 days, Year to date…) writes it and the next visit opens there. Custom
  ranges stay in the URL.
- **Saved views are a query string in the database.** A view is a name plus the serialized
  filters/sort/columns; applying one is a 303 to that query, so the URL remains the source of
  truth and nothing server-backed lives in localStorage.
- **The details drawer is a server-rendered panel reached by URL** (`/transactions?open=<id>`),
  not a client-side modal: it deep-links, it survives a reload, prev/next are real links, and
  the old `/transactions/<id>` page still renders for anything that links to it.
- **Merchants are a table, and a rename is a data change.** One row per normalised name
  (migration 023 backfills idempotently), `transactions.merchant_id` links the rows, and a
  rename moves every transaction while `raw_merchant` keeps the bank's statement line. A merge
  records the exact mapping in `merchant_merges` so it can be undone; neither ever touches an
  amount.
- **A rule can do several things.** `category_rules.actions_json` holds the builder's action
  list; `action_type`/`action_value` stay authoritative for every rule created before P2, so
  existing rules behave exactly as they did. Conditions gained `original_statement`,
  `category_id` and an `amount between` operator; the rest is the same engine.
- **Preferences are honoured where a row is born.** `mark_new_review` and
  `mark_uncategorized_review` write `needs_review` on sync/import, and `allow_pending_edits`
  is enforced on every edit route. The Home pending card still reads `is_pending` only —
  unchanged.
- **Attachments are files under the data directory, never served inline.** A 5 MB cap, a
  PNG/JPEG/WebP/PDF allow-list checked server-side, a random stored name, and a download route
  that sets `Content-Disposition: attachment` + `nosniff`.
- **Column and sort choices ride the URL, not the browser.** `/transactions?columns=…&sort=…`
  is shareable; "Save view" persists the whole string in `saved_views`. Nothing is stored in
  localStorage.
- **One search entry point.** The sidebar's duplicate palette button is gone; the top bar's
  search (and Ctrl/Cmd+K) is the only launcher. The ledger's in-page search is a filter on the
  list, not a second global search.

## The shell and design system (P1, Stand 2.0.1) — 2026-12-29

- **One nav definition.** `app/nav.py` holds the items, their icons, the phone strip and the
  Settings sections; the sidebar, the 390px strip, the drawer, the command palette's "Go to"
  group and the old-URL redirects all read it. A route cannot exist in one surface and 404 in
  another.
- **Every old URL keeps resolving.** `/recurring` → `/bills`, `/investments` → `/portfolio`,
  `/forecasting` → `/retirement`, `/dashboard` → `/`, `/budget/plan` → `/budget`, all 302. The
  screens are not duplicated; the sidebar's new names are what it links to.
- **Cash Flow's screen is not built yet, so it lands on Reports with a marker.** `/cash-flow`
  redirects to `/reports?from=cash-flow`, the reports page says so in one line, and the nav keeps
  **Cash Flow** lit (not Reports) while that marker is present. It is an honest landing, not a
  404 and not a fake page.
- **Settings is routed, and the old tabs keep rendering in place.** `/settings/<section>` is
  registered *after* the literal `/settings/plaid`, `/settings/recovery`, `/settings/audit`
  routes so those win, and `/settings?tab=bank` renders the same Institutions page instead of
  bouncing through a redirect. `nav.SETTINGS_ALIASES` maps `bank|plaid → institutions` and
  `manage → data`; an unknown section is a 404.
- **Preferences are a database row per user** (`user_prefs`, migration 022): theme, privacy,
  density, sidebar collapsed, default range, week start, review flags, page size. The server
  renders them before the first paint — no localStorage, no flash of the wrong theme, and the
  phone agrees with the laptop.
- **`system` is resolved in CSS, not JavaScript.** `data-theme="system"` falls back to the dark
  block and a `prefers-color-scheme: light` media query swaps in the light tokens; the light
  block is duplicated once for that, which is cheaper than a visible theme flip on every load.
- **Privacy mode is still one class and one filter.** The DB pref decides the initial class; the
  header toggle POSTs `/prefs/privacy`, which also writes/clears the `bs_privacy` cookie so a
  no-JS submit and the pre-paint render agree. Every amount still goes through the `money`
  filter (`.mny`); the last raw `|usd` usage was converted, and a test greps for both it and
  literal dollar amounts in markup.
- **The command palette is a read-only GET.** `/api/search` is session-scoped, capped per group
  (6 transactions/5 accounts/5 categories/6 pages), escapes `%`/`_` in LIKE patterns, and never
  writes. Actions that need a change POST to `/prefs/*` with the usual CSRF field.
- **Alerts stay evaluated, not stored.** The bell lists `alerts.evaluate()` (memoised once per
  request) and keeps only *read* state — `alert_reads(user_id, alert_key)` — so dismissing an
  alert and reading the bell are independent, and tomorrow's re-evaluation can surface the same
  condition again.
- **The shell is a new stylesheet, not a rewrite of `app.css`.** `shell.css` loads after
  `app.css`: it owns the frame, the component kit and the responsive rules, while every existing
  page keeps its own layout. `tokens.css` gained the `system` selector and no value changed.
- **Phone keeps the tab strip and the swipe.** Seven strip links in the same order the swipe
  ring uses; the drawer is the same sidebar element slid in, so there is only one nav to keep
  in step. The strip is hidden at ≥1024px where the sidebar takes over.
- **One portfolio header fix at phone width.** `.hold-group` wrapped its name and value onto
  two lines at 390px (33px of page overflow); P4 rebuilds that page, so the fix is scoped to
  `max-width: 559px` in `shell.css` rather than touching the old holdings layout.

## One tree, two editions (P0.5, Stand 2.0.1) — 2026-12-29

- **The edition is config, not a fork.** `BANANA_EDITION=home|desktop` and
  `config.features()` decide which optional surfaces exist. Templates branch on a
  switch, never on the edition name; the money, the migrations, the security and the
  ledger are the same code on both sides.
- **A route the other edition does not have answers 404, not 500 and not a redirect.**
  It stays registered (so a link can be tested) and `_feature()` makes it inert.
- **The chat panel is not in the public repo.** `app/extensions.py` loads packages from
  `app/ext/` (gitignored) named by `BANANA_EXTENSIONS`; the loader ships, the household's
  panel is copied in by `make deploy-home`. A clean checkout and the Windows build render
  every page without it.
- **One migration chain, the server's numbering.** The desktop's earlier names are aliases
  in `db.LEGACY_MIGRATIONS`, so a database that ran either numbering is recognised and
  nothing is applied twice. "Column already exists" records the file instead of aborting
  startup — the ALTERs here are additive.
- **The key is never minted over existing bank rows.** `_fernet(create=True)` refuses when
  `plaid_items` has rows; a key that cannot open the tokens is logged at startup, shown as a
  banner and reported as `key_ok: false` on `/healthz`. Nothing rewrites a token.
- **The daily backup carries the key.** `maintenance.backup_to()` also writes
  `backups/secret/fernet.key` (dir 0700, file 0600); the recovery kit is available in both
  editions because the home server needs a second copy of the key as much as a laptop does.
- **The password floor is the edition's** (home 12, desktop 8), and **the sign-in landing is
  the edition's** (wizard on desktop until setup completes, Home on the server).
- **`/openapi.json` is off** in both editions (the desktop already had it off); it was the one
  route of the old server tree not carried across.
- **The deployment owns the units.** `scripts/deploy_home.sh` installs `deploy/*` into
  `/etc/systemd/system`, exports the tag into `releases/<version>`, migrates a copy before the
  live database, backs up db + key, moves `current`, restarts and smoke-checks; a failure puts
  the previous release back. `ROLLBACK.sh` restores the pre-cutover units and is tested.

## Data truth (P0, Stand 2.0.1) — 2026-12-28

The reconciliation with Monarch found three things the Stand got wrong about its own data —
the date a charge belongs to, the sign of a liability payment, and what an account is called —
plus one missing dimension (category groups). These are the calls behind the fix.

- **A transaction has two provider dates and one effective date.** Plaid's `date` is when the
  bank posted it; `authorized_date` is when the household made the charge, which is the date
  every aggregator shows. `transactions.authorized_on` stores the second (nullable: a manual
  row or a CSV import never has one) and `spend.EFFECTIVE` —
  `COALESCE(t.authorized_on, t.posted_on)` — is the single expression every report, budget,
  trend, alert, recurring match, sort and date filter reads. Two pages disagreeing about which
  month a charge was in is now a bug in one string.
- **The posted date is still stored, and still exported.** `posted_on` never moves: it is the
  bank's fact, the CSV fingerprint's input, and a column in the report export (`Date` is the
  effective date, `Posted` and `Authorized` ride beside it). A statement is filed by the posted
  date; the household thinks in the effective one.
- **Two places deliberately keep `posted_on`.** The credit-card balance reconstruction
  (`performance.card_totals`) walks back from today's *posted* balance, so the day a charge
  posts is the day the balance moved. And the CSV import's dedupe fingerprint is an identity
  hash — changing its date input would re-admit every already-imported row.
- **The backfill is a repair command, not a migration.** It needs Plaid, so it lives in
  `python -m app.repair --authorized-on [--apply]`: a fresh read-only cursor into memory, then
  `UPDATE transactions SET authorized_on = ?` matched on the provider transaction id and only
  where Plaid reports an authorised date. No other column is in the statement, so category,
  notes, splits, review state and transfer links cannot move.
- **A liability's sign says which way the debt moved.** Stated once: on a liability, a payment
  (debt down) is **positive** and interest or a fee (debt up) is **negative**; a card purchase
  is negative because it raised the debt. Credit cards already obeyed this. Loans and
  mortgages did not, because institutions print a payment with opposite signs — so
  `plaid_sync.signed_amount` signs a lender row by *what it is* (PFC `LOAN_PAYMENTS`/`TRANSFER`
  = a payment, positive) rather than by what the provider printed. A payload with no PFC keeps
  the provider's sign: unknown is not an excuse to guess.
- **The sign repair cannot move a money total.** The repaired rows are transfers, which every
  aggregate already excludes; net worth and safe-to-spend come from balances, not from rows.
  The repo's tests prove it by diffing `spend.totals` before and after.
- **Owner 0 means Shared, and 1 was never a choice.** A new account is created Shared; the
  migration reads the old schema default as Shared too. Picking a person writes 1 or 2, and
  the retirement engine already read 0 as person 1, so no RMD moves.
- **One display name, one helper, and the bank's name stays the subtitle.** `accounts.display_name`
  is what `networth.account_label()` returns and what every page prints; `name` remains the
  provider's string so a rename never destroys where the account came from. No live account is
  renamed by the migration: guessing a name is worse than a bank's own ugly one.
- **Category groups are a second dimension, not a re-file.** Fifteen groups in Monarch's order,
  `categories.group_name` plus a `category_groups` table (the order lives in the table, not in
  the enum). The seed maps every shipped category by name and falls back on kind (income →
  Income, transfer → Transfers, else Other), writes only into a NULL, and never renames,
  re-parents or re-files anything. Archived categories keep their group.
