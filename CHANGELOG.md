# Changelog

Plain language, newest first. This file describes what changed for the person using
the app; it contains no household data.

## 2.0.2 — fix release

Three things the Monarch import turned up, plus the first round of Zach's notes from
using 2.0.1.

- **Rules that rename or review.** The rule builder could already say "rename this
  merchant", "mark reviewed" or "set the owner", but the table it saves into only
  accepted the four older action types, so saving one of those rules failed and the rule
  was lost. Existing rules are untouched — same ids, same order, same priorities — and
  the three kinds can be created and run again.
- **More of the balance history.** Accounts that Monarch reports but that the Stand only
  knows as closed/history-only accounts now take their balance history too. Nothing that
  already had a balance was overwritten and nothing was created; the import stays one
  undo away.
- **Net worth back to late 2024.** Net worth was a snapshot series starting in November
  2026, so the imported balances before that had nowhere to show. The chart now draws
  that earlier stretch as a **dashed, lighter line** built from the account balances,
  with a legend that says so and a switch to hide it. Accounts with no balance history
  (a house, a wallet, a plan) are held at their known value across that stretch, which is
  exactly why the line is labelled estimated. Recorded snapshots stay solid, the solid
  part is the same line as before, and no figure elsewhere moved: the net worth hero, the
  dashboard card and the accounts hero still read the latest real snapshot.
- **The dashboard is yours; its controls live in Settings.** The Customize button and the
  stray `?` are gone from the dashboard header. **Settings › Dashboard** now holds
  Customize layout (which opens the dashboard in edit mode with a Done bar), the card
  gallery, reset-to-default and a link to the notification thresholds. On a phone, where
  every card is already full width, the S / M / L sizes and the drag handle are hidden
  instead of doing nothing.
- **Hints, where the shortcuts are.** The keyboard map has a labelled **Hints** button in
  the global header (an icon-only button with a screen-reader label on a phone). `?`
  still opens it.
- **One Retirement.** The Forecasting screen is retired: the sidebar says **Retirement**,
  `/forecast` and `/forecasting` redirect there, and the Your Future, Life Events and
  Can I afford this cards are gone from the page, the gallery and the copy. The planner's
  own tabs — Setup, Outlook, Year by year — are unchanged, and its numbers are untouched.
- **One pill, one metric.** Chart and time-frame selectors now share the same height,
  padding and label size across Accounts, Net worth, Reports, Cash Flow and Investments;
  the browser sweep fails a page whose pill group has mismatched heights or a clipped
  label.
- **Ask Dobby card removed** from the dashboard (the floating chat and the sidebar entry
  stay). A saved layout that still lists it loads without it and leaves no gap.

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
