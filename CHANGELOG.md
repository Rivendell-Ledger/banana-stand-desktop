# Changelog

Plain language, newest first. This file describes what changed for the person using
the app; it contains no household data.

## 2.0.1 — fix release

The 2.0 screens stay as they are. This release fixes what the QA pass turned up and
makes the price feed stop depending on a single vendor.

- **Prices keep arriving.** The quote service the Investments page and the manual-holding
  form use now tries three free sources in turn, one symbol at a time, instead of one.
  When the first source stopped answering this machine, four hand-kept ETFs froze at their
  last price and the ticker lookup returned nothing; both work again. A symbol that no
  source can price is reported, not guessed.
- **A price you can trust or see through.** A quote is stored as whole cents, and a reprice
  more than 40% away from the price already on file is not applied — it is flagged for a
  person to look at instead. A holding whose price is more than 3 days old now says
  "stale since <date>" on the Investments table rather than quietly looking current.
- **One navigation, not two.** The old Budget / Bills / Forecast / Goals bar is gone from
  those screens; the sidebar (desktop) and the tab strip plus drawer (phone) are the
  navigation, exactly as on every other 2.0 screen. The next-days **Forecast** screen,
  which is not in the sidebar, is one click from Cash Flow. Every old address still works,
  including `/budget/plan` and `/forecast`.
- **Windows installer** rebuilt at 2.0.1, with the same per-user install and the same
  data folder, so upgrading keeps the ledger, the encryption key and the bank connections.

## 2.0 — the rework

- Ten screens on one ledger, laid out like the money: Dashboard, Accounts, Transactions,
  Cash Flow, Reports, Budget, Recurring, Goals, Investments, Forecasting.
- Every month's income and spending is one number, computed in one place, and the same on
  every screen that shows it.
- Transactions workspace: day grouping, saved views, a details drawer, two-pane filters,
  tags, splits, attachments and an import from Monarch's CSV export.
- Budget with rollover and a pace marker; Cash Flow with a projection; Reports with a
  Sankey, a donut and a treemap; Recurring with a calendar; Goals with pace; Investments
  with a backtested comparison, the options desk and bitcoin; Forecasting with life events.
- Settings becomes a routed area; a command palette (`Ctrl`/`Cmd`+`K`), light and dark
  themes, and a privacy mode that hides every amount and is stored with the account.

## Before 2.0

The 1.x line was the single-household ledger: accounts, transactions, budget, net worth,
portfolio, retirement and bills. Its addresses still resolve in 2.0.
