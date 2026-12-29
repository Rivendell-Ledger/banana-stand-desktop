# Recorded quote payloads

Fixtures for `tests/test_p7b_quotes.py`. They are payloads only — no household
data, no keys.

| file | source | recorded |
|---|---|---|
| `yahoo_chart_MGK.json` | `GET query1.finance.yahoo.com/v8/finance/chart/MGK?interval=1d&range=1d` | 2026-12-29, live from the household host |
| `yahoo_search_MGK.json` | `GET query1.finance.yahoo.com/v1/finance/search?q=MGK&quotesCount=6&newsCount=0` | 2026-12-29, live from the household host |
| `stooq_MGK.csv` | `GET stooq.com/q/l/?s=mgk.us&f=sd2t2ohlcv&e=csv` — **shape only** | 2026-12-29; this host gets a placeholder HTML page instead of CSV, so the row is written to the documented column order rather than captured |
| `nasdaq_quote_MGK.json` | `GET api.nasdaq.com/api/quote/MGK/info?assetclass=etf` — **shape only** | Nasdaq now refuses this host (no route), so the file keeps the documented response shape the parser was originally written against |

The two "shape only" files exist so the parser contract stays pinned; they are not
claimed to be a live capture.
