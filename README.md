# The Banana Stand

A local-first household finance app. Budgets, cash-flow forecasting, net worth, portfolio and
option tracking — in one desktop app talking to a SQLite file on your own machine.

No cloud account. No subscription. No telemetry. Your bank credentials and your data stay on your
computer.

> *There's always money in the banana stand.*

**Status:** 2.0.3. The Windows installer is built and tested; macOS and Linux run from source and
are not yet packaged. What changed in each release is in [CHANGELOG.md](CHANGELOG.md).

---

## What it does

Ten screens, one ledger. Every address from before 2.0 still resolves, and the numbers on one
screen are the same integer cents on every other.

- **Dashboard** — the day's money in cards you can arrange and hide, a needs-attention tray, and a
  month recap.
- **Accounts and net worth** — every balance grouped by type with a net-worth hero, a data-health
  card that says which bank is behind, and the net-worth page it grew out of. When the household
  has balance history older than its first snapshot, the chart draws that stretch as a dashed,
  lighter *estimated* line (derived from the balances, untracked assets held flat) with a switch
  to hide it; recorded snapshots stay solid.
- **Transactions** — day-grouped with running totals, search, saved views, a details drawer,
  two-pane filters, tags, splits, attachments, bulk edit and soft delete with restore.
- **Cash Flow** — month, quarter or year: income up, expenses down, a net line, and the current
  month projected rather than presented as finished.
- **Reports** — cash flow (Sankey), spending and income, grouped by category, group, merchant, tag
  or account, as a donut, line, treemap or table, with saved reports and CSV export.
- **Budget** — monthly envelopes per category with rollover, a pace marker, unbudgeted categories
  one click away, a sticky "left to budget" panel, and month / year / decade views.
- **Recurring** — bills and income by month or calendar, what is paid and what is left, review for
  newly detected merchants (and a way to say no).
- **Goals** — save up and pay down, with the pace shown against the calendar.
- **Investments** — holdings, backtested performance against a benchmark, the options desk and
  bitcoin (sats, priced live).
- **Forecasting** — the retirement planner plus life events you can switch on and off.
- **Import from Monarch** — its transaction CSV and balances file, with account and category
  mapping, a dry run, one undoable batch, and an import history.
- **Bank sync (optional)** — connect banks through Plaid using your own developer keys. Each user
  brings their own; the app never ships or brokers credentials. CSV import and manual entry work
  without Plaid.

Settings is a routed area (Profile, Display, Notifications, Security, Household, Members,
Preferences, Institutions, Categories, Merchants, Rules, Tags, Data, About), and there is a
`Ctrl`+`K` command palette, keyboard shortcuts on the ledger, light/dark themes and a privacy mode
that hides every amount without touching the database.

**Screenshots are deliberately not part of this repository.** A screenshot of this app shows a real
household's balances, merchants and account numbers; the visual QA images live outside the tree.

## Install

### Windows

Download `BananaStandSetup.exe` from the [Releases](../../releases) page and run it. It is a
per-user install — no administrator password. Windows SmartScreen may warn because the installer is
not yet code-signed: choose **More info → Run anyway**.

For a scripted install or upgrade, use Inno Setup's silent switches:
`BananaStandSetup-2.0.3.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS`. An
upgrade only replaces program files; the data folder is never touched. The full list, and the silent
uninstall, are in [SETUP-WINDOWS.txt](SETUP-WINDOWS.txt).

The app starts a small local server and opens in your browser at `http://127.0.0.1:8093`. A banana
icon stays in the system tray; closing the window hides it there.

See [SETUP-WINDOWS.txt](SETUP-WINDOWS.txt) for the step-by-step, including Plaid, the recovery kit,
phone access on your own Wi-Fi, updates and uninstall.

### From source (Windows, macOS, Linux)

Requires Python 3.11 or newer.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python run_banana_stand.py
```

Or use the Makefile:

```bash
make install    # venv, dependencies, runtime directories
make run        # http://127.0.0.1:8093
```

On first run you are sent to `/setup` to create your household and owner account. That page exists
only while the users table is empty.

## Bank connection (optional)

1. Create a developer account at [dashboard.plaid.com](https://dashboard.plaid.com) and choose
   **Personal use**.
2. Open **Developers → Keys** and copy the Client ID and the production secret.
3. Paste both into the app's **Connect your banks** screen. They are verified with Plaid before being
   stored, then encrypted at rest with a key generated on your machine.

Plaid's free Trial allows a limited number of bank connections, and those slots are permanent —
reconnect an existing bank rather than adding it twice.

## Recovery kit

On setup you are prompted to create a **recovery kit**: one small text file encrypted with a
passphrase you choose. Store it somewhere other than the computer running the app, and keep the
passphrase separate from the file. Without the kit, losing the machine means re-linking every bank.

`KitDoctor.exe` ships next to the app for diagnosing kit problems — `check`, `inspect`, `reexport`,
`restore`. It never prints the key or your secrets.

## Where your data lives

On Windows: `%LOCALAPPDATA%\BananaStand`

```
data\      the ledger database (SQLite)
backups\   nightly snapshots
secret\    the encryption key
logs\      desktop.log, app.log
```

Move the whole folder to move the installation; the recovery kit is deliberately kept separate,
because a file containing both the database and its key protects nothing.

Updates replace program files only. The ledger, backups, encryption key and Plaid credentials are
untouched, and bank connections stay linked.

## Security posture

- Argon2id password hashing (64 MB, 3 passes, 4 lanes).
- Opaque session tokens; only the SHA-256 hash is stored. HttpOnly, SameSite=Lax, 30-day rolling
  expiry, Secure cookies in production.
- CSRF double-submit on every POST; strict CSP with no inline scripts or styles.
- Login throttling: five failures per IP and email per 15 minutes.
- Binds `127.0.0.1` by default. LAN access is opt-in, off until you turn it on.
- Bank tokens encrypted with a per-installation key; database, backups and key file are mode 600.
- No telemetry, no third-party scripts, no CDN.
- **Update check is off by default.** If you turn it on in Settings, the app makes one
  unauthenticated request to GitHub's public release API every six hours to read the newest version
  number. It sends no account, no identifier and nothing about your ledger. Offline failures are
  silent.

See [SECURITY.md](SECURITY.md) for how to report a vulnerability.

## Tests

```bash
.venv/bin/python -m pytest -q          # everything, one edition (EDITION=home|desktop)
make test-all                          # both editions, serially
```

The suite covers first-run setup, CSRF and session handling, money parsing, net worth math,
transaction writes and search, Plaid linking with encrypted tokens, the rule engine and CSV import,
envelopes and rollover, recurring detection and forecasting, portfolio math, reports, goals, alerts,
verified backups and the desktop launcher. It also reconciles every month in a three-year ledger
across Cash Flow, Reports, Budget, the Transactions summary and the Sankey, and asserts that every
route requires a session and every writer a CSRF token.

### Browser pass

`make gui-qa` drives headless Chromium through every page at 1440, 1024 and 390 px in light and
dark, in both editions, and fails on a console error, a CSP refusal, a horizontal overflow or a
money figure that privacy mode left legible. It runs against a **copy** of a database:

```bash
make gui-qa BANANA_GUI_DB=/path/to/copy.db BANANA_GUI_KEY=/path/to/fernet.key
```

Screenshots, when you ask for them with `BANANA_GUI_SHOTS`, land outside the tree.

## Layout

```
app/            FastAPI application, templates, static assets
desktop/        tray icon, launcher, scheduler, Windows build helper
migrations/     numbered SQL, applied in order
tests/          pytest suite
assets/         installer and app icons
kit_doctor.py   recovery-kit diagnostic CLI
BananaStand.spec / BananaStand.iss    PyInstaller and Inno Setup definitions
```

## One codebase, two editions

The same tree ships two products, chosen at runtime — never a fork:

| | `BANANA_EDITION=desktop` (default) | `BANANA_EDITION=home` |
|---|---|---|
| who | a household installing the app | this household's always-on server |
| first run | setup wizard, recovery kit, bank keys in-app | the household already exists; Plaid keys come from the environment |
| updates | in-app updater + Windows installer | `git` + systemd, `make deploy-home` |
| network | LAN address panel, in-process scheduler | tailnet bind, systemd timers |
| recovery kit | yes | yes (a second copy of the token key) |

`app/config.py` derives every switch (`config.features()`); templates branch on a switch,
never on the edition name, and a route that belongs to the other edition answers 404.
Money, migrations, security and the ledger are identical in both.

The suite is one suite: CI runs all of it twice, once per edition (`home_only` /
`desktop_only` markers cover the few surfaces that exist in only one product).

### Private extensions

Nothing household-specific is committed here. `app/ext/` holds extension packages that are
deployed into a checkout at release time (the loader is `app/extensions.py`; it reads
`BANANA_EXTENSIONS`, and the folder is `.gitignore`d). A home deployment copies one in with
`make deploy-home`; an empty `app/ext/` is the normal state of a fresh clone and of the
Windows build.

## License

MIT — see [LICENSE](LICENSE).

"The Banana Stand" is a working name and may change before the public release.
