# Changelog

Plain language, newest first. This file describes what changed for the person using
the app; it contains no household data.

## 2.0.7 — Five fixes, mostly on a phone

The ledger's controls fit a phone now, and cheque numbers are no longer offered as vendors.
No figure changed.

- **The back-to-top circle is just an arrow.** The striped awning band across the bottom of
  the disc read as stray vertical bars inside the circle, so it is gone: a plain banana-yellow
  button with one up-arrow, wherever it appears.
- **The Summary button says what it does.** The Transactions toolbar's summary control is a
  side-panel icon with the label "Summary" instead of a bar-chart glyph that read as "Chart".
- **The Summary card works on a phone.** Below the two-column width the summary is a card at
  the top of the list, closed until you ask for it — it used to open at the bottom, a thousand
  rows below the button that toggles it, which made the button look dead. The X closes it, and
  the button now opens and closes whatever the current screen needs.
- **The Filters dialog fits a phone.** On Transactions and Cash Flow the filter dialog stays
  inside the screen (a sideways phone included), the list scrolls inside the dialog, and the
  Apply/Clear buttons stay pinned at the bottom instead of being painted over by a long list.
- **Cheque numbers are not similar vendors.** The "might be the same vendor" suggestions no
  longer offer "Check #1402" against "Check #1403", a bare number, or a generic word like
  "Payment" — every cheque is a different payment. Nothing is renamed, merged or deleted; only
  the suggestions change, and a real variant ("Corner Coffee" / "Corner Coffee Shop") still
  appears.

## 2.0.6 — The circle moves into the sidebar

The back-to-top button sits in the sidebar on desktop.

- **The back-to-top circle sits in the sidebar.** On a desktop it is in the empty space
  under Retirement and above Settings, centred in the column, instead of floating over the
  bottom-left corner of the page. It still appears only once you have scrolled down, and a
  phone or tablet keeps the floating button exactly where it was.

## 2.0.5 — Performance draws

One line, put right: the Performance series on the dashboard's net worth card and on the
Net worth page now draws instead of asking for prices it could not show. No figure changed.

- **Performance draws on the Dashboard and Net worth page.** The pill on the net worth card
  and on Net worth showed only a note about caching; it now draws the same line
  Investments → Performance draws, for every range from 1W to All. Those two screens read
  the cached closes only — they never wait on a quote — and the card's readout says how far
  the line has moved over the range.

## 2.0.4 — Quieter screens

A reading release: less explaining on the page, and four things that looked wrong put
right. No figure changed.

- **The dashboard reads faster.** A card's header is its name — no grey line under every
  title. "Your month in money" keeps the month's spend, the top categories, the biggest
  change and the largest transaction, without the two note lines under the figure that
  repeated them. Retirement keeps its figure and the way into the plan.
- **The recap sits beside Retirement.** It is two-thirds of a row now and Retirement is
  the third, so the bottom of the dashboard is one row instead of two. Resize a card and
  the recap re-flows to fit its width — one column on a phone, two at two-thirds, four
  across at full width — so nothing overlaps at any size.
- **The header's icons line up.** Hints, the bell, the privacy eye and the light/dark
  switch are one row of one size, and the unread count is a small badge on the bell's
  corner instead of a pill that covered the bell.
- **No more stray block on the cash-flow chart.** In a month that spent more than it
  earned, the "From savings" ribbon was drawn twice and the second copy ran past the
  bottom of the chart as a green rectangle. It is drawn once.
- **Budget: income is its own table.** Income and Expenses are two tables now, each with
  its own header. Income lists every income line once; when there is more than one, a
  single *Total income* row carries the plan. A household with one income line sees that
  line and no total repeating it. Click the planned figure to change it, exactly as
  before.
- **Investments.** The paragraph under the backtested chart is gone. Each chip still says
  how old its last close is, and a benchmark with no history still reads "no data".

## 2.0.3 — Accounts, reorganised

The Accounts section now has five tabs — Overview, Accounts, Investments, Debt, Connections —
so the portfolio is one click from the section instead of a detour through the credit-card
payoff history.

- **Overview** — the net-worth hero, its chart (with the estimated history), the accounts by
  type and the summary. The ledgers and the long lists moved to their own tab.
- **Accounts** — the full list, grouped by type, with filters, search, sort, edit and add.
- **Investments** — its own tab. Holdings, the backtested comparison, allocation, options and
  bitcoin were always here; they were just hard to find.
- **Debt** — the cards, the loans and the payoff history, plus the way into the payoff
  planner. The payoff history is a destination now, not a doorway.
- **Connections** — which banks feed the sheet, what is stale, the data-health detail and the
  recovery kit. It is read-only: nothing here ever re-links a bank on its own.
- Every old address still lands on the tab that owns it: `/portfolio`, `/performance`,
  `/accounts/credit-cards` and every `/accounts?...` deep link.

**One net worth chart.** The Dashboard card, the Accounts Overview and the Net worth page now
draw the same chart from the same data: the same range pills (1W 1M 3M 6M YTD 1Y 2Y All), the
same crosshair with a date-and-value tooltip, the same series picker, the same dashed estimated
segment and its switch. The dashboard card's controls were dead before; they work now, by
pointer and by keyboard.

**Net worth back to the start of the ledger.** The estimated line no longer stops at the first
balance row. Before it, each account's balance is stepped backwards from its first recorded
balance through its own transactions, measured against the real balances where the two overlap,
and only drawn for the accounts that pass. Investments, property and anything without a
transaction flow are held flat and labelled as such. Nothing is written to the database and no
current figure moved.

**Pills.** Every selector is the same segmented control: one height, one padding, one selected
state, and a browser check that fails a page whose pills disagree or clip a label.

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
