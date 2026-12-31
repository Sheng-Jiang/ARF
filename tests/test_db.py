import json
import uuid
from datetime import UTC, date, datetime, timedelta

import duckdb
import pandas as pd
import pytest

from arf.db import (
    _SCHEMA_FORECASTS,
    finish_run,
    init_db,
    list_pool_ids,
    query_candidates,
    query_diligence_assessments,
    query_fetch_outcomes,
    query_forecast_revisions,
    query_forecasts,
    query_gemini_summaries,
    query_idrs,
    query_latest,
    query_latest_forecasts,
    query_latest_run,
    query_opportunity_states,
    query_pool_membership,
    query_runs,
    query_snapshot,
    query_supply_chain_links,
    query_theses,
    record_fetch_outcomes,
    save_diligence_assessment,
    start_run,
    update_candidate_status,
    update_opportunity_stage,
    upsert_candidate,
    upsert_forecasts,
    upsert_gemini_summaries,
    upsert_idr,
    upsert_pool_membership,
    upsert_snapshot,
    upsert_supply_chain_links,
    upsert_thesis,
)


@pytest.fixture
def conn(tmp_path):
    db_path = tmp_path / "test_arf.db"
    c = init_db(db_path)
    yield c
    c.close()


def _sample_df(tickers: list[str], as_of: date) -> pd.DataFrame:
    return pd.DataFrame([
        {
            "ticker": t,
            "as_of_date": as_of,
            "leg": "US",
            "layer": "L2",
            "name": f"Company {t}",
            "price": 100.0 + i,
            "market_cap_usd": 1e9 + i,
            "ev_usd": 1.1e9 + i,
            "revenue_ttm": 5e8 + i,
            "revenue_yoy_growth": 0.10 + i * 0.01,
            "gross_margin": 0.50,
            "roe": 0.15,
            "free_cash_flow": 1e7 + i,
            "forward_pe": 20.0 + i,
            "eps_2yr_cagr": 0.12,
            "revenue_3yr_cagr": 0.10,
            "ps_ratio": 5.0,
            "ev_sales": 6.0,
            "ev_sales_5yr_percentile": 60.0,
            "e_score": 50.0 + i,
            "v_score": 40.0 + i,
            "arf": 45.0 + i,
            "decile": 5,
            "froth_flag": False,
            "implied_growth": 0.05,
            "implied_growth_gap": -0.05,
            "policy_premium": False,
            "data_source": "test",
            "currency": "USD",
            "fx_rate_usd": 1.0,
        }
        for i, t in enumerate(tickers)
    ])


class TestInitDB:
    def test_init_creates_snapshots_table(self, conn):
        tables = conn.execute("SHOW TABLES").fetchdf()
        assert "snapshots" in tables["name"].values

    def test_init_creates_required_columns(self, conn):
        cols = conn.execute("DESCRIBE snapshots").fetchdf()["column_name"].tolist()
        required = ["ticker", "as_of_date", "arf", "e_score", "v_score", "decile", "froth_flag"]
        for col in required:
            assert col in cols, f"Missing column: {col}"

    def test_init_idempotent(self, tmp_path):
        db_path = tmp_path / "idempotent.db"
        c1 = init_db(db_path)
        c1.close()
        c2 = init_db(db_path)  # should not raise
        c2.close()


class TestUpsertSnapshot:
    def test_upsert_inserts_rows(self, conn):
        df = _sample_df(["NVDA", "PLTR"], date(2026, 5, 28))
        upsert_snapshot(conn, df, date(2026, 5, 28))
        count = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
        assert count == 2

    def test_upsert_idempotent_same_date(self, conn):
        df = _sample_df(["NVDA"], date(2026, 5, 28))
        upsert_snapshot(conn, df, date(2026, 5, 28))
        upsert_snapshot(conn, df, date(2026, 5, 28))
        count = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
        assert count == 1  # second upsert must not duplicate

    def test_upsert_overwrites_previous_values(self, conn):
        df1 = _sample_df(["NVDA"], date(2026, 5, 28))
        df1.loc[0, "arf"] = 60.0
        upsert_snapshot(conn, df1, date(2026, 5, 28))

        df2 = _sample_df(["NVDA"], date(2026, 5, 28))
        df2.loc[0, "arf"] = 75.0
        upsert_snapshot(conn, df2, date(2026, 5, 28))

        row = conn.execute(
            "SELECT arf FROM snapshots WHERE ticker='NVDA' AND as_of_date='2026-05-28'"
        ).fetchone()
        assert row[0] == pytest.approx(75.0)

    def test_null_fields_stored_as_null(self, conn):
        df = _sample_df(["NVDA"], date(2026, 5, 28))
        df.loc[0, "forward_pe"] = None
        upsert_snapshot(conn, df, date(2026, 5, 28))
        row = conn.execute(
            "SELECT forward_pe FROM snapshots WHERE ticker='NVDA'"
        ).fetchone()
        assert row[0] is None


class TestSnapshotRevisions:
    """Snapshot history is append-only.

    Re-running a past as_of_date must not replace what was recorded then —
    a re-run sees today's data (restated fundamentals, a different set of
    tickers that resolved), so overwriting it silently rewrites history.
    ``snapshots`` is a view of the latest revision per date; every revision
    stays in ``snapshot_revisions``.
    """

    def _revisions(self, conn, ticker: str, as_of: date) -> list[tuple]:
        return conn.execute(
            "SELECT revision, arf FROM snapshot_revisions "
            "WHERE ticker = ? AND as_of_date = ? ORDER BY revision",
            [ticker, as_of],
        ).fetchall()

    def test_rerun_same_date_preserves_earlier_revision(self, conn):
        as_of = date(2026, 5, 28)
        df1 = _sample_df(["NVDA"], as_of)
        df1.loc[0, "arf"] = 60.0
        upsert_snapshot(conn, df1, as_of)
        df2 = _sample_df(["NVDA"], as_of)
        df2.loc[0, "arf"] = 75.0
        upsert_snapshot(conn, df2, as_of)

        assert self._revisions(conn, "NVDA", as_of) == [(1, 60.0), (2, 75.0)]

    def test_view_serves_only_the_latest_run_for_a_date(self, conn):
        """A ticker that failed to fetch on the re-run must not resurface from
        the earlier revision — its scores were ranked against a different
        peer set and are not comparable with the re-run's rows."""
        as_of = date(2026, 5, 28)
        upsert_snapshot(conn, _sample_df(["NVDA", "AMD"], as_of), as_of)
        upsert_snapshot(conn, _sample_df(["NVDA"], as_of), as_of)

        assert query_snapshot(conn, as_of)["ticker"].tolist() == ["NVDA"]

    def test_revision_counter_is_per_date(self, conn):
        d1, d2 = date(2026, 5, 28), date(2026, 6, 4)
        upsert_snapshot(conn, _sample_df(["NVDA"], d1), d1)
        upsert_snapshot(conn, _sample_df(["NVDA"], d2), d2)
        upsert_snapshot(conn, _sample_df(["NVDA"], d1), d1)

        assert [r[0] for r in self._revisions(conn, "NVDA", d1)] == [1, 2]
        assert [r[0] for r in self._revisions(conn, "NVDA", d2)] == [1]

    def test_write_records_run_id_and_fetched_at(self, conn):
        as_of = date(2026, 5, 28)
        before = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        upsert_snapshot(conn, _sample_df(["NVDA"], as_of), as_of, run_id="run-abc")
        after = datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=1)

        run_id, fetched_at = conn.execute(
            "SELECT run_id, fetched_at FROM snapshot_revisions WHERE ticker = 'NVDA'"
        ).fetchone()
        assert run_id == "run-abc"
        assert before <= fetched_at <= after

    def test_view_keeps_the_pre_revision_columns(self, conn):
        """Readers doing SELECT * FROM snapshots (webapp tables, pool.py) must
        not start receiving bookkeeping columns."""
        cols = set(conn.execute("DESCRIBE snapshots").fetchdf()["column_name"])
        assert not cols & {"revision", "fetched_at", "run_id"}


class TestQuerySnapshot:
    def test_query_by_date_returns_correct_rows(self, conn):
        df1 = _sample_df(["NVDA", "PLTR"], date(2026, 5, 28))
        df2 = _sample_df(["NVDA"], date(2026, 6, 4))
        upsert_snapshot(conn, df1, date(2026, 5, 28))
        upsert_snapshot(conn, df2, date(2026, 6, 4))

        result = query_snapshot(conn, date(2026, 5, 28))
        assert len(result) == 2
        assert set(result["ticker"]) == {"NVDA", "PLTR"}

    def test_query_latest_returns_most_recent(self, conn):
        df1 = _sample_df(["NVDA"], date(2026, 5, 21))
        df2 = _sample_df(["NVDA"], date(2026, 5, 28))
        upsert_snapshot(conn, df1, date(2026, 5, 21))
        upsert_snapshot(conn, df2, date(2026, 5, 28))

        result = query_latest(conn)
        assert all(pd.to_datetime(result["as_of_date"]).dt.date == date(2026, 5, 28))

    def test_query_snapshot_empty_date_returns_empty_df(self, conn):
        result = query_snapshot(conn, date(2020, 1, 1))
        assert isinstance(result, pd.DataFrame)
        assert len(result) == 0


class TestRunTracking:
    def test_start_run_inserts_running_row(self, conn):
        rid = uuid.uuid4().hex
        start_run(conn, rid, date(2026, 5, 28), trigger_source="manual")
        row = conn.execute("SELECT status, trigger_source FROM runs WHERE run_id = ?", [rid]).fetchone()
        assert row == ("running", "manual")

    def test_finish_run_records_duration_and_status(self, conn):
        rid = uuid.uuid4().hex
        start = datetime(2026, 5, 28, 12, 0, 0)
        finish = datetime(2026, 5, 28, 12, 2, 30)
        start_run(conn, rid, date(2026, 5, 28), trigger_source="scheduler", started_at=start)
        finish_run(conn, rid, status="success",
                   tickers_total=32, tickers_ok=32, tickers_failed=0,
                   finished_at=finish)
        row = conn.execute(
            "SELECT status, tickers_total, tickers_ok, tickers_failed, duration_sec "
            "FROM runs WHERE run_id = ?", [rid]
        ).fetchone()
        assert row[0] == "success"
        assert row[1:4] == (32, 32, 0)
        assert row[4] == pytest.approx(150.0)

    def test_finish_run_partial_with_error_message(self, conn):
        rid = uuid.uuid4().hex
        start_run(conn, rid, date(2026, 5, 28), trigger_source="manual")
        finish_run(conn, rid, status="partial",
                   tickers_total=32, tickers_ok=30, tickers_failed=2,
                   error_message="2 tickers failed")
        row = conn.execute("SELECT status, error_message FROM runs WHERE run_id = ?", [rid]).fetchone()
        assert row == ("partial", "2 tickers failed")

    def test_record_fetch_outcomes_round_trip(self, conn):
        rid = uuid.uuid4().hex
        start_run(conn, rid, date(2026, 5, 28), trigger_source="manual")
        record_fetch_outcomes(conn, rid, [
            ("NVDA", "ok", "yfinance"),
            ("PLTR", "ok", "yfinance"),
            ("BROKEN", "error", "error"),
        ])
        df = query_fetch_outcomes(conn, rid)
        assert len(df) == 3
        assert set(df["ticker"]) == {"NVDA", "PLTR", "BROKEN"}
        assert df[df["ticker"] == "BROKEN"]["status"].iloc[0] == "error"

    def test_record_fetch_outcomes_replaces_previous(self, conn):
        rid = uuid.uuid4().hex
        start_run(conn, rid, date(2026, 5, 28), trigger_source="manual")
        record_fetch_outcomes(conn, rid, [("NVDA", "ok", "yfinance")])
        record_fetch_outcomes(conn, rid, [("NVDA", "error", "yfinance"), ("AMD", "ok", "yfinance")])
        df = query_fetch_outcomes(conn, rid)
        assert len(df) == 2
        assert df[df["ticker"] == "NVDA"]["status"].iloc[0] == "error"

    def test_query_latest_run_returns_most_recent(self, conn):
        old = uuid.uuid4().hex
        new = uuid.uuid4().hex
        start_run(conn, old, date(2026, 5, 21), trigger_source="manual",
                  started_at=datetime(2026, 5, 21, 10, 0, 0))
        start_run(conn, new, date(2026, 5, 28), trigger_source="scheduler",
                  started_at=datetime(2026, 5, 28, 10, 0, 0))
        df = query_latest_run(conn)
        assert len(df) == 1
        assert df.iloc[0]["run_id"] == new

    def test_query_runs_returns_in_descending_order(self, conn):
        for i in range(3):
            rid = uuid.uuid4().hex
            start_run(conn, rid, date(2026, 5, 7 + 7 * i), trigger_source="manual",
                      started_at=datetime(2026, 5, 7 + 7 * i, 10, 0, 0))
        df = query_runs(conn, limit=5)
        assert len(df) == 3
        dates = pd.to_datetime(df["started_at"]).dt.date.tolist()
        assert dates == sorted(dates, reverse=True)


class TestGeminiSummaries:
    def _row(self, ticker: str, as_of: date, cohort_key: str = "overview") -> dict:
        return {
            "as_of_date": as_of,
            "ticker": ticker,
            "cohort_key": cohort_key,
            "name": f"Co {ticker}",
            "headline": f"{ticker} latest news",
            "bullets_json": '["bullet1 (reuters.com)", "bullet2 (eastmoney.com)"]',
            "reconcile": "consistent with D1",
            "domain_mentions_json": '["reuters.com", "eastmoney.com"]',
            "search_queries_json": '["q1", "q2"]',
            "citations_json": '[{"title": "Reuters", "uri": "https://reuters.com/1"}]',
            "model": "gemini-2.5-pro",
            "generated_at": datetime(2026, 5, 29, 4, 30, 0),
        }

    def test_upsert_inserts_rows(self, conn):
        upsert_gemini_summaries(
            conn,
            [self._row("NVDA", date(2026, 5, 28)),
             self._row("PLTR", date(2026, 5, 28))],
            date(2026, 5, 28), "overview",
        )
        df = query_gemini_summaries(conn, date(2026, 5, 28), "overview")
        assert len(df) == 2
        assert set(df["ticker"]) == {"NVDA", "PLTR"}

    def test_upsert_idempotent_replaces_cohort(self, conn):
        upsert_gemini_summaries(
            conn, [self._row("NVDA", date(2026, 5, 28))],
            date(2026, 5, 28), "overview",
        )
        # Replace with a different set
        upsert_gemini_summaries(
            conn, [self._row("PLTR", date(2026, 5, 28))],
            date(2026, 5, 28), "overview",
        )
        df = query_gemini_summaries(conn, date(2026, 5, 28), "overview")
        assert len(df) == 1
        assert df.iloc[0]["ticker"] == "PLTR"

    def test_upsert_preserves_other_dates(self, conn):
        upsert_gemini_summaries(
            conn, [self._row("NVDA", date(2026, 5, 21))],
            date(2026, 5, 21), "overview",
        )
        upsert_gemini_summaries(
            conn, [self._row("PLTR", date(2026, 5, 28))],
            date(2026, 5, 28), "overview",
        )
        assert len(query_gemini_summaries(conn, date(2026, 5, 21), "overview")) == 1
        assert len(query_gemini_summaries(conn, date(2026, 5, 28), "overview")) == 1

    def test_upsert_preserves_other_cohort_keys(self, conn):
        upsert_gemini_summaries(
            conn, [self._row("NVDA", date(2026, 5, 28), cohort_key="overview")],
            date(2026, 5, 28), "overview",
        )
        upsert_gemini_summaries(
            conn, [self._row("MRVL", date(2026, 5, 28), cohort_key="us_leg")],
            date(2026, 5, 28), "us_leg",
        )
        assert len(query_gemini_summaries(conn, date(2026, 5, 28), "overview")) == 1
        assert len(query_gemini_summaries(conn, date(2026, 5, 28), "us_leg")) == 1

    def test_empty_rows_clears_cohort(self, conn):
        upsert_gemini_summaries(
            conn, [self._row("NVDA", date(2026, 5, 28))],
            date(2026, 5, 28), "overview",
        )
        upsert_gemini_summaries(conn, [], date(2026, 5, 28), "overview")
        assert len(query_gemini_summaries(conn, date(2026, 5, 28), "overview")) == 0


class TestGeminiSerialization:
    def test_summary_to_row_round_trip(self, conn):
        from webapp.gemini import (
            Citation,
            StockSummary,
            db_rows_to_report,
            summary_to_db_row,
        )
        s = StockSummary(
            ticker="NVDA",
            name="NVIDIA",
            headline="Q1 beat",
            bullets=["bullet A (reuters.com)", "bullet B (bloomberg.com)"],
            reconcile="non-bubbly given fundamentals",
            citations=[
                Citation(title="Reuters", uri="https://reuters.com/1"),
                Citation(title="Bloomberg", uri="https://bloomberg.com/2"),
            ],
            search_queries=["NVDA Q1 earnings", "Marvell custom silicon"],
            domain_mentions=["reuters.com", "bloomberg.com"],
        )
        gen_at = datetime(2026, 5, 29, 4, 30, 0)
        row = summary_to_db_row(s, date(2026, 5, 28), "overview", "gemini-2.5-pro", gen_at)
        upsert_gemini_summaries(conn, [row], date(2026, 5, 28), "overview")

        df = query_gemini_summaries(conn, date(2026, 5, 28), "overview")
        report = db_rows_to_report(df, date(2026, 5, 28))
        assert report is not None
        assert len(report.stocks) == 1
        rs = report.stocks[0]
        assert rs.ticker == "NVDA"
        assert rs.name == "NVIDIA"
        assert rs.headline == "Q1 beat"
        assert rs.bullets == ["bullet A (reuters.com)", "bullet B (bloomberg.com)"]
        assert rs.reconcile == "non-bubbly given fundamentals"
        assert rs.search_queries == ["NVDA Q1 earnings", "Marvell custom silicon"]
        assert rs.domain_mentions == ["reuters.com", "bloomberg.com"]
        assert [c.uri for c in rs.citations] == [
            "https://reuters.com/1", "https://bloomberg.com/2"
        ]
        assert report.model == "gemini-2.5-pro"

    def test_db_rows_to_report_empty_df_returns_none(self):
        from webapp.gemini import db_rows_to_report
        assert db_rows_to_report(pd.DataFrame(), date(2026, 5, 28)) is None


class TestZombieRunMigration:
    """init_db() closes out stale 'running' rows left by crashed executions."""

    def test_stale_running_marked_interrupted_on_reopen(self, tmp_path):
        db_path = tmp_path / "zombie.db"
        c = init_db(db_path)
        c.execute(
            "INSERT INTO runs (run_id, as_of_date, started_at, status) "
            "VALUES ('old', '2026-06-26', now() - INTERVAL '1 day', 'running')"
        )
        c.execute(
            "INSERT INTO runs (run_id, as_of_date, started_at, status) "
            "VALUES ('fresh', '2026-07-19', now(), 'running')"
        )
        c.commit()
        # The migration must run on every init, not just the first connect.
        c.close()
        c2 = init_db(db_path)
        statuses = dict(c2.execute("SELECT run_id, status FROM runs").fetchall())
        c2.close()
        assert statuses["old"] == "interrupted"
        assert statuses["fresh"] == "running"

    def test_live_run_survives_an_eastern_session_timezone(self, tmp_path):
        """started_at is naive UTC; the cutoff must be too.

        Compared against bare now() (a TIMESTAMPTZ), DuckDB reads the naive
        column in the session time zone. At UTC+8 that shifts it 8 hours
        forward, so a run started this instant already looks stale and every
        connect would mark the *live* pipeline interrupted.
        """
        from datetime import UTC, datetime

        from arf.db import _mark_stale_runs_interrupted, start_run

        db_path = tmp_path / "tz.db"
        c = init_db(db_path)
        c.execute("SET TimeZone='Asia/Shanghai'")
        start_run(c, "live", date(2026, 8, 10), "manual")
        start_run(
            c, "zombie", date(2026, 8, 9), "manual",
            started_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=9),
        )

        _mark_stale_runs_interrupted(c)
        statuses = dict(c.execute("SELECT run_id, status FROM runs").fetchall())
        c.close()
        assert statuses["live"] == "running"
        assert statuses["zombie"] == "interrupted"

    def test_mark_stale_runs_idempotent(self, conn):
        from arf.db import _mark_stale_runs_interrupted

        conn.execute(
            "INSERT INTO runs (run_id, as_of_date, started_at, status) "
            "VALUES ('old', '2026-06-26', now() - INTERVAL '2 days', 'running')"
        )
        conn.commit()
        _mark_stale_runs_interrupted(conn)
        _mark_stale_runs_interrupted(conn)  # second pass must not raise
        row = conn.execute("SELECT status FROM runs WHERE run_id = 'old'").fetchone()
        assert row[0] == "interrupted"


class TestThermometerCohortFilter:
    """The thermometer aggregates the core board only.

    Newcomers are percentile-ranked inside their own 5-name cohort, so the top
    one always scores arf = 100. Pooling them with the core board adds a
    guaranteed phantom D1 per leg every week and drags MEDIAN(arf) upward —
    and disagrees with render_markdown, which already counts core only.
    """

    def _rows(self, cohorts: list[tuple[str, str, float]]) -> pd.DataFrame:
        return pd.DataFrame([
            {"ticker": f"T{i}", "leg": "US", "cohort": cohort, "arf": arf,
             "froth_flag": False, "roe": 0.5, "ps_ratio": 3.0,
             "ev_sales_5yr_percentile": 50.0, "implied_growth_gap": 0.01,
             "name": name}
            for i, (name, cohort, arf) in enumerate(cohorts)
        ])

    def test_newcomers_excluded_from_counts_and_median(self, conn):
        from arf.db import query_thermometer_series

        upsert_snapshot(conn, self._rows([
            ("core-low", "core", 10.0),
            ("core-mid", "core", 20.0),
            ("core-high", "core", 30.0),
            ("newcomer-top", "newcomer", 100.0),  # always 100 within its cohort
            ("newcomer-2", "newcomer", 80.0),
        ]), date(2026, 8, 9))

        row = query_thermometer_series(conn).iloc[0]
        assert row["count_arf_gte_90"] == 0      # the phantom D1 is gone
        assert row["median_arf"] == 20.0         # median of the 3 core rows

    def test_rows_without_a_cohort_are_treated_as_core(self, conn):
        """Snapshots written before the cohort column must still aggregate."""
        from arf.db import query_thermometer_series

        df = self._rows([("legacy", "core", 40.0)])
        df["cohort"] = None
        upsert_snapshot(conn, df, date(2026, 8, 9))
        assert query_thermometer_series(conn).iloc[0]["median_arf"] == 40.0

    def test_count_solvency_stress_handles_nulls_and_excludes_newcomers(self, conn):
        from arf.db import query_thermometer_series

        df = pd.DataFrame([
            {"ticker": "C1", "leg": "US", "cohort": "core", "arf": 50.0,
             "froth_flag": False, "solvency_stress_flag": True, "roe": 0.1,
             "ps_ratio": 3.0, "ev_sales_5yr_percentile": 50.0, "implied_growth_gap": 0.01,
             "name": "core-sflag"},
            {"ticker": "C2", "leg": "US", "cohort": None, "arf": 45.0,
             "froth_flag": False, "solvency_stress_flag": True, "roe": 0.1,
             "ps_ratio": 3.0, "ev_sales_5yr_percentile": 50.0, "implied_growth_gap": 0.01,
             "name": "legacy-core-sflag"},
            {"ticker": "C3", "leg": "US", "cohort": "core", "arf": 40.0,
             "froth_flag": False, "solvency_stress_flag": None, "roe": 0.1,
             "ps_ratio": 3.0, "ev_sales_5yr_percentile": 50.0, "implied_growth_gap": 0.01,
             "name": "core-null-sflag"},
            {"ticker": "C4", "leg": "US", "cohort": "core", "arf": 35.0,
             "froth_flag": False, "solvency_stress_flag": False, "roe": 0.1,
             "ps_ratio": 3.0, "ev_sales_5yr_percentile": 50.0, "implied_growth_gap": 0.01,
             "name": "core-false-sflag"},
            {"ticker": "N1", "leg": "US", "cohort": "newcomer", "arf": 95.0,
             "froth_flag": True, "solvency_stress_flag": True, "roe": 0.0,
             "ps_ratio": 30.0, "ev_sales_5yr_percentile": 90.0, "implied_growth_gap": 0.2,
             "name": "newcomer-sflag"},
        ])
        upsert_snapshot(conn, df, date(2026, 8, 9))
        row = query_thermometer_series(conn).iloc[0]
        assert int(row["count_solvency_stress"]) == 2


class TestSchemaMigration:
    def test_cohort_column_added_to_an_existing_db(self, tmp_path):
        """CREATE TABLE IF NOT EXISTS leaves an old table untouched."""
        import duckdb

        db_path = tmp_path / "old.db"
        c = duckdb.connect(str(db_path))
        c.execute(
            "CREATE TABLE snapshots (ticker TEXT, as_of_date DATE, leg TEXT, "
            "arf DOUBLE, PRIMARY KEY (ticker, as_of_date))"
        )
        c.close()

        c2 = init_db(db_path)
        cols = {r[0] for r in c2.execute("DESCRIBE snapshots").fetchall()}
        c2.close()
        assert {"cohort", "financial_currency", "financial_fx_usd"} <= cols

    def _legacy_db(self, tmp_path):
        """A DB from before snapshots became append-only: a physical table."""
        import duckdb

        db_path = tmp_path / "legacy.db"
        c = duckdb.connect(str(db_path))
        c.execute(
            "CREATE TABLE snapshots (ticker TEXT, as_of_date DATE, leg TEXT, "
            "arf DOUBLE, PRIMARY KEY (ticker, as_of_date))"
        )
        c.execute(
            "INSERT INTO snapshots VALUES "
            "('NVDA', DATE '2026-05-28', 'US', 60.0), "
            "('AMD',  DATE '2026-05-28', 'US', 70.0)"
        )
        c.close()
        return db_path

    def test_legacy_rows_survive_as_revision_one(self, tmp_path):
        db_path = self._legacy_db(tmp_path)
        init_db(db_path).close()
        c = init_db(db_path)  # reopening must not migrate twice

        rows = c.execute(
            "SELECT ticker, revision, arf, fetched_at FROM snapshot_revisions "
            "ORDER BY ticker"
        ).fetchall()
        served = query_snapshot(c, date(2026, 5, 28))
        c.close()

        assert rows == [("AMD", 1, 70.0, None), ("NVDA", 1, 60.0, None)]
        assert sorted(served["ticker"]) == ["AMD", "NVDA"]

    def test_rerun_after_migration_becomes_revision_two(self, tmp_path):
        db_path = self._legacy_db(tmp_path)
        c = init_db(db_path)
        as_of = date(2026, 5, 28)
        upsert_snapshot(c, _sample_df(["NVDA"], as_of), as_of)

        revisions = c.execute(
            "SELECT revision FROM snapshot_revisions WHERE ticker = 'NVDA' "
            "ORDER BY revision"
        ).fetchall()
        c.close()
        assert revisions == [(1,), (2,)]


class TestPoolMembership:
    """Quarterly pool audit trail: upsert idempotency + query by pool."""

    def _sample_rows(self):
        return [
            {"ticker": "NVDA", "leg": "US", "cohort": "core",
             "listed_at": None, "reason": "initial"},
            {"ticker": "CRWV", "leg": "US", "cohort": "newcomer",
             "listed_at": date(2025, 3, 28), "reason": "new listing"},
            {"ticker": "688041.SH", "leg": "China", "cohort": "core",
             "listed_at": date(2022, 8, 12), "reason": "initial"},
        ]

    def test_upsert_and_query_round_trip(self, conn):
        upsert_pool_membership(conn, "2026Q3", self._sample_rows())
        df = query_pool_membership(conn, "2026Q3")
        assert len(df) == 3
        by_ticker = {r["ticker"]: r for _, r in df.iterrows()}
        assert by_ticker["NVDA"]["cohort"] == "core"
        assert by_ticker["CRWV"]["cohort"] == "newcomer"
        assert by_ticker["688041.SH"]["leg"] == "China"

    def test_upsert_replaces_same_pool(self, conn):
        upsert_pool_membership(conn, "2026Q3", self._sample_rows())
        upsert_pool_membership(conn, "2026Q3", [self._sample_rows()[0]])
        df = query_pool_membership(conn, "2026Q3")
        assert len(df) == 1  # replaced, not appended
        assert df.iloc[0]["ticker"] == "NVDA"

    def test_query_latest_pool(self, conn):
        upsert_pool_membership(conn, "2026Q2", self._sample_rows()[:1])
        upsert_pool_membership(conn, "2026Q3", self._sample_rows()[:2])
        df = query_pool_membership(conn)  # latest = 2026Q3
        assert set(df["pool_id"]) == {"2026Q3"}
        assert len(df) == 2
        assert list_pool_ids(conn) == ["2026Q3", "2026Q2"]

    def test_upsert_empty_clears_pool(self, conn):
        upsert_pool_membership(conn, "2026Q3", self._sample_rows())
        upsert_pool_membership(conn, "2026Q3", [])
        assert query_pool_membership(conn, "2026Q3").empty


class TestCandidatePool:
    def test_upsert_and_query_candidates(self, conn):
        cand = {
            "ticker": "VRT",
            "name": "Vertiv Holdings",
            "leg": "US",
            "layer": "L1",
            "source": "capex_radar",
            "discovered_at": date(2026, 6, 1),
            "status": "discovered",
            "pure_play_est": 45.0,
            "supply_role": "Liquid cooling and power management",
            "key_customers_json": ["NVDA", "MSFT"],
            "notes": "Fastest growing cooling vendor",
        }
        upsert_candidate(conn, cand)
        df = query_candidates(conn)
        assert len(df) == 1
        assert df.iloc[0]["ticker"] == "VRT"
        assert df.iloc[0]["supply_role"] == "Liquid cooling and power management"
        assert "NVDA" in df.iloc[0]["key_customers_json"]

    def test_filter_candidates(self, conn):
        upsert_candidate(conn, {"ticker": "US1", "leg": "US", "status": "qualified"})
        upsert_candidate(conn, {"ticker": "CN1", "leg": "China", "status": "discovered"})
        
        us_df = query_candidates(conn, leg="US")
        assert len(us_df) == 1
        assert us_df.iloc[0]["ticker"] == "US1"

        qual_df = query_candidates(conn, status="qualified")
        assert len(qual_df) == 1
        assert qual_df.iloc[0]["ticker"] == "US1"

    def test_update_candidate_status(self, conn):
        upsert_candidate(conn, {"ticker": "TEST", "leg": "US", "status": "discovered"})
        update_candidate_status(conn, "TEST", "monitored", notes="Promoted to watch")
        df = query_candidates(conn, status="monitored")
        assert len(df) == 1
        assert df.iloc[0]["notes"] == "Promoted to watch"


class TestInvestmentTheses:
    def test_upsert_and_query_theses(self, conn):
        thesis = {
            "thesis_id": "th-001",
            "ticker": "NVDA",
            "as_of_date": date(2026, 6, 1),
            "thesis_type": "garp_value",
            "title": "Blackwell transition margin inflection",
            "bull_case": "Blackwell ultra demand accelerates",
            "bear_case": "ASIC competition and power bottleneck",
            "synthesis": "Strong buy in D3-D5 range",
            "valuation_entry_zone": "Forward P/E < 28",
            "invalidation_criteria": "Gross margin drops below 70%",
            "confidence_score": 85.0,
            "catalysts_json": ["GTC conference", "Q2 earnings"],
            "model": "gemini-3.7-flash",
        }
        upsert_thesis(conn, thesis)
        df = query_theses(conn, ticker="NVDA")
        assert len(df) == 1
        assert df.iloc[0]["thesis_type"] == "garp_value"
        assert df.iloc[0]["confidence_score"] == 85.0
        assert "GTC conference" in df.iloc[0]["catalysts_json"]

    def test_query_theses_filtering(self, conn):
        upsert_thesis(conn, {
            "thesis_id": "t1", "ticker": "T1", "as_of_date": date(2026, 6, 1),
            "thesis_type": "long_opportunity", "title": "T1 thesis"
        })
        upsert_thesis(conn, {
            "thesis_id": "t2", "ticker": "T2", "as_of_date": date(2026, 6, 1),
            "thesis_type": "froth_short", "title": "T2 thesis"
        })
        short_df = query_theses(conn, thesis_type="froth_short")
        assert len(short_df) == 1
        assert short_df.iloc[0]["ticker"] == "T2"


class TestInvestmentDecisionRecords:
    def test_upsert_and_query_idr(self, conn):
        idr = {
            "idr_id": "idr-nvda-001",
            "ticker": "NVDA",
            "name": "NVIDIA Corp",
            "as_of_date": date(2026, 6, 1),
            "stage": "thesis_formulated",
            "trigger_type": "radar_scan",
            "trigger_summary": "NVDA entered D4 with 90% ROE",
            "observed_metrics_json": {"arf": 62.5, "decile": 4, "roe": 0.90},
            "leg": "US",
            "layer": "L2",
            "cost_of_equity": 0.10,
            "policy_rules_json": ["WACC Hurdle >= 10.0%", "Froth exclusion"],
            "bull_arguments_json": ["Blackwell ramp", "Software moat"],
            "bear_arguments_json": ["Hyperscaler capex moderation"],
            "deliberation_synthesis": "Compelling GARP risk/reward",
            "gate_verdict": "PASSED",
            "gate_details": "G3 Gate: Passed all risk predicates",
            "froth_flag": False,
            "hurdle_met": True,
            "recommended_action": "BUY_ZONE",
            "valuation_entry_zone": "Forward P/E < 30",
            "invalidation_criteria": "Gross margin compresses below 70%",
            "confidence_score": 88.0,
            "catalysts_json": ["Blackwell volume ramp", "Q2 Earnings"],
            "citations_json": [{"title": "SEC 10-K", "uri": "https://sec.gov/edgar"}],
            "model": "gemini-3.8-flash",
        }
        upsert_idr(conn, idr)

        df = query_idrs(conn, ticker="NVDA")
        assert len(df) == 1
        row = df.iloc[0]
        assert row["idr_id"] == "idr-nvda-001"
        assert row["stage"] == "thesis_formulated"
        assert row["gate_verdict"] == "PASSED"
        assert row["recommended_action"] == "BUY_ZONE"
        assert "Blackwell ramp" in row["bull_arguments_json"]
        assert "Gross margin compresses" in row["invalidation_criteria"]

        # Also verify opportunity_states auto-updated
        st_df = query_opportunity_states(conn, stage="thesis_formulated")
        assert len(st_df) == 1
        assert st_df.iloc[0]["ticker"] == "NVDA"
        assert st_df.iloc[0]["latest_idr_id"] == "idr-nvda-001"
        assert st_df.iloc[0]["valuation_entry_zone"] == "Forward P/E < 30"

    def test_partial_update_preserves_stored_fields(self, conn):
        """Annotating an IDR must not reset machine-generated audit fields."""
        upsert_idr(conn, {
            "idr_id": "idr-nvda-partial",
            "ticker": "NVDA",
            "name": "NVIDIA Corp",
            "as_of_date": date(2026, 6, 1),
            "stage": "thesis_formulated",
            "gate_verdict": "BLOCKED_FROTH",
            "gate_details": "G3 Gate: froth-flagged",
            "recommended_action": "AVOID_FROTH",
            "invalidation_criteria": "P/S above 30 for two quarters",
            "froth_flag": True,
            "hurdle_met": False,
            "confidence_score": 75.0,
        })
        created_at = query_idrs(conn, ticker="NVDA").iloc[0]["created_at"]

        upsert_idr(conn, {
            "idr_id": "idr-nvda-partial",
            "ticker": "NVDA",
            "as_of_date": date(2026, 6, 1),
            "human_pm_decision": "approved_override",
        })

        row = query_idrs(conn, ticker="NVDA").iloc[0]
        assert row["gate_verdict"] == "BLOCKED_FROTH"
        assert row["gate_details"] == "G3 Gate: froth-flagged"
        assert row["recommended_action"] == "AVOID_FROTH"
        assert row["invalidation_criteria"] == "P/S above 30 for two quarters"
        assert bool(row["froth_flag"]) is True
        assert bool(row["hurdle_met"]) is False
        assert row["confidence_score"] == 75.0
        assert row["human_pm_decision"] == "approved_override"
        assert row["created_at"] == created_at

    def test_new_idr_does_not_regress_advanced_stage(self, conn):
        """Generating a fresh card must not reopen a harvested/invalidated name."""
        upsert_idr(conn, {
            "idr_id": "idr-nvda-1",
            "ticker": "NVDA",
            "as_of_date": date(2026, 6, 1),
            "stage": "thesis_formulated",
        })
        update_opportunity_stage(conn, ticker="NVDA", stage="harvested")

        upsert_idr(conn, {
            "idr_id": "idr-nvda-2",
            "ticker": "NVDA",
            "as_of_date": date(2026, 6, 2),
            "stage": "thesis_formulated",
        })

        state = query_opportunity_states(conn).iloc[0]
        assert state["current_stage"] == "harvested"
        assert state["latest_idr_id"] == "idr-nvda-2"

    def test_model_dump_does_not_erase_pm_annotations(self, conn):
        """A recompiled IDR merges onto PM annotations instead of clearing them."""
        from arf.agent.schemas import InvestmentDecisionRecord

        idr = InvestmentDecisionRecord(
            idr_id="idr-nvda-pm-test",
            ticker="NVDA",
            name="NVIDIA Corp",
            as_of_date="2026-06-01",
            valuation_entry_zone="Forward P/E < 30",
        )
        upsert_idr(conn, idr.model_dump(exclude_unset=True))

        # Human PM annotates the decision
        upsert_idr(conn, {
            "idr_id": "idr-nvda-pm-test",
            "ticker": "NVDA",
            "as_of_date": date(2026, 6, 1),
            "human_pm_decision": "approved_override",
            "human_pm_notes": "Valuation pull-back confirmed with research committee",
        })

        # Pipeline re-runs card generation on the same date. ``exclude_unset``
        # omits human_pm_decision/human_pm_notes entirely.
        upsert_idr(conn, idr.model_dump(exclude_unset=True))

        row = query_idrs(conn, ticker="NVDA").iloc[0]
        assert row["human_pm_decision"] == "approved_override"
        assert row["human_pm_notes"] == "Valuation pull-back confirmed with research committee"

        st_row = query_opportunity_states(conn).iloc[0]
        assert st_row["valuation_entry_zone"] == "Forward P/E < 30"
        assert st_row["valuation_entry_zone"] != "None"

    def test_explicit_none_retracts_pm_annotation(self, conn):
        """An explicit None clears a sign-off; only an absent key preserves it."""
        base = {
            "idr_id": "idr-nvda-retract",
            "ticker": "NVDA",
            "as_of_date": date(2026, 6, 1),
        }
        upsert_idr(conn, {**base, "human_pm_decision": "approved_override"})
        upsert_idr(conn, {**base, "human_pm_decision": None})

        row = query_idrs(conn, ticker="NVDA").iloc[0]
        assert row["human_pm_decision"] is None or pd.isna(row["human_pm_decision"])

    def test_minimal_idr_does_not_claim_gate_passed(self, conn):
        """A record with no gate evaluation must not look like a clean pass."""
        upsert_idr(conn, {
            "idr_id": "idr-minimal",
            "ticker": "NVDA",
            "as_of_date": date(2026, 6, 1),
        })

        row = query_idrs(conn, ticker="NVDA").iloc[0]
        assert row["gate_verdict"] is None or pd.isna(row["gate_verdict"])
        assert row["hurdle_met"] is None or pd.isna(row["hurdle_met"])

    def test_stage_normalized_before_storage(self, conn):
        """A mixed-case stage must be stored in canonical form."""
        upsert_idr(conn, {
            "idr_id": "idr-case",
            "ticker": "NVDA",
            "as_of_date": date(2026, 6, 1),
            "stage": "HARVESTED",
        })

        row = query_idrs(conn, ticker="NVDA").iloc[0]
        assert row["stage"] == "harvested"
        assert len(query_opportunity_states(conn, stage="harvested")) == 1

    def test_empty_name_does_not_overwrite_state_name(self, conn):
        """An IDR without a name must not replace the stored friendly name."""
        upsert_idr(conn, {
            "idr_id": "idr-name-1",
            "ticker": "AMD",
            "name": "Advanced Micro Devices",
            "as_of_date": date(2026, 6, 1),
        })
        upsert_idr(conn, {
            "idr_id": "idr-name-2",
            "ticker": "AMD",
            "name": "",
            "as_of_date": date(2026, 6, 2),
        })

        state = query_opportunity_states(conn).iloc[0]
        assert state["name"] == "Advanced Micro Devices"

    def test_json_columns_preserve_types_and_shapes(self, conn):
        """Stored JSON keeps native types, normalizes keys, and nulls object fields."""
        upsert_idr(conn, {
            "idr_id": "idr-json",
            "ticker": "NVDA",
            "as_of_date": date(2026, 6, 1),
            "observed_metrics": None,
            "catalysts_json": [],
        })

        row = query_idrs(conn, ticker="NVDA").iloc[0]
        assert json.loads(row["observed_metrics_json"]) is None
        assert json.loads(row["catalysts_json"]) == []
        assert json.loads(row["policy_rules_json"]) == []

    def test_stage_rank_and_json_dumps_safe(self):
        import numpy as np

        from arf.db import _json_dumps_safe, _stage_rank

        assert _stage_rank("HARVESTED") == _stage_rank("harvested") == 6
        assert _stage_rank("Invalidated") == 7
        assert _stage_rank("unknown_stage") == -1

        payload = {
            "as_of": date(2026, 6, 1),
            "int_val": np.int64(42),
            "float_val": np.float64(3.14),
            "flag": np.bool_(True),
            "nan": float("nan"),
        }
        parsed = json.loads(_json_dumps_safe(payload))
        # Numbers must stay numbers: stringifying them breaks numeric consumers.
        assert parsed["int_val"] == 42 and isinstance(parsed["int_val"], int)
        assert parsed["float_val"] == 3.14
        assert parsed["flag"] is True
        assert parsed["as_of"] == "2026-06-01"
        assert parsed["nan"] is None

        # ``default=`` never applies to dict keys; they must be normalized too.
        keyed = json.loads(_json_dumps_safe({date(2026, 6, 1): {"np": np.int64(1)}}))
        assert keyed == {"2026-06-01": {"np": 1}}

        # None is a JSON null, not an empty list.
        assert json.loads(_json_dumps_safe(None)) is None

    def test_query_idrs_filtering(self, conn):
        upsert_idr(conn, {
            "idr_id": "idr-1", "ticker": "T1", "as_of_date": date(2026, 6, 1),
            "stage": "thesis_formulated", "gate_verdict": "PASSED"
        })
        upsert_idr(conn, {
            "idr_id": "idr-2", "ticker": "T2", "as_of_date": date(2026, 6, 1),
            "stage": "active_watch", "gate_verdict": "PASSED"
        })

        watch_df = query_idrs(conn, stage="active_watch")
        assert len(watch_df) == 1
        assert watch_df.iloc[0]["ticker"] == "T2"

        t1_df = query_idrs(conn, ticker="T1")
        assert len(t1_df) == 1
        assert t1_df.iloc[0]["idr_id"] == "idr-1"


class TestThesisGatePersistence:
    def test_query_theses_joined_gate_verdict(self, conn):
        upsert_idr(conn, {
            "idr_id": "idr-badge-1",
            "ticker": "NVDA",
            "as_of_date": date(2026, 6, 1),
            "gate_verdict": "BLOCKED_FROTH",
            "recommended_action": "AVOID_FROTH",
        })
        upsert_thesis(conn, {
            "thesis_id": "th-badge-1",
            "idr_id": "idr-badge-1",
            "ticker": "NVDA",
            "as_of_date": date(2026, 6, 1),
            "thesis_type": "long_opportunity",
            "title": "NVDA thesis",
        })

        row = query_theses(conn, ticker="NVDA").iloc[0]
        assert row["idr_id"] == "idr-badge-1"
        assert row["gate_verdict"] == "BLOCKED_FROTH"
        assert row["recommended_action"] == "AVOID_FROTH"


class TestOpportunityStates:
    def test_update_opportunity_stage_can_explicitly_clear_fields(self, conn):
        update_opportunity_stage(
            conn,
            ticker="CLEAR_ME",
            stage="invalidated",
            valuation_entry_zone="P/E < 20",
            invalidation_criteria="Revenue drops below 80%",
            notes="Original note",
        )
        update_opportunity_stage(
            conn,
            ticker="CLEAR_ME",
            stage="invalidated",
            valuation_entry_zone="",
            invalidation_criteria="",
            notes="",
        )
        row = query_opportunity_states(conn, stage="invalidated").iloc[0]
        assert row["valuation_entry_zone"] == ""
        assert row["invalidation_criteria"] == ""
        assert row["notes"] == ""

    def test_stage_lifecycle_transitions(self, conn):
        update_opportunity_stage(
            conn, ticker="300308.SZ", stage="discovered",
            name="Innolight", leg="China", layer="L3",
            notes="Found by optical transceiver scan"
        )
        df1 = query_opportunity_states(conn)
        assert len(df1) == 1
        assert df1.iloc[0]["current_stage"] == "discovered"

        # Transition to thesis_formulated with IDR link
        update_opportunity_stage(
            conn, ticker="300308.SZ", stage="thesis_formulated",
            latest_idr_id="idr-inno-001",
            valuation_entry_zone="P/E < 25, CYQ support ¥115",
            invalidation_criteria="Optical export revenue drops > 15%"
        )
        df2 = query_opportunity_states(conn)
        assert len(df2) == 1
        assert df2.iloc[0]["current_stage"] == "thesis_formulated"
        assert df2.iloc[0]["latest_idr_id"] == "idr-inno-001"
        assert df2.iloc[0]["name"] == "Innolight"

        # Transition to active_watch
        update_opportunity_stage(conn, ticker="300308.SZ", stage="active_watch")
        df3 = query_opportunity_states(conn, stage="active_watch")
        assert len(df3) == 1
        assert df3.iloc[0]["ticker"] == "300308.SZ"
        assert df3.iloc[0]["valuation_entry_zone"] == "P/E < 25, CYQ support ¥115"


class TestSupplyChainLinks:
    def test_upsert_and_query_links(self, conn):
        links = [
            {
                "supplier_ticker": "300308.SZ",
                "customer_ticker": "NVDA",
                "revenue_share_pct": 35.0,
                "bom_component_pct": 4.5,
                "relationship_type": "optical",
                "verified_source": "10-K Customer Mention",
                "notes": "800G optical transceivers for DGX systems",
            },
            {
                "supplier_ticker": "TSM",
                "customer_ticker": "NVDA",
                "revenue_share_pct": 11.0,
                "bom_component_pct": 22.0,
                "relationship_type": "foundry",
                "verified_source": "Annual Report",
                "notes": "4N/3nm wafers and CoWoS packaging",
            },
        ]
        upsert_supply_chain_links(conn, links)

        # Query all
        all_links = query_supply_chain_links(conn)
        assert len(all_links) == 2

        # Query by customer
        nvda_suppliers = query_supply_chain_links(conn, customer_ticker="NVDA")
        assert len(nvda_suppliers) == 2
        assert set(nvda_suppliers["supplier_ticker"]) == {"300308.SZ", "TSM"}

        # Query by supplier
        tsm_customers = query_supply_chain_links(conn, supplier_ticker="TSM")
        assert len(tsm_customers) == 1
        assert tsm_customers.iloc[0]["customer_ticker"] == "NVDA"
        assert tsm_customers.iloc[0]["bom_component_pct"] == 22.0


class TestForecasts:
    def test_upsert_and_query_forecasts(self, conn):
        forecasts = [
            {
                "ticker": "NVDA",
                "as_of_date": date(2026, 10, 28),
                "horizon_days": 90,
                "predicted_rev_growth": 0.45,
                "consensus_rev_growth": 0.32,
                "expected_beat_pct": 0.13,
                "eps_surprise_prob": 0.82,
                "fair_value_p10": 135.0,
                "fair_value_p50": 165.0,
                "fair_value_p90": 200.0,
                "expected_return_p50": 0.22,
                "regime_breakout_prob": 0.75,
                "chip_concentration_ratio": 0.08,
                "model_version": "v1.0",
            },
            {
                "ticker": "300308.SZ",
                "as_of_date": date(2026, 10, 28),
                "horizon_days": 90,
                "predicted_rev_growth": 0.65,
                "consensus_rev_growth": 0.42,
                "expected_beat_pct": 0.23,
                "eps_surprise_prob": 0.88,
                "fair_value_p10": 110.0,
                "fair_value_p50": 145.0,
                "fair_value_p90": 175.0,
                "expected_return_p50": 0.35,
                "regime_breakout_prob": 0.80,
                "chip_concentration_ratio": 0.06,
                "model_version": "v1.0",
            },
        ]
        upsert_forecasts(conn, forecasts)

        df = query_forecasts(conn, horizon_days=90)
        assert len(df) == 2
        # Ordered by expected_beat_pct desc: 300308.SZ (0.23) should be first
        assert df.iloc[0]["ticker"] == "300308.SZ"
        assert df.iloc[0]["expected_beat_pct"] == 0.23
        assert df.iloc[1]["ticker"] == "NVDA"

        # Query single ticker
        nvda_df = query_forecasts(conn, ticker="NVDA")
        assert len(nvda_df) == 1
        assert nvda_df.iloc[0]["fair_value_p50"] == 165.0

        # Query latest
        latest_df = query_latest_forecasts(conn, horizon_days=90)
        assert len(latest_df) == 2
        assert latest_df.iloc[0]["ticker"] == "300308.SZ"

    def test_upsert_appends_revisions_and_keeps_latest_query(self, conn):
        key = {
            "ticker": "NVDA",
            "as_of_date": date(2026, 10, 28),
            "horizon_days": 90,
            "model_version": "v1.0",
        }
        upsert_forecasts(
            conn,
            [{**key, "predicted_rev_growth": 0.30, "expected_beat_pct": 0.05}],
        )
        upsert_forecasts(
            conn,
            [{**key, "predicted_rev_growth": 0.50, "expected_beat_pct": 0.20}],
        )

        revisions = query_forecast_revisions(conn, ticker="NVDA")
        latest = query_forecasts(conn, ticker="NVDA")
        assert revisions["revision"].tolist() == [1, 2]
        assert revisions["predicted_rev_growth"].tolist() == [0.30, 0.50]
        assert len(latest) == 1
        assert latest.iloc[0]["predicted_rev_growth"] == 0.50

    def test_init_backfills_legacy_forecast_once(self, tmp_path):
        db_path = tmp_path / "legacy_forecasts.db"
        legacy = duckdb.connect(str(db_path))
        legacy.execute(_SCHEMA_FORECASTS)
        legacy.execute(
            """
            INSERT INTO forecasts (
                ticker, as_of_date, horizon_days, predicted_rev_growth,
                model_version, created_at
            ) VALUES (
                'NVDA', DATE '2026-10-28', 90, 0.42, 'v1.0',
                TIMESTAMP '2026-10-28 20:00:00'
            )
            """
        )
        legacy.close()

        migrated = init_db(db_path)
        assert query_forecast_revisions(migrated, ticker="NVDA")[
            ["revision", "predicted_rev_growth"]
        ].values.tolist() == [[1, 0.42]]
        migrated.close()

        reopened = init_db(db_path)
        assert len(query_forecast_revisions(reopened, ticker="NVDA")) == 1
        reopened.close()


class TestDiligenceAssessments:
    def _sample_assessment(
        self,
        *,
        scorecard_id: str = "wrapper_red_flag_audit",
        ticker: str | None = "NVDA",
        as_of: date = date(2026, 12, 1),
        verdict: str = "GO",
        weighted_score: float = 8.2,
    ):
        from arf.diligence import CriterionResult, DiligenceAssessment

        return DiligenceAssessment(
            scorecard_id=scorecard_id,
            scorecard_name="48-Hour Red-Flag Wrapper Audit",
            target_name="NVIDIA",
            ticker=ticker,
            as_of_date=as_of,
            evaluator="ARF Desk",
            weighted_score=weighted_score,
            verdict=verdict,  # type: ignore[arg-type]
            critical_vetoes=["Gross Margin Trap"] if verdict != "GO" else [],
            results=[
                CriterionResult(
                    id="c1",
                    criterion="Gross Margin Trap",
                    weight=0.15,
                    score=8.0 if verdict == "GO" else 2.0,
                    weighted_contribution=1.2 if verdict == "GO" else 0.3,
                    is_critical_veto=verdict != "GO",
                    note="Verified in 10-K",
                )
            ],
            quant_context={"arf": 62.5, "ps_ratio": 21.0},
            executive_summary="Solid moat.",
        )

    def test_save_generates_id_and_is_append_only(self, conn):
        a1 = self._sample_assessment(as_of=date(2026, 12, 1))
        aid = save_diligence_assessment(
            conn, a1, created_at=datetime(2026, 12, 1, 10, 0, 0)
        )
        assert aid.startswith("dd_wrapper_red_flag_audit_20261201_")
        assert len(aid.rsplit("_", 1)[-1]) == 6

        explicit = save_diligence_assessment(
            conn,
            self._sample_assessment(ticker="pltr", verdict="NO_GO", weighted_score=3.8),
            assessment_id="dd_custom_001",
            created_at=datetime(2026, 12, 1, 11, 0, 0),
        )
        assert explicit == "dd_custom_001"

        with pytest.raises(duckdb.ConstraintException):
            save_diligence_assessment(conn, a1, assessment_id="dd_custom_001")

        df = query_diligence_assessments(conn)
        assert df["assessment_id"].tolist() == ["dd_custom_001", aid]
        assert df.iloc[0]["ticker"] == "PLTR"
        assert json.loads(df.iloc[0]["critical_vetoes_json"]) == ["Gross Margin Trap"]
        assert json.loads(df.iloc[0]["quant_context_json"]) == {"arf": 62.5, "ps_ratio": 21.0}

    def test_query_filters_and_limit(self, conn):
        save_diligence_assessment(
            conn,
            self._sample_assessment(scorecard_id="wrapper_red_flag_audit", ticker="NVDA", verdict="GO"),
            assessment_id="a1",
            created_at=datetime(2026, 12, 1, 8, 0, 0),
        )
        save_diligence_assessment(
            conn,
            self._sample_assessment(scorecard_id="ai_biopharma_wetlab_diligence", ticker="2228.HK", verdict="CONDITIONAL"),
            assessment_id="a2",
            created_at=datetime(2026, 12, 1, 9, 0, 0),
        )
        save_diligence_assessment(
            conn,
            self._sample_assessment(scorecard_id="wrapper_red_flag_audit", ticker="CRWV", verdict="NO_GO"),
            assessment_id="a3",
            created_at=datetime(2026, 12, 1, 10, 0, 0),
        )

        assert query_diligence_assessments(conn, scorecard_id="ai_biopharma_wetlab_diligence")["assessment_id"].tolist() == ["a2"]
        assert query_diligence_assessments(conn, ticker="nvda")["assessment_id"].tolist() == ["a1"]
        assert query_diligence_assessments(conn, verdict="no_go")["assessment_id"].tolist() == ["a3"]
        assert query_diligence_assessments(conn, limit=2)["assessment_id"].tolist() == ["a3", "a2"]

    def test_archive_row_reconstructs_assessment_without_ticker(self, conn):
        from webapp.diligence_views import _assessment_from_archive

        original = self._sample_assessment(ticker=None)
        save_diligence_assessment(conn, original, assessment_id="archived")
        row = query_diligence_assessments(conn).iloc[0]

        restored = _assessment_from_archive(row)
        assert restored.ticker is None
        assert restored.as_of_date == original.as_of_date
        assert restored.weighted_score == original.weighted_score
        assert restored.results == original.results

    def test_legacy_missing_table_returns_empty_canonical_df(self, tmp_path):
        legacy = duckdb.connect(str(tmp_path / "no_diligence_table.db"))
        try:
            df = query_diligence_assessments(legacy)
        finally:
            legacy.close()

        assert df.empty
        assert list(df.columns) == [
            "assessment_id",
            "scorecard_id",
            "scorecard_name",
            "target_name",
            "ticker",
            "as_of_date",
            "evaluator",
            "weighted_score",
            "verdict",
            "critical_vetoes_json",
            "results_json",
            "quant_context_json",
            "executive_summary",
            "created_at",
        ]


class TestDailyMtmStorage:
    def test_upsert_technical_metrics_preserves_other_legs_same_date(self, conn):
        from arf.db import query_technical_metrics, upsert_technical_metrics

        d = date(2026, 12, 27)
        cn_df = pd.DataFrame([{"ticker": "300308.SZ", "technical_score": 78.0, "rsi": 60.0}])
        us_df = pd.DataFrame([{"ticker": "NVDA", "technical_score": 84.0, "rsi": 65.0}])

        upsert_technical_metrics(conn, cn_df, d)
        upsert_technical_metrics(conn, us_df, d)

        got = query_technical_metrics(conn, d).set_index("ticker")
        assert set(got.index) == {"300308.SZ", "NVDA"}
        assert got.loc["300308.SZ", "technical_score"] == pytest.approx(78.0)
        assert got.loc["NVDA", "technical_score"] == pytest.approx(84.0)

        # Updating one ticker replaces only that ticker on the same date.
        upsert_technical_metrics(
            conn, pd.DataFrame([{"ticker": "NVDA", "technical_score": 88.0, "rsi": 68.0}]), d
        )
        got2 = query_technical_metrics(conn, d).set_index("ticker")
        assert set(got2.index) == {"300308.SZ", "NVDA"}
        assert got2.loc["300308.SZ", "technical_score"] == pytest.approx(78.0)
        assert got2.loc["NVDA", "technical_score"] == pytest.approx(88.0)

    def test_portfolio_mtm_history_roundtrip_and_idempotent_replace(self, conn):
        from arf.db import query_portfolio_mtm_history, upsert_portfolio_mtm_history

        d1 = date(2026, 12, 24)
        d2 = date(2026, 12, 25)
        pos_cn = pd.DataFrame([{"ticker": "300308.SZ", "shares": 40, "market_value_base": 18000.0}])
        pos_us = pd.DataFrame([{"ticker": "NVDA", "shares": 13, "market_value_base": 1900.0}])

        upsert_portfolio_mtm_history(
            conn,
            summary={
                "portfolio_id": "cn_hk_100k", "leg": "China", "currency": "CNY",
                "initial_capital": 100_000.0, "cash_reserve": 6_000.0, "cost_invested": 94_000.0,
                "market_value": 92_000.0, "nav": 98_000.0, "unrealized_pnl": -2_000.0,
                "total_return_pct": -0.02, "invested_pct": 0.9388,
            },
            positions_df=pos_cn, as_of_date=d1,
            benchmark="510300.SH", benchmark_close=4.0, fx_rates={"USD": 1.0, "CNY": 6.7},
        )
        upsert_portfolio_mtm_history(
            conn,
            summary={
                "portfolio_id": "us_10k", "leg": "US", "currency": "USD",
                "initial_capital": 10_000.0, "cash_reserve": 400.0, "cost_invested": 9_600.0,
                "market_value": 9_700.0, "nav": 10_100.0, "unrealized_pnl": 100.0,
                "total_return_pct": 0.01, "invested_pct": 0.9604,
            },
            positions_df=pos_us, as_of_date=d1,
            benchmark="SPY", benchmark_close=740.0, fx_rates={"USD": 1.0},
        )
        # Replace cn_hk_100k for d1 and add d2; us_10k must stay intact.
        upsert_portfolio_mtm_history(
            conn,
            summary={
                "portfolio_id": "cn_hk_100k", "leg": "China", "currency": "CNY",
                "initial_capital": 100_000.0, "cash_reserve": 6_000.0, "cost_invested": 94_000.0,
                "market_value": 93_000.0, "nav": 99_000.0, "unrealized_pnl": -1_000.0,
                "total_return_pct": -0.01, "invested_pct": 0.9394,
            },
            positions_df=pos_cn, as_of_date=d1,
            benchmark="510300.SH", benchmark_close=4.05, fx_rates={"USD": 1.0, "CNY": 6.71},
        )
        upsert_portfolio_mtm_history(
            conn,
            summary={
                "portfolio_id": "cn_hk_100k", "leg": "China", "currency": "CNY",
                "initial_capital": 100_000.0, "cash_reserve": 6_000.0, "cost_invested": 94_000.0,
                "market_value": 95_000.0, "nav": 101_000.0,
                "open_unrealized_pnl": 2_000.0, "realized_pnl": -1_000.0,
                "total_pnl": 1_000.0, "unrealized_pnl": 2_000.0,
                "total_return_pct": 0.01, "invested_pct": 0.9406,
            },
            positions_df=pos_cn, as_of_date=d2,
            benchmark="510300.SH", benchmark_close=4.10, fx_rates={"USD": 1.0, "CNY": 6.72},
        )

        all_rows = query_portfolio_mtm_history(conn)
        assert len(all_rows) == 3

        cn_rows = query_portfolio_mtm_history(conn, "cn_hk_100k")
        assert len(cn_rows) == 2
        assert list(cn_rows["nav"]) == pytest.approx([99_000.0, 101_000.0])
        assert cn_rows.iloc[1]["unrealized_pnl"] == pytest.approx(2_000.0)
        assert cn_rows.iloc[1]["open_unrealized_pnl"] == pytest.approx(2_000.0)
        assert cn_rows.iloc[1]["realized_pnl"] == pytest.approx(-1_000.0)
        assert cn_rows.iloc[1]["total_pnl"] == pytest.approx(1_000.0)

        us_rows = query_portfolio_mtm_history(conn, "us_10k")
        assert len(us_rows) == 1
        assert us_rows.iloc[0]["nav"] == pytest.approx(10_100.0)

        # Point-in-time end_date filter excludes rows after d1.
        pit_rows = query_portfolio_mtm_history(conn, "cn_hk_100k", end_date=d1)
        assert len(pit_rows) == 1
        assert pit_rows.iloc[0]["as_of_date"].date() == d1

    def test_upsert_daily_prices_preserves_older_history(self, conn):
        from arf.db import query_daily_prices, upsert_daily_prices

        full = pd.DataFrame([
            {"ticker": "SPY", "date": date(2026, 10, 1), "open": 700.0, "high": 705.0, "low": 698.0, "close": 702.0, "volume": 100.0},
            {"ticker": "SPY", "date": date(2026, 12, 23), "open": 735.0, "high": 739.0, "low": 734.0, "close": 738.0, "volume": 200.0},
        ])
        upsert_daily_prices(conn, full)

        # Upsert a shorter slice replacing 12-23 and adding 12-24; 10-01 must remain.
        short = pd.DataFrame([
            {"ticker": "SPY", "date": date(2026, 12, 23), "open": 735.0, "high": 740.0, "low": 734.0, "close": 739.0, "volume": 250.0},
            {"ticker": "SPY", "date": date(2026, 12, 24), "open": 739.0, "high": 742.0, "low": 738.0, "close": 741.0, "volume": 180.0},
        ])
        upsert_daily_prices(conn, short)

        got = query_daily_prices(conn, "SPY").set_index(
            query_daily_prices(conn, "SPY")["date"].dt.date
        )
        assert list(got.index) == [date(2026, 10, 1), date(2026, 12, 23), date(2026, 12, 24)]
        assert got.loc[date(2026, 10, 1), "close"] == pytest.approx(702.0)
        assert got.loc[date(2026, 12, 23), "close"] == pytest.approx(739.0)
        assert got.loc[date(2026, 12, 24), "close"] == pytest.approx(741.0)

    def test_universe_dynamic_upsert_ttl_and_expire(self, conn):
        from arf.db import (
            expire_stale_hotspots,
            query_universe_dynamic,
            upsert_universe_dynamic,
        )

        written = upsert_universe_dynamic(conn, [
            {
                "ticker": "ant",
                "name": "Anthropic",
                "leg": "US",
                "cohort": "newcomer",
                "pool": "2027-01",
                "source": "ipo_graduation",
                "replaces_ticker": "ANTHROPIC",
                "expires_at": None,
            },
            {
                "ticker": "300888.SZ",
                "name": "ExpiredHot",
                "leg": "China",
                "cohort": "hotspot",
                "pool": "2027-01",
                "source": "market_hotspot",
                "expires_at": date(2026, 12, 20),
            },
            {
                "ticker": "300999.SZ",
                "name": "FreshHot",
                "leg": "China",
                "cohort": "hotspot",
                "pool": "2027-01",
                "source": "market_hotspot",
                "expires_at": date(2027, 2, 20),
            },
        ])
        assert written == 3

        active_as_of = query_universe_dynamic(conn, as_of=date(2026, 12, 27), active_only=True)
        assert set(active_as_of["ticker"]) == {"ANT", "300999.SZ"}

        expired = expire_stale_hotspots(conn, date(2026, 12, 27))
        assert expired == 1
        still_active = query_universe_dynamic(conn, active_only=True)
        assert set(still_active["ticker"]) == {"ANT", "300999.SZ"}

    def test_portfolio_mtm_history_migrates_missing_pnl_columns(self, tmp_path):
        import duckdb

        from arf.db import init_db

        db_path = tmp_path / "legacy_mtm.db"
        raw = duckdb.connect(str(db_path))
        raw.execute(
            """
            CREATE TABLE portfolio_mtm_history (
                portfolio_id TEXT NOT NULL,
                as_of_date DATE NOT NULL,
                leg TEXT,
                currency TEXT NOT NULL,
                initial_capital DOUBLE,
                cash_reserve DOUBLE,
                cost_invested DOUBLE,
                market_value DOUBLE,
                nav DOUBLE NOT NULL,
                unrealized_pnl DOUBLE,
                total_return_pct DOUBLE,
                invested_pct DOUBLE,
                benchmark TEXT,
                benchmark_close DOUBLE,
                fx_rates_json TEXT,
                positions_json TEXT,
                recorded_at TIMESTAMP NOT NULL,
                PRIMARY KEY (portfolio_id, as_of_date)
            )
            """
        )
        raw.close()

        migrated = init_db(db_path)
        cols = {row[0] for row in migrated.execute("DESCRIBE portfolio_mtm_history").fetchall()}
        assert {"realized_pnl", "open_unrealized_pnl", "total_pnl"}.issubset(cols)
        migrated.close()



