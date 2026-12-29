# Decisions

One line per judgment call. The desktop tree gained this file at Stand 2.0.1 P0 — the live
server tree's log is the long one (`/root/banana-stand/DECISIONS.md`); everything that touches
shared code is recorded in both.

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
