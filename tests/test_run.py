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

    df = query_pool_membership(conn, "2027-01")
    assert len(df) == 109  # US 53 (45+8) + China 56 (45+11)
    assert len(df[df["cohort"] == "core"]) == 90
    assert len(df[df["cohort"] == "newcomer"]) == 19
    assert set(df["leg"].unique()) == {"US", "China"}
    conn.close()


def test_archive_active_pools_idempotent(tmp_path):
    conn = init_db(tmp_path / "t.db")
    universe = load_universe(UNIVERSE_PATH)
    _archive_active_pools(conn, universe)
    _archive_active_pools(conn, universe)
    assert len(query_pool_membership(conn, "2027-01")) == 109
    conn.close()


def test_archive_excludes_watchlist_and_preipo(tmp_path):
    conn = init_db(tmp_path / "t.db")
    universe = load_universe(UNIVERSE_PATH)
    _archive_active_pools(conn, universe)
    members = query_pool_membership(conn, "2027-01")
    tickers = set(members["ticker"])
    # Watchlist (GEV etc.) and Pre-IPO observation (DATABRICKS) must not be members.
    assert "GEV" not in tickers
    assert "DATABRICKS" not in tickers
    # Graduated mega-IPOs must now be active pool members.
    assert {"ANT", "SPCX", "CBRS", "688825.SH", "688836.SH"} <= tickers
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


def test_fetch_all_includes_watch_and_europe_ref():
    from datetime import date
    from unittest.mock import patch

    from arf.config import UniverseEntry
    from arf.fetchers.base import StockData
    from arf.run import fetch_all

    universe = [
        UniverseEntry(ticker="NVDA", name="NVIDIA", leg="US", cohort="core", pool="2026Q3"),
        UniverseEntry(ticker="LLY", name="Eli Lilly", leg="US", cohort="watch", pool=None),
        UniverseEntry(ticker="2228.HK", name="XtalPi", leg="China", cohort="watch", pool=None),
        UniverseEntry(ticker="SIE.DE", name="Siemens", leg="Europe-ref", cohort="watch", pool=None),
        UniverseEntry(ticker="OPENAI", name="OpenAI", leg="Pre-IPO", cohort="watch", pool=None),
    ]

    with patch(
        "arf.run._fetch_one",
        side_effect=lambda e, d: StockData(ticker=e.ticker, as_of_date=d, price=10.0),
    ):
        all_rows = fetch_all(universe, date(2026, 12, 27))
        assert {r.ticker for r in all_rows} == {"NVDA", "LLY", "2228.HK", "SIE.DE", "OPENAI"}

        eu_rows = fetch_all(universe, date(2026, 12, 27), leg="Europe-ref")
        assert [r.ticker for r in eu_rows] == ["SIE.DE"]


def test_fetch_europe_alias_and_fx_conversion():
    from datetime import date
    from unittest.mock import MagicMock, patch

    from arf.config import UniverseEntry
    from arf.fetchers.europe import fetch_europe, resolve_europe_yf_symbol

    assert resolve_europe_yf_symbol("DSM-FIR") == "DSFIR.AS"
    assert resolve_europe_yf_symbol("SIE.DE") == "SIE.DE"

    entry = UniverseEntry(
        ticker="DSM-FIR", name="dsm-firmenich", leg="Europe-ref", cohort="watch", layer="L5"
    )
    fake_info = {
        "currency": "EUR",
        "financialCurrency": "EUR",
        "currentPrice": 120.0,
        "marketCap": 29_000_000_000.0,
        "enterpriseValue": 31_000_000_000.0,
        "totalRevenue": 12_000_000_000.0,
        "grossMargins": 0.42,
        "returnOnEquity": 0.14,
        "totalDebt": 3_000_000_000.0,
        "totalCash": 1_000_000_000.0,
        "ebitda": 2_000_000_000.0,
        "operatingIncome": 1_500_000_000.0,
        "freeCashflow": 1_100_000_000.0,
    }
    mock_ticker = MagicMock()
    with (
        patch("arf.fetchers.europe._yf_fetch", return_value=(fake_info, mock_ticker)) as mock_fetch,
        patch("arf.fetchers.europe.get_fx_rates", return_value={"USD": 1.0, "EUR": 0.92}),
        patch("arf.fetchers.europe.fetch_income_stmt", return_value=None),
        patch("arf.fetchers.europe.calculate_ev_sales_5yr_percentile", return_value=62.5),
    ):
        sd = fetch_europe(entry, date(2026, 12, 27))

    mock_fetch.assert_called_once_with("DSFIR.AS")
    assert sd.ticker == "DSM-FIR"
    assert sd.currency == "EUR"
    assert sd.fx_rate_usd == pytest.approx(0.92)
    assert sd.market_cap_usd == pytest.approx(29_000_000_000.0 / 0.92)
    assert sd.ev_usd == pytest.approx(31_000_000_000.0 / 0.92)
    assert sd.ev_sales_5yr_percentile == pytest.approx(62.5)
    assert sd.data_source == "yfinance"


def test_run_technical_pipeline_uses_market_aware_fetcher_and_scopes(tmp_path):
    from datetime import date
    from unittest.mock import patch

    import pandas as pd

    from arf.config import UniverseEntry
    from arf.run import _run_technical_pipeline

    conn = init_db(tmp_path / "tech.db")
    as_of = date(2026, 12, 27)
    universe = [
        UniverseEntry(ticker="300308.SZ", name="Innolight", leg="China", cohort="core", pool="2026Q3"),
        UniverseEntry(ticker="UNHELD_W", name="Unheld Watch", leg="US", cohort="watch", pool=None),
        UniverseEntry(ticker="SIE.DE", name="Siemens", leg="Europe-ref", cohort="watch", pool=None),
    ]
    df = pd.DataFrame([
        {"ticker": "300308.SZ", "market_cap_usd": 1e10, "fx_rate_usd": 7.2, "price": 100.0},
        {"ticker": "SIE.DE", "market_cap_usd": 2e11, "fx_rate_usd": 0.92, "price": 260.0},
    ])
    mock_book = type(
        "Book",
        (),
        {"holdings": [], "portfolios": [], "watchlist": [type("W", (), {"ticker": "SIE.DE"})()]},
    )()

    called_tickers: list[str] = []

    def _fake_prices(ticker, start_date, end_date, adjust="qfq"):
        called_tickers.append(ticker)
        return pd.DataFrame()

    with (
        patch("arf.cio_book.load_cio_book", return_value=mock_book),
        patch("arf.fetchers.prices.fetch_daily_prices_any", side_effect=_fake_prices),
    ):
        _run_technical_pipeline(conn, df, universe, as_of)

    assert set(called_tickers) == {"300308.SZ", "SIE.DE"}
    conn.close()


def test_maybe_generate_cio_briefings_writes_both_markdowns(tmp_path):
    from datetime import date

    import pandas as pd

    from arf.db import upsert_snapshot
    from arf.run import _maybe_generate_cio_briefings

    conn = init_db(tmp_path / "brief.db")
    d1, d2 = date(2026, 12, 20), date(2026, 12, 27)
    for dt, arf_val in ((d1, 50.0), (d2, 65.0)):
        upsert_snapshot(
            conn,
            pd.DataFrame([
                {
                    "ticker": "NVDA", "as_of_date": dt, "leg": "US", "cohort": "core",
                    "layer": "L2", "name": "NVIDIA", "price": 130.0, "market_cap_usd": 3e12,
                    "free_cash_flow": 5e10, "roe": 0.90, "ps_ratio": 20.0, "e_score": 90.0,
                    "v_score": 45.0, "arf": arf_val, "decile": 4, "froth_flag": False,
                    "solvency_stress_flag": False, "eps_2yr_cagr": 0.30,
                    "revenue_yoy_growth": 0.60, "implied_growth": 0.08,
                    "currency": "USD", "fx_rate_usd": 1.0,
                }
            ]),
            dt,
        )

    delta_path, packet_path = _maybe_generate_cio_briefings(conn, d2, tmp_path / "reports", lang="en")
    assert delta_path is not None and delta_path.exists()
    assert packet_path is not None and packet_path.exists()
    assert "Monday SFO Briefing" in delta_path.read_text(encoding="utf-8")
    assert "AI-CIO Autonomous Decision Packet" in packet_path.read_text(encoding="utf-8")
    conn.close()


def test_leg_scoped_run_skips_weekly_cio_briefings(tmp_path):
    from datetime import date
    from unittest.mock import patch

    import pandas as pd

    from arf.fetchers.base import StockData
    from arf.run import run_pipeline

    universe_yaml = tmp_path / "universe.yaml"
    universe_yaml.write_text(
        "- ticker: 300308.SZ\n  name: Innolight\n  leg: China\n  layer: L3\n"
        "  pure_play_pct: 90\n  cohort: core\n  pool: 2026Q3\n",
        encoding="utf-8",
    )
    with (
        patch("arf.run.fetch_all", return_value=[StockData(ticker="300308.SZ", as_of_date=date(2026, 12, 27), price=100.0, data_source="baostock")]),
        patch("arf.run._run_technical_pipeline"),
        patch("arf.run._run_research_pipeline"),
        patch("arf.run._maybe_generate_research_synthesis"),
        patch("arf.run._run_value_chain_pipeline"),
        patch("arf.run._run_forecast_pipeline"),
        patch("arf.run._maybe_generate_gemini_summaries"),
        patch("arf.news.sync.sync_financial_press", return_value=0),
        patch("arf.run.write_report"),
        patch("arf.run._maybe_generate_weekly_report"),
        patch("arf.run._maybe_generate_cio_briefings") as mock_briefings,
        patch("arf.run._print_health_summary"),
        patch("arf.run.storage.is_gcs_mode", return_value=False),
    ):
        run_pipeline(
            as_of=date(2026, 12, 27),
            data_dir=tmp_path / "data",
            report_dir=tmp_path / "reports",
            universe_path=universe_yaml,
            leg="China",
        )
    mock_briefings.assert_not_called()
    assert not isinstance(pd.DataFrame(), type(None))


def test_run_daily_mtm_scopes_by_leg_and_preserves_snapshots(tmp_path):
    """China and US daily-mtm runs write only their own portfolio history,
    never add snapshot_revisions rows, and sync financial press only on US/all."""
    from datetime import date
    from unittest.mock import patch

    import pandas as pd

    from arf.db import init_db, query_portfolio_mtm_history, upsert_daily_prices
    from arf.run import run_daily_mtm

    data_dir = tmp_path / "data"
    conn = init_db(data_dir / "arf.db")
    as_of = date(2026, 12, 24)
    upsert_daily_prices(
        conn,
        pd.DataFrame([
            {"ticker": "300308.SZ", "date": as_of, "open": 440.0, "high": 450.0, "low": 438.0, "close": 445.58, "volume": 1000.0},
            {"ticker": "0700.HK", "date": as_of, "open": 350.0, "high": 360.0, "low": 348.0, "close": 355.0, "volume": 1000.0},
            {"ticker": "510300.SH", "date": as_of, "open": 4.0, "high": 4.05, "low": 3.98, "close": 4.02, "volume": 5000.0},
            {"ticker": "NVDA", "date": as_of, "open": 140.0, "high": 146.0, "low": 139.0, "close": 145.0, "volume": 2000.0},
            {"ticker": "SPY", "date": as_of, "open": 738.0, "high": 742.0, "low": 737.0, "close": 740.0, "volume": 5000.0},
        ]),
    )
    snap_before = conn.execute("SELECT COUNT(*) FROM snapshot_revisions").fetchone()[0]
    conn.close()

    with (
        patch("arf.run.storage.is_gcs_mode", return_value=False),
        patch("arf.run._run_technical_pipeline") as mock_tech,
        patch("arf.fetchers.fx.fetch_observed_fx_rates", return_value={"USD": 1.0, "CNY": 6.70, "HKD": 7.80}),
        patch("arf.fetchers.prices.fetch_daily_prices_any", return_value=pd.DataFrame()),
        patch("arf.agent.cio_loop.evaluate_thesis_watchdog", return_value=[]),
        patch("arf.news.sync.sync_financial_press", return_value=3) as mock_press,
    ):
        cn_res = run_daily_mtm(as_of=as_of, data_dir=data_dir, trigger_source="scheduler", leg="China")
        assert list(cn_res.keys()) == ["cn_hk_100k"]
        assert mock_tech.call_count == 1
        assert mock_tech.call_args.kwargs["leg"] == "China"
        mock_press.assert_not_called()

        us_res = run_daily_mtm(as_of=as_of, data_dir=data_dir, trigger_source="scheduler", leg="US")
        assert list(us_res.keys()) == ["us_10k"]
        assert mock_tech.call_count == 2
        assert mock_tech.call_args.kwargs["leg"] == "US"
        mock_press.assert_called_once()

    conn = init_db(data_dir / "arf.db")
    try:
        snap_after = conn.execute("SELECT COUNT(*) FROM snapshot_revisions").fetchone()[0]
        assert snap_after == snap_before == 0

        hist = query_portfolio_mtm_history(conn)
        assert set(hist["portfolio_id"]) == {"cn_hk_100k", "us_10k"}
        assert len(hist) == 2
        cn_row = hist.set_index("portfolio_id").loc["cn_hk_100k"]
        us_row = hist.set_index("portfolio_id").loc["us_10k"]
        assert cn_row["benchmark"] == "510300.SH"
        assert cn_row["benchmark_close"] == pytest.approx(4.02)
        assert us_row["benchmark"] == "SPY"
        assert us_row["benchmark_close"] == pytest.approx(740.0)
    finally:
        conn.close()


def test_run_daily_mtm_upload_error_not_masked_by_closed_conn(tmp_path):
    """Non-conflict upload failure after conn.close() propagates its real error."""
    from datetime import date
    from unittest.mock import patch

    import pandas as pd

    from arf.db import init_db, upsert_daily_prices
    from arf.run import run_daily_mtm

    data_dir = tmp_path / "data"
    conn = init_db(data_dir / "arf.db")
    as_of = date(2026, 12, 24)
    upsert_daily_prices(
        conn,
        pd.DataFrame([
            {"ticker": "SPY", "date": as_of, "open": 738.0, "high": 742.0, "low": 737.0, "close": 740.0, "volume": 5000.0},
        ]),
    )
    conn.close()

    with (
        patch("arf.run.storage.is_gcs_mode", return_value=True),
        patch("arf.run.storage.download_db_if_present", return_value=True),
        patch("arf.run.storage.upload_db", side_effect=RuntimeError("503 backend unavailable")),
        patch("arf.run._run_technical_pipeline"),
        patch("arf.fetchers.fx.fetch_observed_fx_rates", return_value={"USD": 1.0}),
        patch("arf.fetchers.prices.fetch_daily_prices_any", return_value=pd.DataFrame()),
        patch("arf.agent.cio_loop.evaluate_thesis_watchdog", return_value=[]),
        patch("arf.news.sync.sync_financial_press", return_value=0),
        pytest.raises(RuntimeError, match="503 backend unavailable"),
    ):
        run_daily_mtm(as_of=as_of, data_dir=data_dir, trigger_source="scheduler", leg="US")


def test_run_pipeline_upload_conflict_not_masked_by_closed_conn(tmp_path):
    """412 GCSGenerationConflictError in run_pipeline propagates without hitting closed conn."""
    from datetime import date
    from unittest.mock import MagicMock, patch

    import pandas as pd

    from arf.fetchers.base import StockData
    from arf.run import run_pipeline
    from arf.storage import GCSGenerationConflictError

    universe_yaml = tmp_path / "universe.yaml"
    universe_yaml.write_text(
        "- ticker: NVDA\n"
        "  name: NVIDIA\n"
        "  leg: US\n"
        "  layer: L2\n"
        "  pure_play_pct: 90.0\n"
        "  cohort: core\n"
        "  pool: 2026Q3\n",
        encoding="utf-8",
    )
    sd = StockData(
        ticker="NVDA",
        as_of_date=date(2026, 12, 27),
        price=145.0,
        market_cap_usd=3.5e12,
        data_source="yfinance",
    )
    scored = pd.DataFrame([
        {
            "ticker": "NVDA", "name": "NVIDIA", "leg": "US", "layer": "L2",
            "cohort": "core", "price": 145.0, "market_cap_usd": 3.5e12,
            "e_score": 90.0, "v_score": 40.0, "arf": 60.0, "decile": 5,
            "froth_flag": False, "data_source": "yfinance",
        }
    ])

    with (
        patch("arf.run.storage.is_gcs_mode", return_value=True),
        patch("arf.run.storage.download_db_if_present", return_value=True),
        patch("arf.run.storage.upload_db", side_effect=GCSGenerationConflictError("gen conflict")),
        patch("arf.run.fetch_all", return_value=[sd]),
        patch("arf.run._merge_leg_scoped_snapshot", return_value=scored),
        patch("arf.run._archive_active_pools"),
        patch("arf.run._run_technical_pipeline"),
        patch("arf.run._run_research_pipeline"),
        patch("arf.run._maybe_generate_research_synthesis"),
        patch("arf.run._run_value_chain_pipeline"),
        patch("arf.run._run_forecast_pipeline"),
        patch("arf.run._maybe_generate_gemini_summaries"),
        patch("arf.news.sync.sync_financial_press", return_value=0),
        patch("arf.run.write_report"),
        patch("arf.run._maybe_generate_weekly_report"),
        patch("arf.run._maybe_generate_cio_briefings", return_value=(None, None)),
        patch("arf.run.query_thermometer_series", return_value=MagicMock()),
        pytest.raises(GCSGenerationConflictError, match="gen conflict"),
    ):
        run_pipeline(
            as_of=date(2026, 12, 27),
            data_dir=tmp_path / "data",
            report_dir=tmp_path / "reports",
            universe_path=universe_yaml,
        )


def test_run_daily_mtm_holiday_skips_duplicate_and_marks_partial(tmp_path):
    """On a holiday with no bars dated as_of, skip MTM write and record partial status."""
    from datetime import date
    from unittest.mock import patch

    import pandas as pd

    from arf.db import init_db, query_portfolio_mtm_history, upsert_daily_prices
    from arf.run import run_daily_mtm

    data_dir = tmp_path / "data"
    conn = init_db(data_dir / "arf.db")
    prior = date(2026, 12, 24)
    holiday = date(2026, 12, 25)
    upsert_daily_prices(
        conn,
        pd.DataFrame([
            {"ticker": "NVDA", "date": prior, "open": 140.0, "high": 146.0, "low": 139.0, "close": 145.0, "volume": 2000.0},
            {"ticker": "SPY", "date": prior, "open": 738.0, "high": 742.0, "low": 737.0, "close": 740.0, "volume": 5000.0},
        ]),
    )
    conn.close()

    with (
        patch("arf.run.storage.is_gcs_mode", return_value=False),
        patch("arf.run._run_technical_pipeline", side_effect=RuntimeError("akshare down")),
        patch("arf.fetchers.fx.fetch_observed_fx_rates", return_value={"USD": 1.0}),
        patch("arf.fetchers.prices.fetch_daily_prices_any", return_value=pd.DataFrame()),
        patch("arf.agent.cio_loop.evaluate_thesis_watchdog", return_value=[]),
        patch("arf.news.sync.sync_financial_press", return_value=0),
    ):
        res = run_daily_mtm(as_of=holiday, data_dir=data_dir, trigger_source="scheduler", leg="US")

    assert res == {}
    conn = init_db(data_dir / "arf.db")
    try:
        assert query_portfolio_mtm_history(conn).empty
        run_row = conn.execute(
            "SELECT status, tickers_ok, tickers_failed FROM runs ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        assert run_row is not None
        assert run_row[0] == "partial"
        assert run_row[1] == 0
        assert run_row[2] > 0
    finally:
        conn.close()


def test_run_daily_mtm_fetches_off_universe_holding_explicitly(tmp_path):
    """A holding in cio_book.yaml absent from universe.yaml is fetched directly."""
    from datetime import date
    from unittest.mock import patch

    import pandas as pd

    from arf.db import init_db, query_portfolio_mtm_history
    from arf.run import run_daily_mtm

    data_dir = tmp_path / "data"
    as_of = date(2026, 12, 24)

    universe_yaml = tmp_path / "universe.yaml"
    universe_yaml.write_text("[]\n", encoding="utf-8")

    book_yaml = tmp_path / "cio_book.yaml"
    book_yaml.write_text(
        "schema_version: 1\n"
        "portfolios:\n"
        "  - id: us_off\n"
        "    name: Off Universe\n"
        "    leg: US\n"
        "    currency: USD\n"
        "    inception_date: 2026-12-21\n"
        "    initial_capital: 10000\n"
        "    cash_reserve: 5000\n"
        "    benchmark: SPY\n"
        "    holdings:\n"
        "      - ticker: OFFU\n"
        "        shares: 10\n"
        "        cost_basis: 500\n"
        "        currency: USD\n",
        encoding="utf-8",
    )

    fetched: list[str] = []

    def _fake_fetch(ticker, start, end, adjust="qfq"):
        fetched.append(ticker)
        px = 520.0 if ticker == "OFFU" else 740.0
        return pd.DataFrame([
            {"ticker": ticker, "date": as_of, "open": px, "high": px, "low": px, "close": px, "volume": 100.0}
        ])

    with (
        patch("arf.run.storage.is_gcs_mode", return_value=False),
        patch("arf.run._run_technical_pipeline"),
        patch("arf.fetchers.fx.fetch_observed_fx_rates", return_value={"USD": 1.0}),
        patch("arf.fetchers.prices.fetch_daily_prices_any", side_effect=_fake_fetch),
        patch("arf.agent.cio_loop.evaluate_thesis_watchdog", return_value=[]),
        patch("arf.news.sync.sync_financial_press", return_value=0),
    ):
        res = run_daily_mtm(
            as_of=as_of,
            data_dir=data_dir,
            universe_path=universe_yaml,
            book_path=book_yaml,
            leg="US",
        )

    assert "OFFU" in fetched
    assert "SPY" in fetched
    assert res["us_off"]["summary"]["nav"] == pytest.approx(10_200.0)

    conn = init_db(data_dir / "arf.db")
    try:
        hist = query_portfolio_mtm_history(conn, "us_off")
        assert len(hist) == 1
        assert hist.iloc[0]["nav"] == pytest.approx(10_200.0)
        run_row = conn.execute(
            "SELECT status, tickers_ok, tickers_failed FROM runs ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        assert run_row == ("success", 1, 0)
    finally:
        conn.close()
