"""Unit tests for arf.cio_book and CIO loop book integration."""
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from pydantic import ValidationError

from arf.agent.cio_loop import build_cio_decision_packet, evaluate_thesis_watchdog
from arf.agent.schemas import DecisionAction
from arf.cio_book import (
    DEFAULT_CIO_BOOK_PATH,
    CIOBook,
    book_custom_kills,
    book_held_tickers,
    book_watch_tickers,
    load_cio_book,
    reset_cio_book_cache,
    resolve_cio_book_path,
)
from arf.db import init_db, upsert_forecasts, upsert_snapshot


def test_default_cio_book_validates_cleanly():
    from arf.cio_book import evaluate_portfolio_mtm, get_portfolio

    book = load_cio_book(DEFAULT_CIO_BOOK_PATH)
    assert book is not None
    assert len(book.portfolios) == 2
    assert len(book.watchlist) >= 5

    held = book_held_tickers(book)
    watch = book_watch_tickers(book)
    assert len(held) == 13
    for tk in ("300308.SZ", "300502.SZ", "688111.SH", "002463.SZ", "688825.SH", "0700.HK"):
        assert tk in held
    assert "688008.SH" not in held
    for tk in ("MU", "GOOGL", "NVDA", "AVGO", "TSM", "VRT", "ORCL"):
        assert tk in held
    assert "LLY" in watch
    assert "RXRX" in watch
    assert "CRWV" in watch
    assert "ANT" in watch
    assert "SPCX" in watch

    cn = get_portfolio(book, "cn_hk_100k")
    us = get_portfolio(book, "us_10k")
    assert cn is not None and us is not None
    assert cn.inception_date == date(2026, 12, 21)
    assert us.inception_date == date(2026, 12, 21)
    assert cn.realized_pnl == pytest.approx(-1136.00, abs=0.01)
    assert len(cn.trade_log) == 2

    # Exact capital conservation at cost basis without injected FX rates:
    # unobserved cross-currency FX falls back to entry_fx (no phantom FX P&L).
    cn_mtm = evaluate_portfolio_mtm(cn, pd.DataFrame())
    us_mtm = evaluate_portfolio_mtm(us, pd.DataFrame())
    assert cn_mtm["summary"]["cost_invested"] + cn_mtm["summary"]["cash_reserve"] == pytest.approx(
        cn.initial_capital + cn.realized_pnl, abs=0.05
    )
    assert cn_mtm["summary"]["nav"] == pytest.approx(98_864.00, abs=0.05)
    assert cn_mtm["summary"]["open_unrealized_pnl"] == pytest.approx(0.0, abs=0.05)
    assert cn_mtm["summary"]["realized_pnl"] == pytest.approx(-1136.00, abs=0.01)
    assert cn_mtm["summary"]["unrealized_pnl"] == pytest.approx(0.0, abs=0.05)
    assert cn_mtm["summary"]["total_pnl"] == pytest.approx(-1136.00, abs=0.05)
    assert len(cn_mtm["trade_log"]) == 2
    assert us_mtm["summary"]["nav"] == pytest.approx(10_000.00, abs=0.01)
    assert us_mtm["summary"]["realized_pnl"] == pytest.approx(0.0, abs=0.01)
    assert us_mtm["summary"]["unrealized_pnl"] == pytest.approx(0.0, abs=0.01)
    assert us_mtm["summary"]["total_pnl"] == pytest.approx(0.0, abs=0.01)


def test_evaluate_portfolio_mtm_us_only_snapshot_keeps_entry_fx():
    from arf.cio_book import (
        DEFAULT_CIO_BOOK_PATH,
        evaluate_portfolio_mtm,
        get_portfolio,
        load_cio_book,
    )

    book = load_cio_book(DEFAULT_CIO_BOOK_PATH)
    assert book is not None
    cn = get_portfolio(book, "cn_hk_100k")
    assert cn is not None

    # A US-only snapshot has no observed CNY/HKD FX rates, so 0700.HK must stay at entry_fx.
    us_only_snap = pd.DataFrame([
        {
            "ticker": "NVDA", "name": "NVIDIA", "layer": "L2", "currency": "USD",
            "fx_rate_usd": 1.0, "price": 150.0, "arf": 50.0, "decile": 5,
            "froth_flag": False, "solvency_stress_flag": False, "as_of_date": date(2026, 12, 24),
        }
    ])
    mtm_no_fx = evaluate_portfolio_mtm(cn, us_only_snap)
    # 2026-12-24 precedes the 2026-12-28 rotation: reverse-replay restores the inception book.
    pre_tickers = set(mtm_no_fx["positions"]["ticker"])
    assert "688008.SH" in pre_tickers
    assert "688825.SH" not in pre_tickers
    assert mtm_no_fx["summary"]["cash_reserve"] == pytest.approx(6_307.74, abs=0.05)
    assert mtm_no_fx["summary"]["realized_pnl"] == pytest.approx(0.0, abs=0.01)
    assert mtm_no_fx["summary"]["nav"] == pytest.approx(100_000.00, abs=0.05)
    assert mtm_no_fx["summary"]["open_unrealized_pnl"] == pytest.approx(0.0, abs=0.05)
    assert mtm_no_fx["trade_log"] == []

    # Once CNY and HKD FX rates are actually observed, live FX moves are reflected.
    fx_snap = pd.DataFrame([
        {
            "ticker": "300308.SZ", "name": "InnoLight", "layer": "L3", "currency": "CNY",
            "fx_rate_usd": 6.70, "price": 445.58, "arf": 60.0, "decile": 4,
            "froth_flag": False, "solvency_stress_flag": False, "as_of_date": date(2026, 12, 24),
        },
        {
            "ticker": "0700.HK", "name": "Tencent", "layer": "L5", "currency": "HKD",
            "fx_rate_usd": 7.50, "price": 349.40, "arf": 45.0, "decile": 6,
            "froth_flag": False, "solvency_stress_flag": False, "as_of_date": date(2026, 12, 24),
        },
    ])
    mtm_with_fx = evaluate_portfolio_mtm(cn, fx_snap)
    assert "688008.SH" in set(mtm_with_fx["positions"]["ticker"])
    hk_row = mtm_with_fx["positions"].set_index("ticker").loc["0700.HK"]
    expected_mv = 50 * 349.40 * (6.70 / 7.50)
    assert hk_row["market_value_base"] == pytest.approx(expected_mv, abs=0.05)
    assert hk_row["pnl_base"] > 0


def test_evaluate_portfolio_mtm_hkd_to_cny_and_pnl():
    from arf.cio_book import BookHolding, PortfolioBook, evaluate_portfolio_mtm

    p = PortfolioBook(
        id="t",
        name="Test CN+HK",
        leg="China",
        currency="CNY",
        inception_date=date(2026, 12, 21),
        initial_capital=39_750.0,
        cash_reserve=10_000.0,
        benchmark="510300.SH",
        holdings=[
            BookHolding(
                ticker="0700.HK", shares=100, cost_basis=350.0, currency="HKD", cost_fx_rate=0.85
            ),
        ],
    )
    snap = pd.DataFrame([
        {
            "ticker": "0700.HK", "name": "Tencent", "layer": "L5", "currency": "HKD",
            "fx_rate_usd": 7.8, "price": 400.0, "arf": 45.0, "decile": 6,
            "froth_flag": False, "solvency_stress_flag": False, "as_of_date": date(2026, 12, 24),
        }
    ])
    mtm = evaluate_portfolio_mtm(p, snap, fx_rates={"USD": 1.0, "CNY": 6.70, "HKD": 7.80})
    pos = mtm["positions"].iloc[0]
    assert pos["cost_value_base"] == pytest.approx(100 * 350.0 * 0.85, abs=0.01)
    assert pos["market_value_base"] == pytest.approx(100 * 400.0 * (6.70 / 7.80), abs=0.05)
    assert pos["pnl_base"] == pytest.approx(pos["market_value_base"] - pos["cost_value_base"], abs=0.05)
    assert mtm["summary"]["nav"] == pytest.approx(pos["market_value_base"] + 10_000.0, abs=0.05)


def test_evaluate_portfolio_mtm_pre_inception_holds_at_cost():
    from arf.cio_book import BookHolding, PortfolioBook, evaluate_portfolio_mtm

    p = PortfolioBook(
        id="us_test",
        name="美股测试",
        name_en="US Test",
        leg="US",
        currency="USD",
        inception_date=date(2026, 12, 21),
        initial_capital=10_000.0,
        cash_reserve=2_000.0,
        benchmark="SPY",
        holdings=[
            BookHolding(ticker="NVDA", shares=50, cost_basis=160.0, currency="USD"),
        ],
    )
    old_snap = pd.DataFrame([
        {
            "ticker": "NVDA", "name": "NVIDIA", "layer": "L2", "currency": "USD",
            "fx_rate_usd": 1.0, "price": 90.0, "arf": 50.0, "decile": 5,
            "froth_flag": False, "solvency_stress_flag": False, "as_of_date": date(2026, 11, 1),
        }
    ])
    mtm = evaluate_portfolio_mtm(
        p,
        old_snap,
        latest_prices={"NVDA": (date(2026, 11, 1), 90.0)},
        as_of=date(2026, 11, 1),
    )
    assert mtm["summary"]["pre_inception"] is True
    assert mtm["summary"]["name_en"] == "US Test"
    assert mtm["summary"]["nav"] == pytest.approx(10_000.0, abs=0.01)
    assert mtm["summary"]["unrealized_pnl"] == 0.0
    assert mtm["summary"]["total_return_pct"] == 0.0
    assert mtm["positions"].iloc[0]["live_price"] == pytest.approx(160.0)
    assert mtm["positions"].iloc[0]["pnl_base"] == 0.0


def test_evaluate_portfolio_mtm_realized_pnl_and_pre_inception():
    from arf.cio_book import BookHolding, BookTrade, PortfolioBook, evaluate_portfolio_mtm

    p = PortfolioBook(
        id="realized_test",
        name="已实现测试",
        name_en="Realized Test",
        leg="China",
        currency="CNY",
        inception_date=date(2026, 12, 21),
        initial_capital=100_000.0,
        cash_reserve=19_000.0,
        realized_pnl=-1_000.0,
        benchmark="510300.SH",
        holdings=[
            BookHolding(ticker="688825.SH", shares=1_000, cost_basis=80.0, currency="CNY"),
        ],
        trade_log=[
            BookTrade(
                trade_date="2026-12-28",
                action="SELL",
                ticker="688008.SH",
                shares=100,
                price=130.0,
                currency="CNY",
                realized_pnl=-1_000.0,
                rationale="Test exit",
            ),
        ],
    )
    # Pre-inception snapshot reverse-replays the 2026-12-28 SELL so cash/cost/weights sum to 100%.
    pre_mtm = evaluate_portfolio_mtm(p, pd.DataFrame(), as_of=date(2026, 12, 18))
    assert pre_mtm["summary"]["pre_inception"] is True
    assert pre_mtm["summary"]["nav"] == pytest.approx(100_000.0, abs=0.01)
    assert pre_mtm["summary"]["cash_reserve"] == pytest.approx(6_000.0, abs=0.01)
    assert pre_mtm["summary"]["cost_invested"] == pytest.approx(94_000.0, abs=0.01)
    assert pre_mtm["summary"]["invested_pct"] + pre_mtm["summary"]["cash_pct"] == pytest.approx(
        1.0, abs=1e-4
    )
    assert pre_mtm["positions"]["weight_pct"].sum() + pre_mtm["summary"]["cash_pct"] == pytest.approx(
        1.0, abs=1e-4
    )
    assert pre_mtm["summary"]["realized_pnl"] == 0.0
    assert pre_mtm["summary"]["open_unrealized_pnl"] == 0.0
    assert pre_mtm["summary"]["total_pnl"] == 0.0
    assert pre_mtm["summary"]["total_return_pct"] == 0.0
    assert pre_mtm["trade_log"] == []

    # Post-inception, pre-trade snapshot restores 688008.SH at its implied cost basis (140.0).
    pre_trade_mtm = evaluate_portfolio_mtm(p, pd.DataFrame(), as_of=date(2026, 12, 24))
    assert pre_trade_mtm["summary"]["pre_inception"] is False
    pre_pos = pre_trade_mtm["positions"].set_index("ticker")
    assert "688008.SH" in pre_pos.index
    assert pre_pos.loc["688008.SH", "cost_basis"] == pytest.approx(140.0, abs=0.01)
    assert pre_trade_mtm["summary"]["cash_reserve"] == pytest.approx(6_000.0, abs=0.01)
    assert pre_trade_mtm["summary"]["realized_pnl"] == 0.0
    assert pre_trade_mtm["trade_log"] == []

    # Post-trade snapshot separates open unrealized_pnl, realized_pnl, and total_pnl cleanly.
    post_snap = pd.DataFrame([
        {
            "ticker": "688825.SH", "name": "CXMT", "layer": "L2", "currency": "CNY",
            "fx_rate_usd": 7.0, "price": 82.0, "arf": 20.0, "decile": 9,
            "froth_flag": False, "solvency_stress_flag": False, "as_of_date": date(2026, 12, 28),
        }
    ])
    post_mtm = evaluate_portfolio_mtm(p, post_snap, as_of=date(2026, 12, 28))
    # Cost = 80,000; MV = 82,000 (+2,000 open); cash = 19,000 -> NAV = 101,000 (+1,000 total).
    assert post_mtm["summary"]["pre_inception"] is False
    assert "688008.SH" not in set(post_mtm["positions"]["ticker"])
    assert post_mtm["summary"]["cost_invested"] == pytest.approx(80_000.0, abs=0.01)
    assert post_mtm["summary"]["market_value"] == pytest.approx(82_000.0, abs=0.01)
    assert post_mtm["summary"]["nav"] == pytest.approx(101_000.0, abs=0.01)
    assert post_mtm["summary"]["open_unrealized_pnl"] == pytest.approx(2_000.0, abs=0.01)
    assert post_mtm["summary"]["unrealized_pnl"] == pytest.approx(2_000.0, abs=0.01)
    assert post_mtm["summary"]["realized_pnl"] == pytest.approx(-1_000.0, abs=0.01)
    assert post_mtm["summary"]["total_pnl"] == pytest.approx(1_000.0, abs=0.01)
    assert post_mtm["summary"]["total_return_pct"] == pytest.approx(0.01, abs=1e-6)
    assert len(post_mtm["trade_log"]) == 1


def test_evaluate_portfolio_mtm_default_book_point_in_time_rotation():
    from arf.cio_book import evaluate_portfolio_mtm, get_portfolio

    book = load_cio_book(DEFAULT_CIO_BOOK_PATH)
    assert book is not None
    cn = get_portfolio(book, "cn_hk_100k")
    assert cn is not None

    # Pre-inception (2026-12-18): inception holdings, weights sum to 100%, no trade log.
    pre_inc = evaluate_portfolio_mtm(cn, pd.DataFrame(), as_of=date(2026, 12, 18))
    assert pre_inc["summary"]["pre_inception"] is True
    assert pre_inc["summary"]["nav"] == pytest.approx(100_000.0, abs=0.05)
    assert pre_inc["summary"]["invested_pct"] + pre_inc["summary"]["cash_pct"] == pytest.approx(
        1.0, abs=1e-4
    )
    assert "688008.SH" in set(pre_inc["positions"]["ticker"])
    assert "688825.SH" not in set(pre_inc["positions"]["ticker"])
    assert pre_inc["trade_log"] == []

    # Post-inception, pre-rotation (2026-12-27): still holds 688008.SH and ¥6,307.74 cash.
    pre_rot = evaluate_portfolio_mtm(cn, pd.DataFrame(), as_of=date(2026, 12, 27))
    assert pre_rot["summary"]["pre_inception"] is False
    assert "688008.SH" in set(pre_rot["positions"]["ticker"])
    assert "688825.SH" not in set(pre_rot["positions"]["ticker"])
    assert pre_rot["summary"]["cash_reserve"] == pytest.approx(6_307.74, abs=0.05)
    assert pre_rot["summary"]["realized_pnl"] == pytest.approx(0.0, abs=0.01)
    assert pre_rot["summary"]["nav"] == pytest.approx(100_000.0, abs=0.05)
    assert pre_rot["trade_log"] == []

    # Post-rotation (2026-12-28): holds 688825.SH, ¥6,031.74 cash, -¥1,136.00 realized P&L.
    post_rot = evaluate_portfolio_mtm(cn, pd.DataFrame(), as_of=date(2026, 12, 28))
    assert "688825.SH" in set(post_rot["positions"]["ticker"])
    assert "688008.SH" not in set(post_rot["positions"]["ticker"])
    assert post_rot["summary"]["cash_reserve"] == pytest.approx(6_031.74, abs=0.05)
    assert post_rot["summary"]["realized_pnl"] == pytest.approx(-1_136.00, abs=0.01)
    assert post_rot["summary"]["nav"] == pytest.approx(98_864.00, abs=0.05)
    assert len(post_rot["trade_log"]) == 2


def test_operational_book_mtm_prices_historical_trade_log_holdings(monkeypatch):
    from webapp import book_views

    book = load_cio_book(DEFAULT_CIO_BOOK_PATH)
    assert book is not None
    queried_tickers: tuple[str, ...] = ()

    def _load_prices(tickers, start, end):
        nonlocal queried_tickers
        queried_tickers = tuple(tickers)
        assert start == end == date(2026, 12, 27)
        return {
            "688008.SH": pd.DataFrame([
                {"ticker": "688008.SH", "date": date(2026, 12, 27), "close": 100.0},
            ]),
        }

    monkeypatch.setattr(book_views.data, "load_price_history", _load_prices)
    monkeypatch.setattr(book_views.data, "get_db_version", lambda: "test-db-version")
    book_views._cached_operational_book_mtms.clear()
    try:
        mtm_by_id = book_views.evaluate_operational_book_mtms(
            book, pd.DataFrame(), date(2026, 12, 27)
        )
    finally:
        book_views._cached_operational_book_mtms.clear()

    assert "688008.SH" in queried_tickers
    positions = mtm_by_id["cn_hk_100k"]["positions"]
    historical_holding = positions[positions["ticker"] == "688008.SH"].iloc[0]
    assert historical_holding["live_price"] == pytest.approx(100.0)


def test_book_trade_and_ledger_invariants():
    from arf.cio_book import BookHolding, BookTrade, PortfolioBook

    # SELL requires realized_pnl
    with pytest.raises(ValidationError, match="SELL trade must specify realized_pnl"):
        BookTrade(
            trade_date="2026-12-28", action="SELL", ticker="NVDA",
            shares=1, price=150.0, currency="USD",
        )
    # BUY forbids realized_pnl
    with pytest.raises(ValidationError, match="BUY trade must not specify realized_pnl"):
        BookTrade(
            trade_date="2026-12-28", action="BUY", ticker="NVDA",
            shares=1, price=150.0, currency="USD", realized_pnl=10.0,
        )
    # trade_date cannot precede inception_date
    with pytest.raises(ValidationError, match="precede inception_date"):
        PortfolioBook(
            id="t_date", name="T", leg="US", currency="USD",
            inception_date=date(2026, 12, 21), initial_capital=1_000.0, cash_reserve=1_000.0,
            benchmark="SPY",
            trade_log=[
                BookTrade(
                    trade_date="2026-12-20", action="BUY", ticker="NVDA",
                    shares=1, price=150.0, currency="USD",
                )
            ],
        )
    # Cross-currency trade requires fx_rate
    with pytest.raises(ValidationError, match="fx_rate is required for cross-currency trades"):
        PortfolioBook(
            id="t_fx", name="T", leg="China", currency="CNY",
            inception_date=date(2026, 12, 21), initial_capital=10_000.0, cash_reserve=10_000.0,
            benchmark="510300.SH",
            trade_log=[
                BookTrade(
                    trade_date="2026-12-28", action="SELL", ticker="0700.HK",
                    shares=10, price=350.0, currency="HKD", realized_pnl=0.0,
                )
            ],
        )
    # Portfolio realized_pnl must match sum of SELL entries in trade_log
    with pytest.raises(ValidationError, match="does not match sum of SELL trade_log"):
        PortfolioBook(
            id="t_rec", name="T", leg="US", currency="USD",
            inception_date=date(2026, 12, 21), initial_capital=1_000.0, cash_reserve=900.0,
            realized_pnl=-100.0, benchmark="SPY",
        )
    # Capital conservation: cost_invested + cash_reserve == initial_capital + realized_pnl
    with pytest.raises(ValidationError, match="initial_capital \\+ realized_pnl"):
        PortfolioBook(
            id="t_cap", name="T", leg="US", currency="USD",
            inception_date=date(2026, 12, 21), initial_capital=1_000.0, cash_reserve=500.0,
            benchmark="SPY",
            holdings=[BookHolding(ticker="NVDA", shares=2, cost_basis=150.0, currency="USD")],
        )


def test_portfolio_book_rejects_incomplete_or_missing_fx_holdings():
    from arf.cio_book import BookHolding, PortfolioBook

    # Missing shares
    with pytest.raises(ValidationError, match="shares"):
        PortfolioBook(
            id="p1", name="P1", leg="US", currency="USD",
            inception_date=date(2026, 12, 21), initial_capital=10_000.0, benchmark="SPY",
            holdings=[BookHolding(ticker="NVDA", cost_basis=140.0, currency="USD")],
        )
    # Missing cost_basis
    with pytest.raises(ValidationError, match="cost_basis"):
        PortfolioBook(
            id="p2", name="P2", leg="US", currency="USD",
            inception_date=date(2026, 12, 21), initial_capital=10_000.0, benchmark="SPY",
            holdings=[BookHolding(ticker="NVDA", shares=10, currency="USD")],
        )
    # Cross-currency holding missing cost_fx_rate
    with pytest.raises(ValidationError, match="cost_fx_rate"):
        PortfolioBook(
            id="p3", name="P3", leg="China", currency="CNY",
            inception_date=date(2026, 12, 21), initial_capital=100_000.0, benchmark="510300.SH",
            holdings=[BookHolding(ticker="0700.HK", shares=50, cost_basis=350.0, currency="HKD")],
        )


def test_shared_fx_defaults_match_fetchers_fx():
    from arf.cio import _DEFAULT_FX_PER_USD
    from arf.cio_book import _FALLBACK_FX_PER_USD
    from arf.fetchers.fx import DEFAULT_CHF, DEFAULT_CNY, DEFAULT_EUR, DEFAULT_GBP, DEFAULT_HKD

    for table in (_DEFAULT_FX_PER_USD, _FALLBACK_FX_PER_USD):
        assert table["CNY"] == DEFAULT_CNY
        assert table["HKD"] == DEFAULT_HKD
        assert table["EUR"] == DEFAULT_EUR
        assert table["CHF"] == DEFAULT_CHF
        assert table["GBP"] == DEFAULT_GBP


def test_load_cio_book_missing_returns_none(tmp_path: Path):
    assert load_cio_book(tmp_path / "does_not_exist.yaml") is None


def test_cio_book_rejects_extra_fields():
    with pytest.raises(ValidationError):
        CIOBook.model_validate({"unknown_key": 123})


def test_cio_book_custom_kills_and_watchdog_scoping(tmp_path: Path):
    book_file = tmp_path / "cio_book.yaml"
    book_file.write_text(
        """
schema_version: 1
holdings:
  - ticker: nvda
    leg: US
    weight_target: 0.2
    kill_conditions:
      - metric: ps_ratio
        operator: ">"
        threshold: 20.0
        description: "Custom P/S ceiling"
watchlist:
  - ticker: rxrx
    leg: US
""",
        encoding="utf-8",
    )

    book = load_cio_book(book_file)
    assert book_held_tickers(book) == ["NVDA"]
    assert book_watch_tickers(book) == ["RXRX"]
    kills = book_custom_kills(book)
    assert len(kills["NVDA"]) == 1

    db_path = tmp_path / "test.db"
    conn = init_db(db_path)
    as_of = date(2026, 12, 20)
    upsert_snapshot(
        conn,
        pd.DataFrame([
            {
                "ticker": "NVDA", "as_of_date": as_of, "leg": "US", "cohort": "core",
                "layer": "L2", "name": "NVIDIA", "price": 130.0, "market_cap_usd": 3.2e12,
                "free_cash_flow": 6e10, "roe": 0.90, "ps_ratio": 25.0, "e_score": 90.0,
                "v_score": 50.0, "arf": 67.0, "decile": 4, "froth_flag": False,
                "solvency_stress_flag": False, "eps_2yr_cagr": 0.30,
                "revenue_yoy_growth": 0.60, "implied_growth": 0.08,
                "currency": "USD", "fx_rate_usd": 1.0,
            },
            {
                "ticker": "NOISY_FROTH", "as_of_date": as_of, "leg": "US", "cohort": "core",
                "layer": "L4", "name": "Noise Corp", "price": 50.0, "market_cap_usd": 1e10,
                "free_cash_flow": -1e8, "roe": -0.10, "ps_ratio": 50.0, "e_score": 95.0,
                "v_score": 95.0, "arf": 95.0, "decile": 1, "froth_flag": True,
                "solvency_stress_flag": True, "eps_2yr_cagr": 0.05,
                "revenue_yoy_growth": 0.10, "implied_growth": 0.30,
                "currency": "USD", "fx_rate_usd": 1.0,
            },
        ]),
        as_of,
    )
    upsert_forecasts(
        conn,
        [
            {
                "ticker": "NVDA", "as_of_date": as_of.isoformat(), "horizon_days": 90,
                "predicted_rev_growth": 0.40, "consensus_rev_growth": 0.30,
                "expected_beat_pct": 0.10, "eps_surprise_prob": 0.72,
                "revision_velocity_14d": 0.02, "revision_velocity_30d": 0.04,
                "fair_value_p10": 110.0, "fair_value_p50": 150.0, "fair_value_p90": 190.0,
                "expected_return_p50": 0.15, "regime_breakout_prob": 0.65,
                "chip_concentration_ratio": 0.1, "model_version": "v1.0",
            },
        ],
    )

    alerts = evaluate_thesis_watchdog(conn, as_of=as_of, book_path=book_file)
    assert {a.ticker for a in alerts} == {"NVDA", "RXRX"}
    assert any("Custom P/S ceiling" in a.triggered_rule for a in alerts)
    assert any(a.ticker == "RXRX" and a.alert_type == "MISSING_FROM_UNIVERSE" for a in alerts)
    nvda_alert = [a for a in alerts if a.ticker == "NVDA"][0]
    assert nvda_alert.recommended_action == DecisionAction.INVALIDATE

    packet = build_cio_decision_packet(conn, as_of=as_of, book_path=book_file, lang="en")
    assert {a.ticker for a in packet.watchdog_alerts} == {"NVDA", "RXRX"}
    rxrx_alert = [a for a in packet.watchdog_alerts if a.ticker == "RXRX"][0]
    assert rxrx_alert.alert_type == "MISSING_FROM_UNIVERSE"
    assert rxrx_alert.recommended_action == DecisionAction.MONITOR
    nvda_props = [p for p in packet.proposals if p.ticker == "NVDA"]
    assert len(nvda_props) == 1
    assert nvda_props[0].action == "EXIT_INVALIDATED"
    conn.close()


def test_cio_book_custom_kills_apply_with_explicit_held_and_canary_alerts(tmp_path: Path):
    book_file = tmp_path / "cio_book.yaml"
    book_file.write_text(
        """
schema_version: 1
holdings:
  - ticker: NVDA
    leg: US
    kill_conditions:
      - metric: ps_ratio
        operator: ">"
        threshold: 20.0
        description: "Explicit-held custom kill"
watchlist:
  - ticker: CRWV
    leg: US
""",
        encoding="utf-8",
    )
    conn = init_db(tmp_path / "t2.db")
    as_of = date(2026, 12, 20)
    upsert_snapshot(
        conn,
        pd.DataFrame([
            {
                "ticker": "NVDA", "as_of_date": as_of, "leg": "US", "cohort": "core",
                "layer": "L2", "name": "NVIDIA", "price": 130.0, "market_cap_usd": 3.2e12,
                "free_cash_flow": 6e10, "roe": 0.90, "ps_ratio": 25.0, "e_score": 90.0,
                "v_score": 50.0, "arf": 67.0, "decile": 4, "froth_flag": False,
                "solvency_stress_flag": False, "eps_2yr_cagr": 0.30,
                "revenue_yoy_growth": 0.60, "implied_growth": 0.08,
                "currency": "USD", "fx_rate_usd": 1.0,
            },
            {
                "ticker": "CRWV", "as_of_date": as_of, "leg": "US", "cohort": "newcomer",
                "layer": "L3", "name": "CoreWeave", "price": 40.0, "market_cap_usd": 2e10,
                "free_cash_flow": -1e9, "roe": -0.20, "ps_ratio": 3.2, "e_score": 80.0,
                "v_score": 80.0, "arf": 80.0, "decile": None, "froth_flag": False,
                "solvency_stress_flag": True, "net_debt_to_ebitda": 11.9,
                "interest_coverage": -0.04, "eps_2yr_cagr": 0.20,
                "revenue_yoy_growth": 0.80, "implied_growth": None,
                "currency": "USD", "fx_rate_usd": 1.0,
            },
        ]),
        as_of,
    )
    # Explicit held_tickers + book_path MUST still apply custom kill & canary
    packet = build_cio_decision_packet(
        conn, as_of=as_of, held_tickers=["NVDA"], book_path=book_file, lang="en"
    )
    nvda_alerts = [a for a in packet.watchdog_alerts if a.ticker == "NVDA"]
    assert any("Explicit-held custom kill" in a.triggered_rule for a in nvda_alerts)
    crwv_alerts = [a for a in packet.watchdog_alerts if a.ticker == "CRWV"]
    assert len(crwv_alerts) == 1
    assert crwv_alerts[0].severity == "WARNING"
    assert crwv_alerts[0].recommended_action == DecisionAction.MONITOR
    # Unheld canary never produces EXIT_INVALIDATED proposal
    assert all(p.ticker != "CRWV" or p.action != "EXIT_INVALIDATED" for p in packet.proposals)

    # Empty replay list + use_default_book=False must NOT load default book
    empty_packet = build_cio_decision_packet(
        conn, as_of=as_of, held_tickers=[], use_default_book=False, lang="en"
    )
    assert all(a.ticker != "NVDA" for a in empty_packet.watchdog_alerts)
    conn.close()


def test_invalid_cio_book_falls_back_gracefully(tmp_path: Path):
    bad_file = tmp_path / "bad_book.yaml"
    bad_file.write_text("unknown_field: 123\n", encoding="utf-8")
    conn = init_db(tmp_path / "t3.db")
    as_of = date(2026, 12, 20)
    pkt = build_cio_decision_packet(conn, as_of=as_of, book_path=bad_file, lang="en")
    assert pkt.watchdog_alerts == []
    conn.close()



# ── GCS-backed live CIO book ──────────────────────────────────────────────────

_GCS_BOOK_A = """schema_version: 1
holdings:
  - ticker: nvda
    leg: US
watchlist:
  - ticker: rxrx
    leg: US
"""

_GCS_BOOK_B = """schema_version: 1
holdings:
  - ticker: nvda
    leg: US
  - ticker: amd
    leg: US
watchlist:
  - ticker: rxrx
    leg: US
"""


@pytest.fixture(autouse=True)
def _clear_gcs_cio_book_cache():
    reset_cio_book_cache()
    yield
    reset_cio_book_cache()


def _enter_gcs_mode(monkeypatch):
    monkeypatch.setenv("DATA_SOURCE", "gcs")
    monkeypatch.setenv("GCS_BUCKET", "test-bucket")
    for key in ("OUTPUT_TARGET", "GCS_HMAC_KEY", "GCS_HMAC_SECRET", "CIO_BOOK_GCS_OBJECT"):
        monkeypatch.delenv(key, raising=False)


def test_load_cio_book_prefers_gcs_and_refreshes_on_new_generation(tmp_path, monkeypatch):
    import tempfile

    from tests.gcs_fakes import install_fake_bucket

    _enter_gcs_mode(monkeypatch)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    store = {"config/cio_book.yaml": {"data": _GCS_BOOK_A.encode(), "generation": 1}}
    install_fake_bucket(monkeypatch, store)

    book = load_cio_book()
    assert book is not None
    assert book_held_tickers(book) == ["NVDA"]

    # Same generation is served from the in-process cache (no re-parse).
    assert load_cio_book() is book

    # A newly published generation is picked up without restart.
    store["config/cio_book.yaml"] = {"data": _GCS_BOOK_B.encode(), "generation": 2}
    book2 = load_cio_book()
    assert book2 is not None
    assert book_held_tickers(book2) == ["NVDA", "AMD"]


def test_load_cio_book_falls_back_to_baked_when_gcs_object_missing(monkeypatch):
    from tests.gcs_fakes import install_fake_bucket

    _enter_gcs_mode(monkeypatch)
    install_fake_bucket(monkeypatch, {})
    book = load_cio_book()
    assert book is not None
    assert len(book.portfolios) == 2


def test_load_cio_book_falls_back_when_gcs_object_invalid(monkeypatch):
    from tests.gcs_fakes import install_fake_bucket

    _enter_gcs_mode(monkeypatch)
    store = {
        "config/cio_book.yaml": {
            "data": b"schema_version: 1\nholdings: [{ticker: nvda, cost_basis: -1}]\n",
            "generation": 1,
        }
    }
    install_fake_bucket(monkeypatch, store)
    book = load_cio_book()
    assert book is not None
    assert len(book.portfolios) == 2


def test_load_cio_book_gcs_unreachable_falls_back(monkeypatch):
    from arf import storage

    _enter_gcs_mode(monkeypatch)

    def _boom(bucket_name):
        raise RuntimeError("dns down")

    monkeypatch.setattr(storage, "_bucket_for", _boom)
    book = load_cio_book()
    assert book is not None
    assert len(book.portfolios) == 2


def test_explicit_path_bypasses_gcs(tmp_path: Path, monkeypatch):
    from tests.gcs_fakes import install_fake_bucket

    _enter_gcs_mode(monkeypatch)
    store = {"config/cio_book.yaml": {"data": _GCS_BOOK_A.encode(), "generation": 1}}
    install_fake_bucket(monkeypatch, store)

    local = tmp_path / "local_book.yaml"
    local.write_text(_GCS_BOOK_B, encoding="utf-8")
    book = load_cio_book(local)
    assert book is not None
    assert book_held_tickers(book) == ["NVDA", "AMD"]


def test_resolve_cio_book_path_materializes_gcs_object(tmp_path: Path, monkeypatch):
    import tempfile

    from tests.gcs_fakes import install_fake_bucket

    _enter_gcs_mode(monkeypatch)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    store = {"config/cio_book.yaml": {"data": _GCS_BOOK_A.encode(), "generation": 3}}
    install_fake_bucket(monkeypatch, store)

    resolved = resolve_cio_book_path()
    assert resolved != DEFAULT_CIO_BOOK_PATH
    assert resolved.exists()
    assert resolved.read_text(encoding="utf-8") == _GCS_BOOK_A
    # Path-based consumers (e.g. evaluate_thesis_watchdog) see the GCS book.
    via_path = load_cio_book(resolved)
    assert via_path is not None
    assert book_held_tickers(via_path) == ["NVDA"]


def test_local_mode_ignores_gcs(monkeypatch):
    from tests.gcs_fakes import install_fake_bucket

    monkeypatch.setenv("DATA_SOURCE", "local")
    monkeypatch.delenv("OUTPUT_TARGET", raising=False)
    store = {"config/cio_book.yaml": {"data": _GCS_BOOK_A.encode(), "generation": 1}}
    install_fake_bucket(monkeypatch, store)

    book = load_cio_book()
    assert book is not None
    assert len(book.portfolios) == 2  # baked default, not the GCS object
    assert resolve_cio_book_path() == DEFAULT_CIO_BOOK_PATH


def test_gcs_book_cache_and_paths_are_keyed_by_bucket(tmp_path, monkeypatch):
    import tempfile

    from arf import storage
    from tests.gcs_fakes import FakeBucket

    _enter_gcs_mode(monkeypatch)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    buckets = {
        "bucket-a": FakeBucket(
            {"config/cio_book.yaml": {"data": _GCS_BOOK_A.encode(), "generation": 1}}
        ),
        "bucket-b": FakeBucket(
            {"config/cio_book.yaml": {"data": _GCS_BOOK_B.encode(), "generation": 1}}
        ),
    }
    monkeypatch.setattr(storage, "_bucket_for", lambda name: buckets[name])

    monkeypatch.setenv("GCS_BUCKET", "bucket-a")
    book_a = load_cio_book()
    assert book_a is not None
    assert book_held_tickers(book_a) == ["NVDA"]
    path_a = resolve_cio_book_path()
    assert "bucket-a" in path_a.name

    # Same object name and generation, different bucket -> must not collide.
    monkeypatch.setenv("GCS_BUCKET", "bucket-b")
    book_b = load_cio_book()
    assert book_b is not None
    assert book_held_tickers(book_b) == ["NVDA", "AMD"]
    path_b = resolve_cio_book_path()
    assert "bucket-b" in path_b.name
    assert path_b != path_a


def test_materialized_path_changes_with_generation(tmp_path, monkeypatch):
    import tempfile

    from tests.gcs_fakes import install_fake_bucket

    _enter_gcs_mode(monkeypatch)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    store = {"config/cio_book.yaml": {"data": _GCS_BOOK_A.encode(), "generation": 1}}
    install_fake_bucket(monkeypatch, store)

    path_gen1 = resolve_cio_book_path()
    store["config/cio_book.yaml"] = {"data": _GCS_BOOK_B.encode(), "generation": 2}
    path_gen2 = resolve_cio_book_path()

    assert path_gen1 != path_gen2
    assert "gen1" in path_gen1.name and "gen2" in path_gen2.name
    assert path_gen1.exists() and path_gen2.exists()
    # Path-keyed caches (e.g. Streamlit _cached_decision_packet) see a new key
    # and the new rotation behind it.
    new_book = load_cio_book(path_gen2)
    assert new_book is not None
    assert book_held_tickers(new_book) == ["NVDA", "AMD"]


def test_transient_gcs_error_serves_last_known_good_book(tmp_path, monkeypatch):
    import tempfile

    from arf import storage
    from tests.gcs_fakes import install_fake_bucket

    _enter_gcs_mode(monkeypatch)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    store = {"config/cio_book.yaml": {"data": _GCS_BOOK_A.encode(), "generation": 4}}
    install_fake_bucket(monkeypatch, store)

    first = load_cio_book()
    assert first is not None
    assert book_held_tickers(first) == ["NVDA"]

    def _boom(bucket_name):
        raise TimeoutError("gcs timeout")

    monkeypatch.setattr(storage, "_bucket_for", _boom)
    again = load_cio_book()
    assert again is first  # last-known-good, not the stale baked default
    assert len(again.portfolios) == 0
    assert resolve_cio_book_path().exists()
