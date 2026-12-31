"""Offline tests for webapp.data — quarterly pool loading and its config fallback."""
from datetime import date

import duckdb
import pandas as pd
import pytest

from arf.db import (
    _SCHEMA_FORECAST_REVISIONS,
    _SCHEMA_FORECASTS,
    _SCHEMA_POOL_CHANGES,
    _SCHEMA_POOL_MEMBERSHIP,
    _SCHEMA_SNAPSHOTS,
    _SCHEMA_SUPPLY_CHAIN_LINKS,
    _VIEW_SNAPSHOTS,
    upsert_forecasts,
    upsert_pool_membership,
    upsert_supply_chain_links,
)
from webapp import data as webapp_data

UNIVERSE_YAML = """\
# test universe
- ticker: NVDA
  name: NVIDIA
  leg: US
  layer: L2
  pure_play_pct: 80
  primary_exchange: NASDAQ
  policy_premium: false
  cohort: core
  pool: '2026Q3'
  listed_at: '1999-01-22'
- ticker: CRWV
  name: CoreWeave
  leg: US
  layer: L3
  pure_play_pct: 95
  primary_exchange: NASDAQ
  policy_premium: false
  cohort: newcomer
  pool: '2026Q3'
  listed_at: '2025-03-28'
- ticker: GEV
  name: GE Vernova
  leg: US
  layer: L1
  pure_play_pct: 30
  primary_exchange: NYSE
  policy_premium: false
  cohort: watch
  pool: null
  listed_at: '2024-04-02'
"""


@pytest.fixture
def wired(tmp_path, monkeypatch):
    """webapp.data pointed at an empty in-memory DB and a small universe.yaml."""
    conn = duckdb.connect(":memory:")
    conn.execute(_SCHEMA_POOL_MEMBERSHIP)
    conn.execute(_SCHEMA_POOL_CHANGES)

    universe = tmp_path / "universe.yaml"
    universe.write_text(UNIVERSE_YAML, encoding="utf-8")

    monkeypatch.setattr(webapp_data, "_open_conn", lambda: conn)
    monkeypatch.setattr(webapp_data, "UNIVERSE_PATH", universe)
    yield conn
    conn.close()


class TestPoolConfigFallback:
    """pool_membership is only written by a full pipeline run.

    Until one happens the roster still exists in universe.yaml, so the page
    must serve that rather than showing an empty pool.
    """

    def test_list_pool_ids_includes_the_config_pool(self, wired):
        assert webapp_data.list_pool_ids() == ["2026Q3"]

    def test_membership_falls_back_to_universe_yaml(self, wired):
        members = webapp_data.load_pool_membership("2026Q3")
        assert set(members["ticker"]) == {"NVDA", "CRWV"}  # GEV is watchlist
        assert dict(zip(members["ticker"], members["cohort"], strict=True)) == {
            "NVDA": "core", "CRWV": "newcomer",
        }
        assert not webapp_data.pool_membership_is_archived("2026Q3")

    def test_fallback_matches_the_table_shape(self, wired):
        """The page reads these columns regardless of where the rows came from."""
        assert list(webapp_data.load_pool_membership("2026Q3").columns) == [
            "pool_id", "ticker", "leg", "cohort", "listed_at", "added_at", "reason",
        ]

    def test_archived_rows_win_over_config(self, wired):
        upsert_pool_membership(wired, "2026Q3", [
            {"ticker": "NVDA", "leg": "US", "cohort": "core",
             "listed_at": date(1999, 1, 22), "reason": "pipeline archive"},
        ])
        members = webapp_data.load_pool_membership("2026Q3")
        assert set(members["ticker"]) == {"NVDA"}
        assert members.iloc[0]["reason"] == "pipeline archive"
        assert webapp_data.pool_membership_is_archived("2026Q3")

    def test_default_pool_id_is_the_newest(self, wired):
        upsert_pool_membership(wired, "2026Q2", [
            {"ticker": "OLD", "leg": "US", "cohort": "core",
             "listed_at": None, "reason": "archive"},
        ])
        assert webapp_data.list_pool_ids() == ["2026Q3", "2026Q2"]
        # 2026Q3 has no archived rows, so the default resolves to the fallback.
        assert set(webapp_data.load_pool_membership()["ticker"]) == {"NVDA", "CRWV"}

    def test_missing_config_is_not_fatal(self, wired, tmp_path, monkeypatch):
        monkeypatch.setattr(webapp_data, "UNIVERSE_PATH", tmp_path / "nope.yaml")
        assert webapp_data.list_pool_ids() == []
        assert webapp_data.load_pool_membership().empty


def test_latest_common_scored_date_requires_both_legs(wired):
    wired.execute(
        """
        CREATE VIEW snapshots AS
        SELECT DATE '2026-12-01' AS as_of_date, 'US' AS leg, 50.0 AS arf
        UNION ALL
        SELECT DATE '2026-12-01', 'China', 60.0
        UNION ALL
        SELECT DATE '2026-12-02', 'US', 55.0
        UNION ALL
        SELECT DATE '2026-12-03', 'China', 65.0
        UNION ALL
        SELECT DATE '2026-12-04', 'US', NULL
        """
    )

    assert webapp_data.latest_common_scored_date(date(2026, 12, 5)) == date(2026, 12, 1)
    assert webapp_data.latest_common_scored_date(date(2026, 11, 30)) is None


class TestForecastAndSupplyChainLoading:
    def test_load_forecasts_and_supply_chain(self, wired):
        wired.execute(_SCHEMA_FORECASTS)
        wired.execute(_SCHEMA_FORECAST_REVISIONS)
        wired.execute(_SCHEMA_SUPPLY_CHAIN_LINKS)

        upsert_supply_chain_links(wired, [
            {"supplier_ticker": "300308.SZ", "customer_ticker": "NVDA", "revenue_share_pct": 35.0}
        ])
        links = webapp_data.load_supply_chain_links()
        assert not links.empty
        assert links.iloc[0]["supplier_ticker"] == "300308.SZ"

        # Supplier filter
        filtered_links = webapp_data.load_supply_chain_links("300308.SZ")
        assert len(filtered_links) == 1

        upsert_forecasts(wired, [
            {
                "ticker": "NVDA",
                "as_of_date": "2026-06-01",
                "horizon_days": 90,
                "predicted_rev_growth": 0.50,
                "consensus_rev_growth": 0.35,
                "expected_beat_pct": 0.15,
                "eps_surprise_prob": 0.85,
                "regime_breakout_prob": 0.80,
                "model_version": "v1.0",
            }
        ])
        fc = webapp_data.load_forecasts(date(2026, 6, 1))
        assert not fc.empty
        assert fc.iloc[0]["ticker"] == "NVDA"
        assert fc.iloc[0]["expected_beat_pct"] == 0.15

        latest_fc = webapp_data.load_forecasts()
        assert not latest_fc.empty
        assert latest_fc.iloc[0]["ticker"] == "NVDA"

    def test_forecast_history_is_point_in_time(self, wired):
        """The replay needs every revision visible at the session date, not just the latest."""
        wired.execute(_SCHEMA_FORECASTS)
        wired.execute(_SCHEMA_FORECAST_REVISIONS)
        rows = [
            {"ticker": "NVDA", "as_of_date": "2026-05-01", "horizon_days": 90,
             "predicted_rev_growth": 0.40, "model_version": "v1.0",
             "created_at": "2026-05-01 20:00:00"},
            {"ticker": "NVDA", "as_of_date": "2026-06-01", "horizon_days": 90,
             "predicted_rev_growth": 0.55, "model_version": "v1.0",
             "created_at": "2026-06-01 20:00:00"},
        ]
        upsert_forecasts(wired, rows)
        upsert_forecasts(wired, [
            {"ticker": "NVDA", "as_of_date": "2026-05-01", "horizon_days": 90,
             "predicted_rev_growth": 0.60, "model_version": "v1.0",
             "created_at": "2026-07-01 20:00:00"},
        ])

        history = webapp_data.load_forecast_history(date(2026, 5, 15))
        assert len(history) == 1
        assert str(history.iloc[0]["as_of_date"])[:10] == "2026-05-01"
        assert history.iloc[0]["predicted_rev_growth"] == 0.40
        assert history.iloc[0]["revision"] == 1

        assert len(webapp_data.load_forecast_history()) == 3

    def test_forecast_history_legacy_fallback_filters_future_created_at(self, wired):
        """Legacy forecasts fallback must still hide rows created after as_of."""
        wired.execute(_SCHEMA_FORECASTS)
        wired.executemany(
            """
            INSERT INTO forecasts (
                ticker, as_of_date, horizon_days, predicted_rev_growth,
                model_version, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                ("NVDA", "2026-05-01", 90, 0.40, "v1.0", "2026-05-01 20:00:00"),
                ("AMD", "2026-05-01", 90, 0.30, "v1.0", "2026-05-15 23:59:59"),
                ("AVGO", "2026-05-01", 90, 0.28, "v1.0", "2026-05-16 00:00:00"),
                ("MSFT", "2026-05-01", 90, 0.25, "v1.0", "2026-06-15 20:00:00"),
                ("GOOGL", "2026-06-01", 90, 0.20, "v1.0", "2026-06-01 20:00:00"),
            ],
        )

        history = webapp_data.load_forecast_history(date(2026, 5, 15))
        assert set(history["ticker"]) == {"NVDA", "AMD"}


class TestCachedConnTempDirRegistry:
    def test_releasing_one_conn_preserves_other_conn_tmp_dir(self, tmp_path):
        dir1 = tmp_path / "conn1_dir"
        dir2 = tmp_path / "conn2_dir"
        dir1.mkdir()
        dir2.mkdir()
        (dir1 / "arf.db").write_text("db1", encoding="utf-8")
        (dir2 / "arf.db").write_text("db2", encoding="utf-8")

        conn1 = duckdb.connect(":memory:")
        conn2 = duckdb.connect(":memory:")
        try:
            with webapp_data._CONN_TMP_DIRS_LOCK:
                webapp_data._CONN_TMP_DIRS[id(conn1)] = dir1
                webapp_data._CONN_TMP_DIRS[id(conn2)] = dir2

            webapp_data._release_cached_conn(conn1)

            assert not dir1.exists()
            assert dir2.exists()
            assert (dir2 / "arf.db").read_text(encoding="utf-8") == "db2"
            with webapp_data._CONN_TMP_DIRS_LOCK:
                assert id(conn1) not in webapp_data._CONN_TMP_DIRS
                assert webapp_data._CONN_TMP_DIRS[id(conn2)] == dir2
        finally:
            webapp_data._release_cached_conn(conn2)

        assert not dir2.exists()
        with webapp_data._CONN_TMP_DIRS_LOCK:
            assert id(conn2) not in webapp_data._CONN_TMP_DIRS


class TestThermometerSeries:
    def test_count_solvency_stress_handles_nulls_and_core_only(self, wired):
        wired.execute(_SCHEMA_SNAPSHOTS)
        wired.execute(_VIEW_SNAPSHOTS)

        rows = [
            # US 2026-07-01: 1 TRUE (core), 1 TRUE (NULL cohort -> core), 1 FALSE, 1 NULL, 1 newcomer TRUE (excluded)
            ("ORCL", "2026-07-01", 1, "US", "core", 0.15, 10.0, 60.0, 1.0, False, True, 50.0, 0.02),
            ("NVDA", "2026-07-01", 1, "US", None, 0.80, 20.0, 40.0, 2.0, False, True, 40.0, 0.01),
            ("PLTR", "2026-07-01", 1, "US", "core", 0.05, 40.0, 95.0, 1.0, True, False, 90.0, 0.10),
            ("MSFT", "2026-07-01", 1, "US", "core", 0.35, 12.0, 50.0, 3.0, False, pd.NA, 60.0, 0.03),
            ("CRWV", "2026-07-01", 1, "US", "newcomer", -0.10, 30.0, 98.0, 1.0, True, True, 99.0, 0.15),
            # China 2026-07-01: 1 FALSE, 1 NULL -> count_solvency_stress = 0
            ("0700.HK", "2026-07-01", 1, "China", "core", 0.20, 6.0, 30.0, 5.0, False, False, 35.0, -0.02),
            ("BABA", "2026-07-01", 1, "China", "core", 0.14, 2.5, 25.0, 6.0, False, None, 20.0, -0.05),
            # US 2026-07-08: 0 TRUE, 1 NULL
            ("ORCL", "2026-07-08", 1, "US", "core", 0.16, 9.5, 55.0, 2.0, False, None, 48.0, 0.01),
        ]
        # Convert pd.NA to None for DuckDB parameter binding.
        bound = [tuple(None if pd.isna(v) else v for v in row) for row in rows]
        wired.executemany(
            """
            INSERT INTO snapshot_revisions (
                ticker, as_of_date, revision, leg, cohort, roe, ps_ratio,
                arf, decile, froth_flag, solvency_stress_flag,
                ev_sales_5yr_percentile, implied_growth_gap
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            bound,
        )

        series = webapp_data.load_thermometer_series()
        assert list(series.columns) == [
            "as_of_date",
            "leg",
            "count_arf_gte_90",
            "count_froth",
            "count_absolute_froth",
            "count_solvency_stress",
            "median_ev_sales_pct",
            "median_growth_gap_pct",
            "median_arf",
            "total",
        ]

        us_w1 = series[(series["leg"] == "US") & (series["as_of_date"] == pd.Timestamp("2026-07-01"))].iloc[0]
        assert int(us_w1["total"]) == 4  # newcomer excluded; NULL cohort treated as core
        assert int(us_w1["count_solvency_stress"]) == 2
        assert int(us_w1["count_froth"]) == 1
        assert int(us_w1["count_absolute_froth"]) == 1
        assert int(us_w1["count_arf_gte_90"]) == 1

        cn_w1 = series[(series["leg"] == "China") & (series["as_of_date"] == pd.Timestamp("2026-07-01"))].iloc[0]
        assert int(cn_w1["total"]) == 2
        assert int(cn_w1["count_solvency_stress"]) == 0

        us_w2 = series[(series["leg"] == "US") & (series["as_of_date"] == pd.Timestamp("2026-07-08"))].iloc[0]
        assert int(us_w2["total"]) == 1
        assert int(us_w2["count_solvency_stress"]) == 0

