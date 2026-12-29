# Decisions

One line per judgment call. The desktop tree gained this file at Stand 2.0.1 P0 — the live
server tree's log is the long one (`/root/banana-stand/DECISIONS.md`); everything that touches
shared code is recorded in both.

## Accounts and Investments (P4a, Stand 2.0.1) — 2026-12-29

- **The Accounts sheet groups by account TYPE, not by bank.** Monarch's card is the type
  (Cash, Credit cards, Loans & mortgage, Investments, Retirement, Crypto, Real estate,
  Other), and the summary panel and the hero are built from those same buckets. The
  institution did not disappear — it is the row's subtitle and the letter badge — but a
  balance sheet that lumped a checking account and a mortgage under one bank could not
  answer "how much cash do we have". `acctviews.group_for` is the one mapping, so a type
  can never sit in two cards or silently vanish; a type nobody mapped lands in "Other".
- **The cards partition the hero.** `total_cents` counts only the accounts in net worth, so
  the asset cards add up to the hero's assets and the liability cards to its liabilities.
  An excluded account still appears in its card (that is where you go to put it back) and
  its money is reported separately as `excluded_cents`, never folded into the total.
- **Hiding is not archiving.** `accounts.hidden` (migration 025) takes an account out of
  the list; `archived_at` takes it out of net worth. Conflating them would mean a hidden
  credit card silently stopped counting — the two words promise different things.
- **The net-worth attribution is anchored on the snapshot and states its residual.**
  Market moves (balance change on investment/retirement/crypto accounts), contributions &
  paydown (the period's transactions on cash/card/loan accounts), new accounts, removed
  accounts, then **adjustments = the snapshot delta minus everything above**. The last row
  is the point: a manual revaluation, an archived account or a feed that missed rows has to
  land somewhere, and the card says so instead of scaling the other lines to fit. Market
  and cash-flow rows carry an `estimated` chip because a contribution made inside a
  brokerage is not separable from price.
- **A baseline needs a balance recorded near it.** `acctviews.base_balances` ignores rows
  older than three days. The nightly job writes one row per account per day, so a stale row
  means the account had already left the sheet; without the window an archived duplicate
  came back as "closed account −$238k" *and* "adjustments +$235k" — two big bars that
  cancelled out and explained nothing. New accounts are decided the same way: the books had
  never seen a balance before the window (`MIN(as_of_date)`), not by `created_at`.
- **The hero's "Performance" line is the portfolio's own backtest, and it is optional.**
  Net worth / Assets / Liabilities come from the snapshot series; Performance is
  `performance.curve` — the same line the Performance tab draws — and with no cached closes
  the card says so instead of drawing a flat line. That fetch happens only on an explicit
  request (the Performance tab); every other load reads the cache and warms it in a
  background thread (`investing.warm`). A page that is opened all day must not block on a
  quote request per symbol.
- **The comparison chips never invent a benchmark.** SPY (S&P 500), the Nasdaq Composite
  (US stocks) and BND (US bonds) are read from `market_bars`; a symbol with no cached
  closes renders "no data", and a series older than a week says which date it closes to.
  The card is labelled "backtested with today's holdings, priced backwards" in the same
  words the Performance tab uses.
- **The allocation ring shows long value only.** A short position is a negative slice, and
  a negative `stroke-dasharray` is invalid CSS — Chrome painted a full ring in the last
  segment's colour. The ring is long positions, the short total is a labelled line under
  it, and the page's total above still includes it. A bucket with no sector data is
  "Unclassified", stated with the count, rather than a guessed sector from a ticker.
- **`/investments` is the page; `/portfolio` and `/performance` are aliases.** Both redirect
  (301) and keep their query string, so bookmarks, Plaid's post-link redirects and every
  POST endpoint under `/portfolio/*` still work. Performance, the Options desk and Bitcoin
  are in-page tabs; every panel is server-rendered in the document (the retirement page's
  pattern) so a tab link works with no JavaScript and a test can assert any panel.
- **Institutions is one card per connection.** Status, last sync, the accounts it feeds by
  name, Refresh (the existing per-Item sync) and Update (Plaid update mode, which never
  spends an Item slot). Nothing on the page re-links automatically; the fix path is a
  button, not a background job.
- **"Unsorted income" is money, not an error.** An income row with no category used to
  print "Uncategorized" with a question-mark emoji under the Income section, which read as
  a filing mistake. It keeps its rows and its total and gains a name that says what it is,
  plus a link into the ledger filtered to `category_id=none&kind=income`.
- **The Dashboard's banners are one stack.** Each `.alert-strip` carried its own bottom
  margin *and* the page's sibling rhythm, so two strips sat 28px apart and read as a
  doubled gap. They live in `.banner-stack` (one 8px gap) now.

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

## P4b — Recurring, Goals, Forecasting (app 1.28.0)

- **A schedule is not a ledger.** Recurring's tiles read the schedule (confirmed rows × their
  occurrences), and its "paid" state comes from `recurring.occurrence_paid()` — the one matching
  rule the budget/forecast already use. No spend figure on the page is a spend total; the
  page says so and names the month's expense budget beside it. This is why Recurring cannot
  double count with Cash Flow, and the reconciliation test asserts the schedule total is
  unchanged by the ledger row that settles it.
- **`/recurring` and `/forecasting` are real pages now.** `/bills` and `/retirement` keep every
  route, form and POST they had; the 2.0 names render the new screens and 302 nothing. One
  handler serves `/retirement` and `/forecasting`, so the planner cannot drift between them.
- **Paid and skipped are facts about one occurrence.** `recurring_marks` carries `paid`
  (settled by hand) and `skipped` (this month does not count) per due date. The schedule row is
  never rewritten, so next month is untouched. A skipped occurrence stays visible in Completed
  with its own chip and leaves every tile — it is neither income nor expense this month.
- **Overdue is its own group.** Past, unpaid, not skipped. Folding it into "Upcoming" shipped a
  heading that promised the future above 26 stale bills.
- **A goal's amount is money that is really there**: contributions + earmarked balances −
  spending linked to the goal. `goal_allocations` never moves an account's balance; `allocate()`
  refuses to earmark more of an account than it holds, so two goals can never both claim the same
  dollar. A pay-down goal's amount is `start_cents − |current balance|`; the liability's own
  balance stays the source of truth (P0 sign convention: liabilities are positive magnitudes).
- **Pace decides status, and the tick is the plan.** `pace_pct` is the straight line from the
  goal's creation to its target date; status is Completed / On track (≥ pace) / At risk (within
  5 points behind) / Behind (more). No target date means no pace, and the card says
  "No deadline" instead of inventing one.
- **Life events are cash-flow rows on a copy of the plan.** `scenario_plan()` deep-copies the
  saved plan and appends the enabled events to `plan["adjustments"]` (plus a retire-age shift for
  a Retire event). The engine is untouched, and a projection with zero enabled events is the
  baseline byte for byte — a test asserts it. The slider is a view (`?retire_age=`/`?end_age=`),
  never a save.
- **The house is cash flow, not equity.** A Buy-a-home event adds the down payment in its year
  and the amortised payment after it; the projection does not add the home's value to net worth,
  and the afford card says so. Payments are standard amortisation in integer cents.
- **Scenario income is not taxed as income.** An Income-change event reduces spending in the
  engine; it never enters AGI, so the page labels the events "cash-flow changes", not salary.

## P5 — Dashboard and extras (app 1.29.0)

- **The Dashboard is Home.** `/` renders the card grid and `/dashboard` still redirects to it;
  every block the old Home page carried is a card (net worth, this month's spend with the pace
  curve, coming up, portfolio value, the pending queue, getting started). Nothing was deleted to
  make room for the grid.
- **The arrangement is a row, not a browser setting.** `dashboard_layout.layout_json` is one row
  per user, validated against the card registry on every read: an unknown key is dropped, a
  missing card is appended at its default size. That is what lets a new card ship without
  rewriting anyone's layout, and a second browser opens the same dashboard.
- **Sizes are spans of a 12-column grid.** s=4, m=6, l=12; under 1120px an s card takes half a
  row, under 720px every card is full width in DOM order. One saved layout answers 1440/1024/390
  — there is no per-breakpoint arrangement to keep in sync.
- **Cards in a row share the row's height.** A short card stretches its surface instead of
  leaving a hole, and its footer link is pinned to the bottom (`margin-top: auto`). The first
  build used `align-items: start` and the gap under Budget read as a broken column.
- **A tray dismissal sticks to a number, not to a category.** `tray_state.signature` is the
  count (or amount) at dismissal; the item returns when the number moves. "I know about these
  five" is not "never tell me about a hundred". Snooze is a date; both are DB rows per user.
- **The tray links to the ledger's own predicate.** `?uncategorized=1` is a real filter in
  `txns._where` (NULL category *or* the system Uncategorized row), so the count on the tray and
  the rows on the page cannot disagree. `category_id=none` only covers the first half.
- **The recap is spend.py, including the comparison.** Spend, top categories, the biggest swing,
  the savings rate, the no-spend streak and the largest charge all read the same month totals
  every other page reads; the largest merchant is rendered on screen and nowhere else.
- **Notifications have one home for numbers and one for switches.** Toggles and the deposit /
  expense floors live in `notify_prefs`; the bill-due days and large-charge amount stay in the
  alert settings they already had, so the bell and Settings cannot quote two different numbers.
  Only the Settings form carries `notify_form=1`; an older caller posting the three numeric
  fields cannot switch every stream off by omission.
- **One event, one bell item.** Every threshold event is inserted into `notification_log` under a
  dedupe key built from the transaction id (or the day, for the review reminder), so re-reading
  the same bank page cannot ring twice. Delivery is **in-app only** — there is no email or push
  transport, and the page says so instead of drawing dead toggles.
- **The shortcut map is one global handler.** `g` then a key navigates, `/` opens the palette,
  `n` starts a transaction, `?` opens the map except on the ledger where P2's help card owns it,
  and any input focus pauses the lot. There is no second keymap per page.

## Import from Monarch (P6)

- **The import is a ledger, never a balance.** A mapped live account keeps exactly the balance Plaid
  last wrote; the imported rows add history behind it. The Accounts data-health card already says
  "transactions behind balance" when the ledger drifts, and that note is the honest read after a
  history import — do not recompute a live balance from imported rows.
- **A "history-only" account is archived on purpose.** For a Monarch account the Stand no longer has,
  the wizard creates an account with `history_only = 1`, `archived_at` set, `include_in_net_worth = 0`
  and `include_in_budget = 0`, and balance 0. Its rows stay in the ledger (they are the history), but
  the account holds no money, so net worth and safe-to-spend cannot move.
- **Dedupe is account + amount + effective date within ±3 days, one to one, closest date first.**
  A matched row is never re-imported; it may only *enrich* fields the Stand leaves empty (notes, tags,
  owner, reviewed). Category, amount, date and every other Stand edit always win. Monarch's row Id is
  hashed into `monarch_import_rows.row_hash`, so running the same file twice imports nothing twice —
  the second run reports "already imported".
- **Monarch's transfer categories become transfer rows.** `Transfer`, `Credit Card Payment`,
  `Balance Adjustments`, `Savings` and, by the same logic, `College Savings`, `Investing` and `Bitcoin`
  default to transfer handling: a 529 contribution is money moving between the household's own
  pockets, not spending. The mapping screen shows it and any category can be re-mapped before the
  preview.
- **An imported category is `manual`.** Monarch's category is the household's own choice, so the rules
  engine must not re-file it (the P2 rule: `manual` rows are sacred). Rows imported with no category
  are `import`, and rules can categorise them.
- **One transaction, one batch, one undo.** `import_batches.kind = 'monarch'` carries the counts and a
  payload; `monarch_import_rows.before_json` records what an enrichment changed. Undo deletes exactly
  the rows the batch created, replays the recorded before values only for the fields it wrote, and
  removes an account/category/tag it created that nothing points at any more. It never touches a row
  the household edited afterwards.
- **The balance-history CSV only fills gaps.** A row is written only when that account has no balance
  on that date, and for a bank-synced account only when the date is *before* the bank's first recorded
  balance. A file whose header is not `Date, Balance, Account` is skipped with the reason shown, not
  guessed at.
- **No scan, no flood.** The import never runs recurring detection: after years of history every
  merchant looks like a pattern. Detection also now requires a cadence to have continued inside the
  last 120 days (`recurring.RECENT_DAYS`), so old history cannot resurrect a bill that stopped.

## Release 2.0.1 (P7b) — 2026-12-29

- **One quote vendor is not a source.** `app/quotes.py` walks Nasdaq → Yahoo (chart v8) → Stooq
  (CSV) per symbol and keeps the first usable answer. Nasdaq stopped answering this host at all
  (no route), which froze four hand-kept ETFs and emptied the ticker lookup; a network failure now
  marks that provider down for the rest of the refresh (one timeout, not one per position), while a
  404 only means "that vendor does not list it". `quote()` takes an optional `Run` so a single form
  lookup and a batch reprice share the walk. **Yahoo's v8 chart endpoint works from here; v7 quote
  (401) and the crumb handshake still do not.**
- **A suspect price is not applied.** A reprice more than 40% away from the stored price is flagged
  (`quotes.suspicious`) and left alone — the row keeps its old price and gains a "stale since
  <date>" chip once the price is older than three days. A bad print silently moving a holding is
  worse than a stale one, and the marker makes the staleness visible instead of plausible.
- **The price's age is part of the price.** `portfolio.holdings()` carries `price_age_days` /
  `price_stale` (3 days) and the Investments table prints the chip on that row; the drawer and the
  account subtotal keep using the stored price, because hiding it would understate a real position.
- **Plan screens keep one navigation.** The Budget / Bills / Forecast / Goals `.subnav` was page
  chrome that repeated the sidebar; it is removed from all four (and from the recurring form), so
  those screens navigate exactly like the rest of 2.0 — sidebar at ≥1024 px, tab strip plus drawer
  below. `/bills`, `/forecast`, `/goals`, `/budget/plan` and `/recurring` all still resolve.
- **The cash forecast keeps an entry point that is not the sidebar.** `/forecast` (next N days of
  confirmed bills) is not one of the ten nav items, so Cash Flow's header carries one ghost
  "Forecast" link. Without it, removing the bar would have orphaned a working screen.
- **2.0.1 does not re-announce 2.0.** `WHATS_NEW_KEY` stays "2.0"; the release-note page names the
  running version and lists the fix-release changes under the 2.0 notes instead of starting a new
  announcement. `CHANGELOG.md` carries the plain-language history.

## Final QA gate (P7a) — 2026-12-29

- **A month's money is one number, and a test now proves it for every month.** Cash Flow, Reports
  (all three tabs), the Budget's actuals (table rows plus the stated remainder), the Transactions
  summary with the month filter, the Sankey and the dashboard card all come from `spend.totals`.
  `tests/test_p7a_reconciliation.py` seeds thirty months and compares them month by month, then
  checks that each year and the all-time figure equal the sum of the months. A new screen must use
  `spend`, not its own SQL, or this test is where it fails.
- **A settings column clips, it does not pan.** `.set-body` is a grid whose single track is
  `minmax(0, 1fr)` with `overflow-x: clip`: the widest child on a settings page (the merchants
  table) used to size the track to its own max-content and push the whole card past the viewport.
  The table scrolls inside `.tbl-wrap`; the page does not move sideways on a phone.
- **A merchant regex is one unbreakable token.** `.rule-when` carries `overflow-wrap: anywhere`,
  or a 200-character pattern runs off the card and the page becomes horizontally scrollable.
- **Privacy mode veils every figure, including ones JavaScript writes.** The split editor's
  "Lines total −$134.86" was a bare text node; it is now a `.mny` span like every server-rendered
  amount. The GUI sweep scans every page for money text outside the veiled selectors, so a new
  client-side amount has to use the class.
- **`/networth` and `/cashflow` are aliases, not 404s.** The spelling people type and old links
  carry both resolve (301) to `/net-worth` and `/cash-flow`; `/dashboard`, `/portfolio`,
  `/performance` and `/budget/plan` keep their existing redirects. Every old URL is asserted by the
  GUI sweep, so a rename cannot silently delete an address.
- **The release note is a read receipt.** `/whats-new` is plain-language notes for 2.0, linked from
  Settings › About and shown once in the bell. Opening it writes `settings.whats_new_seen =
  config.WHATS_NEW_KEY`; the key is the release family ("2.0"), not `VERSION`, so a 2.0.1 fix
  release does not re-announce 2.0. It is the one GET that writes, and only a settings row.
- **The security sweep is generated from `app.routes`.** `tests/test_p7a_security.py` fails when a
  route answers an anonymous GET, when a writer's source lacks `csrf_ok(` (the Plaid webhook is the
  single, named exception and is proven to reject an unsigned body), and it repeats the IDOR set:
  a second household cannot read or write the first one's attachments, views, rules, tags, goals,
  events or import batches.
- **The GUI sweep measures the content column, not the document.** `document.body.scrollWidth` and
  the non-fixed descendants are what a phone can pan; `documentElement.scrollWidth` also counts
  off-canvas chrome (the drawer, the chat panel) and would fail every page. Truncated labels with an
  ellipsis and `sr-only` text are counted separately and are not defects.
- **The ~$195k net-worth drop on 2026-12-01 → 12-04 was the market.** All three bitcoin accounts
  re-priced by the same −25.93% (60,103.89 → 44,517.76 per BTC) with their satoshi quantities
  unchanged; crypto accounts account for −$197,715.94 of the −$195,691.22 move, the rest being small
  brokerage/retirement moves and a checking deposit. No account changed its net-worth inclusion. The
  app stored what the price feed said, and the drop is recorded, not corrected.
