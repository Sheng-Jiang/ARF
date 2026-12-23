"""Offline tests for arf.run pipeline helpers."""
from pathlib import Path

import pytest

from arf.config import load_universe
from arf.db import init_db, query_pool_membership
from arf.run import _archive_active_pools, _build_scoring_df

UNIVERSE_PATH = Path(__file__).parent.parent / "config" / "universe.yaml"


def test_archive_active_pools_writes_membership(tmp_path):
    conn = init_db(tmp_path / "t.db")
    universe = load_universe(UNIVERSE_PATH)
    _archive_active_pools(conn, universe)

    df = query_pool_membership(conn, "2026Q3")
    assert len(df) == 100  # US 50 + China 50
    assert len(df[df["cohort"] == "core"]) == 90
    assert len(df[df["cohort"] == "newcomer"]) == 10
    assert set(df["leg"].unique()) == {"US", "China"}
    conn.close()


def test_archive_active_pools_idempotent(tmp_path):
    conn = init_db(tmp_path / "t.db")
    universe = load_universe(UNIVERSE_PATH)
    _archive_active_pools(conn, universe)
    _archive_active_pools(conn, universe)
    assert len(query_pool_membership(conn, "2026Q3")) == 100
    conn.close()


def test_archive_excludes_watchlist_and_preipo(tmp_path):
    conn = init_db(tmp_path / "t.db")
    universe = load_universe(UNIVERSE_PATH)
    _archive_active_pools(conn, universe)
    members = query_pool_membership(conn, "2026Q3")
    tickers = set(members["ticker"])
    # Watchlist (GEV etc.) and Pre-IPO observation (SPACEX) must not be members.
    assert "GEV" not in tickers
    assert "SPACEX" not in tickers
    conn.close()


def test_scoring_df_carries_solvency_inputs_and_manual_flag():
    """Solvency fields must survive _stock_data_to_dict or every live run
    writes NULLs and the S-Flag can never fire."""
    from datetime import date

    from arf.config import UniverseEntry
    from arf.fetchers.base import StockData

    sd = StockData(ticker="CRWV", as_of_date=date(2026, 9, 13))
    sd.operating_income = 1e9
    sd.total_debt = 40e9
    sd.total_cash = 2e9
    sd.ebitda = 5e9
    sd.interest_expense = 4e9
    entry = UniverseEntry(
        ticker="CRWV", name="CoreWeave", leg="US", layer="L3",
        pure_play_pct=90, off_balance_sheet_stress=True,
    )

    row = _build_scoring_df([sd], [entry]).iloc[0]

    assert row["operating_income"] == 1e9
    assert row["total_debt"] == 40e9
    assert row["total_cash"] == 2e9
    assert row["ebitda"] == 5e9
    assert row["interest_expense"] == 4e9
    assert bool(row["off_balance_sheet_stress"]) is True


def test_scoring_df_carries_reporting_currency_into_reverse_dcf():
    """ADRs trade in USD but report in another currency (TSM: TWD). The fetcher
    records the reporting FX rate; if the pipeline drops it on the way to
    scoring, g* silently falls back to the trading rate and is off ~32x."""
    from datetime import date

    from arf.fetchers.base import StockData
    from arf.scoring import implied_growth_for_row

    sd = StockData(ticker="TSM", as_of_date=date(2026, 9, 13))
    sd.market_cap_usd = 1e9            # USD
    sd.free_cash_flow = 1.6e9          # TWD
    sd.currency, sd.fx_rate_usd = "USD", 1.0
    sd.financial_currency, sd.financial_fx_usd = "TWD", 32.0

    row = _build_scoring_df([sd], []).iloc[0]

    # Market cap in TWD = 32e9 → FCF yield 5% → g* = 10% − 5% = 5%.
    assert implied_growth_for_row(row, wacc=0.10) == pytest.approx(0.05)


def test_fetch_all_with_leg_filter():
    from datetime import date
    from unittest.mock import patch

    from arf.config import UniverseEntry
    from arf.fetchers.base import StockData
    from arf.run import fetch_all

    universe = [
        UniverseEntry(
            ticker="NVDA",
            name="NVIDIA",
            leg="US",
            layer="L2",
            pure_play_pct=1.0,
            primary_exchange="NASDAQ",
            policy_premium=False,
            pool="2026Q3",
        ),
        UniverseEntry(
            ticker="300308.SZ",
            name="Innolight",
            leg="China",
            layer="L3",
            pure_play_pct=0.9,
            primary_exchange="SZSE",
            policy_premium=False,
            pool="2026Q3",
        ),
    ]

    def mock_fetch(entry, as_of):
        return StockData(ticker=entry.ticker, as_of_date=as_of, price=100.0)

    with patch("arf.run._fetch_one", side_effect=mock_fetch):
        # Fetch only China
        china_stocks = fetch_all(universe, date(2026, 10, 21), leg="China")
        assert len(china_stocks) == 1
        assert china_stocks[0].ticker == "300308.SZ"

        # Fetch only US
        us_stocks = fetch_all(universe, date(2026, 10, 21), leg="US")
        assert len(us_stocks) == 1
        assert us_stocks[0].ticker == "NVDA"

        # Fetch all
        all_stocks = fetch_all(universe, date(2026, 10, 21), leg=None)
        assert len(all_stocks) == 2



def test_carry_forward_keeps_other_legs_and_pre_ipo(tmp_path):
    from datetime import date

    import pandas as pd

    from arf.db import upsert_snapshot
    from arf.run import _carry_forward_other_leg_rows

    conn = init_db(tmp_path / "t.db")
    as_of = date(2026, 10, 21)
    upsert_snapshot(
        conn,
        pd.DataFrame(
            {
                "ticker": ["NVDA", "300308.SZ", "ANTHROPIC"],
                "leg": ["US", "China", "Pre-IPO"],
                "cohort": ["core", "core", "manual"],
                "arf": [40.0, 90.0, None],
            }
        ),
        as_of,
    )

    rows = _carry_forward_other_leg_rows(conn, as_of, "China")

    # China is being re-fetched; US and Pre-IPO survive the scoped revision.
    assert set(rows["ticker"]) == {"NVDA", "ANTHROPIC"}
    assert rows["as_of_date"].eq(as_of).all()
    conn.close()


def test_carry_forward_falls_back_to_latest_date(tmp_path):
    from datetime import date

    import pandas as pd

    from arf.db import upsert_snapshot
    from arf.run import _carry_forward_other_leg_rows

    conn = init_db(tmp_path / "t.db")
    upsert_snapshot(
        conn,
        pd.DataFrame({"ticker": ["NVDA"], "leg": ["US"], "arf": [40.0]}),
        date(2026, 10, 14),
    )

    rows = _carry_forward_other_leg_rows(conn, date(2026, 10, 21), "China")

    assert list(rows["ticker"]) == ["NVDA"]
    assert rows["as_of_date"].eq(date(2026, 10, 21)).all()
    conn.close()


def test_merge_leg_scoped_snapshot_keeps_stored_scores():
    """Preserved rows lack E-score inputs; they must not be re-ranked to NaN."""
    import pandas as pd

    from arf.run import _merge_leg_scoped_snapshot

    fresh = pd.DataFrame(
        {
            "ticker": ["300308.SZ", "300394.SZ"],
            "leg": ["China", "China"],
            "cohort": ["core", "core"],
            "layer": ["L3", "L3"],
            "pure_play_pct": [90.0, 80.0],
            "gross_margin": [0.30, 0.40],
            "revenue_ntm_growth": [0.50, 0.60],
            "ev_sales_5yr_percentile": [80.0, 90.0],
            "ev_sales": [10.0, 12.0],
            "roe": [0.20, 0.25],
            "ps_ratio": [10.0, 12.0],
        }
    )
    preserved = pd.DataFrame(
        {
            "ticker": ["NVDA"],
            "leg": ["US"],
            "cohort": ["core"],
            "e_score": [77.0],
            "v_score": [66.0],
            "arf": [71.3],
            "decile": [3],
        }
    )

    out = _merge_leg_scoped_snapshot(fresh, preserved)

    nvda = out.loc[out["ticker"] == "NVDA"].iloc[0]
    assert nvda["e_score"] == 77.0
    assert nvda["v_score"] == 66.0
    assert nvda["arf"] == 71.3
    assert out.loc[out["leg"] == "China", "arf"].notna().all()
