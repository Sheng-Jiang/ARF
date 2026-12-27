"""Unit tests for the autonomous 3-market IPO graduation & hotspot discovery engine."""
from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd

from arf.config import UniverseEntry
from arf.db import init_db, query_pool_changes, query_universe_dynamic, upsert_universe_dynamic
from arf.discovery import (
    DiscoveredCandidate,
    normalize_ticker_for_leg,
    run_auto_discovery,
    verify_candidate_ticker,
)


def test_normalize_ticker_for_leg():
    assert normalize_ticker_for_leg("688825.SS", "China") == "688825.SH"
    assert normalize_ticker_for_leg("688825", "China") == "688825.SH"
    assert normalize_ticker_for_leg("300308", "China") == "300308.SZ"
    assert normalize_ticker_for_leg("6082.HK", "China") == "6082.HK"
    assert normalize_ticker_for_leg("00700.HK", "China") == "0700.HK"
    assert normalize_ticker_for_leg("ant", "US") == "ANT"


def test_verify_candidate_ticker_gates():
    as_of = date(2026, 12, 27)
    fresh_idx = pd.to_datetime(["2026-12-22", "2026-12-23", "2026-12-24"])
    valid_hist = pd.DataFrame(
        {"Close": [100.0, 102.0, 105.0], "Volume": [500_000, 600_000, 700_000]},
        index=fresh_idx,
    )

    # Accepts liquid fresh equity
    fake_ticker = MagicMock()
    fake_ticker.info = {"quoteType": "EQUITY", "shortName": "HotAI", "marketCap": 5e9, "exchange": "NMS"}
    fake_ticker.history.return_value = valid_hist
    with patch("yfinance.Ticker", return_value=fake_ticker):
        res = verify_candidate_ticker("HOTAI", "US", as_of)
    assert res is not None
    assert res["ticker"] == "HOTAI"
    assert res["avg_daily_turnover"] > 20e6

    # Rejects ETF / non-equity
    fake_etf = MagicMock()
    fake_etf.info = {"quoteType": "ETF", "shortName": "Some ETF"}
    fake_etf.history.return_value = valid_hist
    with patch("yfinance.Ticker", return_value=fake_etf):
        assert verify_candidate_ticker("SPY", "US", as_of) is None

    # Rejects stale bars (>10d old)
    stale_hist = pd.DataFrame(
        {"Close": [100.0], "Volume": [1_000_000]},
        index=pd.to_datetime(["2026-12-01"]),
    )
    fake_stale = MagicMock()
    fake_stale.info = {"quoteType": "EQUITY", "marketCap": 5e9}
    fake_stale.history.return_value = stale_hist
    with patch("yfinance.Ticker", return_value=fake_stale):
        assert verify_candidate_ticker("STALE", "US", as_of) is None

    # Rejects illiquid microcap
    illiquid_hist = pd.DataFrame(
        {"Close": [2.0], "Volume": [10_000]},
        index=fresh_idx,
    )
    fake_low = MagicMock()
    fake_low.info = {"quoteType": "EQUITY", "marketCap": 50e6}
    fake_low.history.return_value = illiquid_hist
    with patch("yfinance.Ticker", return_value=fake_low):
        assert verify_candidate_ticker("MICRO", "US", as_of) is None


def test_run_auto_discovery_graduates_preipo_and_enforces_caps(tmp_path):
    conn = init_db(tmp_path / "disc.db")
    as_of = date(2026, 12, 27)

    # Seed one already-expired hotspot to verify cleanup.
    upsert_universe_dynamic(conn, [{
        "ticker": "OLDHOT",
        "name": "Old Hot",
        "leg": "US",
        "cohort": "hotspot",
        "pool": "2027-01",
        "source": "market_hotspot",
        "expires_at": date(2026, 12, 20),
    }])

    universe = [
        UniverseEntry(ticker="NVDA", name="NVIDIA", leg="US", cohort="core", pool="2027-01"),
        UniverseEntry(ticker="OPENAI", name="OpenAI", leg="US", cohort="watch", pool=None),
    ]
    # Wait: make OPENAI Pre-IPO so scanner gets it as a Pre-IPO stub
    universe[1] = UniverseEntry(ticker="OPENAI", name="OpenAI", leg="Pre-IPO", cohort="watch", pool=None)

    us_cands = [
        DiscoveredCandidate(
            ticker="OAI", name="OpenAI Inc.", leg="US", cohort="newcomer",
            layer="L4", pure_play_pct=100.0, primary_exchange="NASDAQ",
            listed_at=date(2027, 3, 1), replaces_ticker="OPENAI",
            source="ipo_graduation", rationale="OpenAI IPO'd",
        ),
        DiscoveredCandidate(
            ticker="HOT1", name="Hot 1", leg="US", cohort="hotspot",
            source="market_hotspot", rationale="Breakout 1",
        ),
        DiscoveredCandidate(
            ticker="HOT2", name="Hot 2", leg="US", cohort="hotspot",
            source="market_hotspot", rationale="Breakout 2",
        ),
        DiscoveredCandidate(
            ticker="NVDA", name="NVIDIA", leg="US", cohort="hotspot",
            source="market_hotspot", rationale="Already in pool — ignored",
        ),
    ]

    with (
        patch("arf.discovery.discover_us_hotspots_and_ipos", return_value=us_cands),
        patch("arf.discovery.discover_a_share_hotspots", return_value=[]),
        patch("arf.discovery.discover_hk_hotspots", return_value=[]),
    ):
        summary = run_auto_discovery(
            conn, universe, as_of, hotspot_ttl_days=60, max_hotspots_per_leg=1
        )

    assert summary["expired"] == 1
    assert summary["graduations"] == ["OAI"]
    assert summary["hotspots"] == ["HOT1"]  # HOT2 blocked by max_hotspots_per_leg=1

    dyn = query_universe_dynamic(conn, as_of=as_of, active_only=True).set_index("ticker")
    assert set(dyn.index) == {"OAI", "HOT1"}
    assert dyn.loc["OAI", "replaces_ticker"] == "OPENAI"
    assert pd.isna(dyn.loc["OAI", "expires_at"])
    assert pd.Timestamp(dyn.loc["HOT1", "expires_at"]).date() == date(2027, 2, 25)

    changes = query_pool_changes(conn, "2027-01-auto")
    assert set(changes["ticker"]) == {"OAI", "HOT1"}
    conn.close()

