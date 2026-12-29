"""Portfolio presentation helpers."""
from __future__ import annotations

from app import portfolio


def test_holdings_are_grouped_by_account_with_subtotals():
    rows = [
        {"account_id": 1, "account_name": "Roth", "symbol": "SPY", "value_cents": 100, "gain_cents": 10},
        {"account_id": 2, "account_name": "IRA", "symbol": "NVDA", "value_cents": 200, "gain_cents": -5},
        {"account_id": 1, "account_name": "Roth", "symbol": "TSM", "value_cents": 50, "gain_cents": 1},
    ]
    groups = portfolio.group_by_account(rows)

    assert [g["name"] for g in groups] == ["IRA", "Roth"]
    assert groups[0]["value_cents"] == 200
    assert groups[1]["value_cents"] == 150
    assert groups[1]["gain_cents"] == 11
    assert [r["symbol"] for r in groups[1]["rows"]] == ["SPY", "TSM"]


def test_two_accounts_with_the_same_name_stay_two_groups():
    """The group key is the account, not its label (Z3-26)."""
    rows = [
        {"account_id": 7, "account_name": "Brokerage", "symbol": "SPY", "value_cents": 100, "gain_cents": 0},
        {"account_id": 9, "account_name": "Brokerage", "symbol": "QQQ", "value_cents": 300, "gain_cents": 0},
    ]
    groups = portfolio.group_by_account(rows)

    assert len(groups) == 2
    assert [g["account_id"] for g in groups] == [7, 9]
    assert [g["value_cents"] for g in groups] == [100, 300]


def test_group_by_account_on_an_empty_book():
    assert portfolio.group_by_account([]) == []


def test_quote_payloads_are_parsed_into_cents_and_names():
    from app import quotes

    assert quotes.price_cents("$1,234.50") == 123450
    assert quotes.price_cents("N/A") is None
    assert quotes.price_cents("33.315") == 3332

    rows = quotes._search_rows(
        {"data": [
            {"symbol": "aapl", "name": "Apple Inc. Common Stock", "asset": "STOCKS"},
            {"symbol": "SPY", "name": "SPDR S&P 500 ETF", "asset": "ETF"},
            {"symbol": "IXIC", "name": "Nasdaq Composite", "asset": "INDEX"},
            {"symbol": "AAPL", "name": "duplicate", "asset": "STOCKS"},
        ]},
        5,
    )
    assert rows == [
        {"symbol": "AAPL", "name": "Apple Inc. Common Stock", "kind": "stock"},
        {"symbol": "SPY", "name": "SPDR S&P 500 ETF", "kind": "etf"},
    ]

    quote = quotes._quote_row(
        {"data": {"symbol": "aapl", "companyName": "Apple Inc. Common Stock",
                  "primaryData": {"lastSalePrice": "$350.95"}}},
        "AAPL", "stock",
    )
    assert quote == {"symbol": "AAPL", "name": "Apple Inc. Common Stock",
                     "price_cents": 35095, "kind": "stock"}
    assert quotes._quote_row({"data": None}, "AAPL", "stock") is None
