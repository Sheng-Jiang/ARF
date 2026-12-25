from datetime import date

import pandas as pd
import pytest

from arf.db import init_db, upsert_daily_prices, upsert_snapshot
from arf.replay import (
    ReplayConfig,
    compute_forward_performance,
    point_in_time_snapshot,
    resolve_replay_end,
    run_replay_audit,
)


@pytest.fixture
def conn(tmp_path):
    connection = init_db(tmp_path / "replay.db")
    yield connection
    connection.close()


def _snapshot(
    ticker: str,
    snapshot_date: date,
    arf: float,
    leg: str = "US",
    cohort: str = "core",
) -> dict:
    return {
        "ticker": ticker,
        "as_of_date": snapshot_date,
        "leg": leg,
        "layer": "L2",
        "name": ticker,
        "cohort": cohort,
        "arf": arf,
        "e_score": arf - 5.0,
        "v_score": arf + 5.0,
        "implied_growth_gap": arf / 1000.0,
        "decile": 5,
        "froth_flag": False,
        "policy_premium": False,
        "data_source": "test",
        "currency": "USD",
        "fx_rate_usd": 1.0,
    }


def test_point_in_time_snapshot_uses_visible_whole_revision(conn):
    snapshot_date = date(2026, 1, 1)
    upsert_snapshot(
        conn,
        pd.DataFrame([_snapshot("NVDA", snapshot_date, 40.0)]),
        snapshot_date,
    )
    upsert_snapshot(
        conn,
        pd.DataFrame([_snapshot("NVDA", snapshot_date, 90.0)]),
        snapshot_date,
    )

    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-01-01 20:00:00'"
        " WHERE revision = 1"
    )
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-03-01 20:00:00'"
        " WHERE revision = 2"
    )

    january = point_in_time_snapshot(conn, date(2026, 1, 31))
    assert january.iloc[0]["arf"] == 40.0

    march = point_in_time_snapshot(conn, date(2026, 3, 31))
    assert march.iloc[0]["arf"] == 90.0


def test_point_in_time_snapshot_rejects_partial_later_revision(conn):
    snapshot_date = date(2026, 1, 1)
    upsert_snapshot(
        conn,
        pd.DataFrame([
            _snapshot("NVDA", snapshot_date, 40.0),
            _snapshot("AMD", snapshot_date, 30.0),
        ]),
        snapshot_date,
    )
    upsert_snapshot(
        conn,
        pd.DataFrame([_snapshot("NVDA", snapshot_date, 90.0)]),
        snapshot_date,
    )
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-01-01 20:00:00'"
        " WHERE revision = 1"
    )
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-03-01 20:00:00'"
        " WHERE revision = 2"
    )

    before = point_in_time_snapshot(conn, date(2026, 2, 1))
    assert set(before["ticker"]) == {"NVDA", "AMD"}
    assert before.set_index("ticker").loc["NVDA", "arf"] == 40.0

    after = point_in_time_snapshot(conn, date(2026, 3, 31))
    assert set(after["ticker"]) == {"NVDA"}
    assert after.iloc[0]["arf"] == 90.0


def test_forward_performance_censors_prices_after_evaluation_date(conn):
    as_of = date(2026, 1, 1)
    tickers = ("NVDA", "AMD")
    upsert_snapshot(
        conn,
        pd.DataFrame([_snapshot(ticker, as_of, float(i + 1)) for i, ticker in enumerate(tickers)]),
        as_of,
    )
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-01-01 20:00:00'"
    )
    prices = []
    for ticker in tickers:
        prices.extend([
            {
                "ticker": ticker,
                "date": as_of,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": 1000,
            },
            {
                "ticker": ticker,
                "date": date(2026, 3, 3),
                "open": 120.0,
                "high": 121.0,
                "low": 119.0,
                "close": 120.0,
                "volume": 1000,
            },
        ])
    upsert_daily_prices(conn, pd.DataFrame(prices))

    before_outcome = compute_forward_performance(
        conn,
        date(2026, 3, 1),
        ReplayConfig(horizons_days=(30,), min_common_tickers=2),
    )
    after_outcome = compute_forward_performance(
        conn,
        date(2026, 3, 31),
        ReplayConfig(horizons_days=(30,), min_common_tickers=2),
    )

    assert before_outcome == []
    assert len(after_outcome) == 3


def test_replay_audit_forward_ic_and_stability(conn):
    as_of = date(2026, 1, 1)
    later = date(2026, 2, 1)
    us_tickers = ("NVDA", "AMD", "MSFT", "PLTR", "ORCL", "CRM", "GOOGL", "META", "AMAT", "AVGO")
    china_tickers = tuple(f"CN{i:02}" for i in range(10))
    display_tickers = tuple(f"EU{i:02}" for i in range(10))
    upsert_snapshot(
        conn,
        pd.DataFrame([
            *[
                _snapshot(ticker, as_of, 80.0 - i * 7.0)
                for i, ticker in enumerate(us_tickers)
            ],
            *[
                _snapshot(ticker, as_of, 10.0 + i * 8.0, "China")
                for i, ticker in enumerate(china_tickers)
            ],
            *[
                _snapshot(ticker, as_of, 20.0 + i * 6.0, "Europe-ref")
                for i, ticker in enumerate(display_tickers)
            ],
        ]),
        as_of,
    )
    upsert_snapshot(
        conn,
        pd.DataFrame([
            *[
                _snapshot(ticker, later, 75.0 - i * 6.0)
                for i, ticker in enumerate(us_tickers)
            ],
            *[
                _snapshot(ticker, later, 15.0 + i * 7.0, "China")
                for i, ticker in enumerate(china_tickers)
            ],
            *[
                _snapshot(ticker, later, 25.0 + i * 5.0, "Europe-ref")
                for i, ticker in enumerate(display_tickers)
            ],
        ]),
        later,
    )
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-01-01 20:00:00'"
        " WHERE as_of_date = '2026-01-01'"
    )
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-02-01 20:00:00'"
        " WHERE as_of_date = '2026-02-01'"
    )

    price_rows = []
    for i, ticker in enumerate((*us_tickers, *china_tickers, *display_tickers)):
        price_rows.extend([
            {
                "ticker": ticker,
                "date": as_of,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": 1000,
            },
            {
                "ticker": ticker,
                "date": later,
                "open": 106.0 + i,
                "high": 107.0 + i,
                "low": 105.0 + i,
                "close": 106.0 + i,
                "volume": 1000,
            },
            {
                "ticker": ticker,
                "date": date(2026, 3, 3),
                "open": 109.0 + i * 2,
                "high": 110.0 + i * 2,
                "low": 108.0 + i * 2,
                "close": 109.0 + i * 2,
                "volume": 1000,
            },
        ])
    upsert_daily_prices(conn, pd.DataFrame(price_rows))

    audit = run_replay_audit(
        conn,
        date(2026, 3, 31),
        ReplayConfig(horizons_days=(30,), min_common_tickers=10),
    )

    assert audit.snapshot_count == 2
    assert audit.revision_runs_checked == 2
    assert audit.snapshot_rows_checked == 60
    assert audit.first_snapshot_date == as_of
    assert audit.latest_snapshot_date == later
    assert audit.stability
    assert {row.leg for row in audit.stability} == {"US", "China"}
    assert all(row.cohort == "core" for row in audit.stability)
    assert all(row.common_ticker_count == 10 for row in audit.stability)
    assert audit.forward_performance
    assert {row.leg for row in audit.forward_performance} == {"US", "China"}
    assert all(row.cohort == "core" for row in audit.forward_performance)
    assert all(row.sample_count == 10 for row in audit.forward_performance)


def test_replay_keeps_newcomers_separate_from_core_when_included(conn):
    as_of = date(2026, 1, 1)
    later = date(2026, 2, 1)
    groups = {
        ("US", "core"): ["U1", "U2"],
        ("US", "newcomer"): ["UN1", "UN2"],
        ("China", "core"): ["C1", "C2"],
        ("China", "newcomer"): ["CN1", "CN2"],
    }

    for snapshot_date, reverse_groups in ((as_of, False), (later, True)):
        rows = []
        for group_index, ((leg, cohort), tickers) in enumerate(groups.items()):
            group_base = group_index * 100.0
            if reverse_groups:
                group_base = (3 - group_index) * 100.0
            rows.extend(
                _snapshot(
                    ticker,
                    snapshot_date,
                    group_base + index * 10.0,
                    leg,
                    cohort,
                )
                for index, ticker in enumerate(tickers)
            )
        upsert_snapshot(conn, pd.DataFrame(rows), snapshot_date)
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-01-01 20:00:00'"
        " WHERE as_of_date = '2026-01-01'"
    )
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-02-01 20:00:00'"
        " WHERE as_of_date = '2026-02-01'"
    )

    prices = []
    for ticker_index, ticker in enumerate(sum(groups.values(), [])):
        prices.extend([
            {
                "ticker": ticker,
                "date": as_of,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": 1000,
            },
            {
                "ticker": ticker,
                "date": later,
                "open": 106.0 + ticker_index,
                "high": 107.0 + ticker_index,
                "low": 105.0 + ticker_index,
                "close": 106.0 + ticker_index,
                "volume": 1000,
            },
            {
                "ticker": ticker,
                "date": date(2026, 3, 3),
                "open": 109.0 + ticker_index * 2,
                "high": 110.0 + ticker_index * 2,
                "low": 108.0 + ticker_index * 2,
                "close": 109.0 + ticker_index * 2,
                "volume": 1000,
            },
        ])
    upsert_daily_prices(conn, pd.DataFrame(prices))

    audit = run_replay_audit(
        conn,
        date(2026, 3, 31),
        ReplayConfig(
            horizons_days=(30,),
            min_common_tickers=2,
            core_only=False,
        ),
    )

    group_keys = {(row.leg, row.cohort) for row in audit.stability}
    assert group_keys == set(groups)
    forward_group_keys = {(row.leg, row.cohort) for row in audit.forward_performance}
    assert forward_group_keys == set(groups)


def test_replay_snapshot_visibility_uses_evaluation_cutoff_not_snapshot_date(conn):
    snapshot_date = date(2026, 1, 1)
    upsert_snapshot(
        conn,
        pd.DataFrame([_snapshot("NVDA", snapshot_date, 40.0)]),
        snapshot_date,
    )
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-01-02 08:00:00'"
    )

    audit = run_replay_audit(
        conn,
        date(2026, 3, 31),
        ReplayConfig(horizons_days=(30,), min_common_tickers=2),
    )

    assert audit.as_of_date == date(2026, 3, 31)
    assert audit.first_snapshot_date == snapshot_date
    assert audit.latest_snapshot_date == snapshot_date


def test_replay_rejects_cutoff_before_earliest_snapshot(conn):
    upsert_snapshot(
        conn,
        pd.DataFrame([_snapshot("NVDA", date(2026, 1, 1), 40.0)]),
        date(2026, 1, 1),
    )

    with pytest.raises(ValueError, match="earliest snapshot date is 2026-01-01"):
        resolve_replay_end(conn, date(2025, 12, 1))


def test_replay_strict_pit_excludes_later_restatements(conn):
    snapshot_date = date(2026, 1, 1)
    # Revision 1 ranks NVDA below AMD; Revision 2 (fetched Mar 1) flips the rank.
    upsert_snapshot(
        conn,
        pd.DataFrame([
            _snapshot("NVDA", snapshot_date, 20.0),
            _snapshot("AMD", snapshot_date, 80.0),
        ]),
        snapshot_date,
    )
    upsert_snapshot(
        conn,
        pd.DataFrame([
            _snapshot("NVDA", snapshot_date, 80.0),
            _snapshot("AMD", snapshot_date, 20.0),
        ]),
        snapshot_date,
    )
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-01-01 20:00:00'"
        " WHERE revision = 1"
    )
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-03-01 20:00:00'"
        " WHERE revision = 2"
    )

    # NVDA falls, AMD rises -> revision 1 yields IC = +1.0, revision 2 yields IC = -1.0.
    upsert_daily_prices(
        conn,
        pd.DataFrame([
            {"ticker": "NVDA", "date": snapshot_date, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000},
            {"ticker": "AMD", "date": snapshot_date, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000},
            {"ticker": "NVDA", "date": date(2026, 2, 1), "open": 80.0, "high": 81.0, "low": 79.0, "close": 80.0, "volume": 1000},
            {"ticker": "AMD", "date": date(2026, 2, 1), "open": 120.0, "high": 121.0, "low": 119.0, "close": 120.0, "volume": 1000},
        ]),
    )

    strict_rows = compute_forward_performance(
        conn,
        date(2026, 3, 31),
        ReplayConfig(horizons_days=(30,), min_common_tickers=2, strict_point_in_time=True),
        factors=("arf",),
    )
    default_rows = compute_forward_performance(
        conn,
        date(2026, 3, 31),
        ReplayConfig(horizons_days=(30,), min_common_tickers=2, strict_point_in_time=False),
        factors=("arf",),
    )

    assert len(strict_rows) == 1
    assert strict_rows[0].information_coefficient == pytest.approx(1.0)
    assert len(default_rows) == 1
    assert default_rows[0].information_coefficient == pytest.approx(-1.0)


def test_replay_strict_pit_metadata_and_horizon_validation(conn):
    d1 = date(2026, 1, 1)
    d2 = date(2026, 2, 1)
    upsert_snapshot(
        conn,
        pd.DataFrame([_snapshot("NVDA", d1, 40.0), _snapshot("AMD", d1, 60.0)]),
        d1,
    )
    upsert_snapshot(
        conn,
        pd.DataFrame([_snapshot("NVDA", d1, 80.0), _snapshot("AMD", d1, 20.0)]),
        d1,
    )
    # Backfilled snapshot fetched after d2.
    upsert_snapshot(
        conn,
        pd.DataFrame([_snapshot("NVDA", d2, 50.0), _snapshot("AMD", d2, 50.0)]),
        d2,
    )
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-01-01 20:00:00' "
        "WHERE as_of_date = '2026-01-01' AND revision = 1"
    )
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-03-01 20:00:00' "
        "WHERE as_of_date = '2026-01-01' AND revision = 2"
    )
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-02-05 20:00:00' "
        "WHERE as_of_date = '2026-02-01'"
    )

    strict_audit = run_replay_audit(
        conn,
        date(2026, 3, 31),
        ReplayConfig(horizons_days=(30,), min_common_tickers=2, strict_point_in_time=True),
    )
    assert strict_audit.snapshot_count == 1
    assert strict_audit.latest_snapshot_date == d1
    assert strict_audit.revision_runs_checked == 1
    assert strict_audit.snapshot_rows_checked == 2

    with pytest.raises(ValueError, match=">= 1"):
        ReplayConfig(horizons_days=(0, 30))


def test_replay_stability_skips_empty_post_filter_cohort_without_breaking_chain(conn):
    d1, d2, d3 = date(2026, 1, 1), date(2026, 2, 1), date(2026, 3, 1)
    upsert_snapshot(
        conn,
        pd.DataFrame([_snapshot("NVDA", d1, 30.0), _snapshot("AMD", d1, 70.0)]),
        d1,
    )
    # Middle snapshot contains only Europe-ref (filtered out by core_only US/China).
    upsert_snapshot(
        conn,
        pd.DataFrame([_snapshot("ASML", d2, 50.0, leg="Europe-ref")]),
        d2,
    )
    upsert_snapshot(
        conn,
        pd.DataFrame([_snapshot("NVDA", d3, 35.0), _snapshot("AMD", d3, 65.0)]),
        d3,
    )
    conn.execute("UPDATE snapshot_revisions SET fetched_at = CAST(as_of_date AS TIMESTAMP)")

    audit = run_replay_audit(
        conn,
        date(2026, 3, 31),
        ReplayConfig(horizons_days=(30,), min_common_tickers=2, core_only=True),
    )
    assert len(audit.stability) >= 1
    assert all(row.from_date == d1 and row.to_date == d3 for row in audit.stability)
