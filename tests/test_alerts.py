"""Tests for deterministic weekly delta computation and briefing rendering."""

from __future__ import annotations

import sys
from datetime import date

import duckdb
import pandas as pd
import pytest
from pydantic import ValidationError

from arf.alerts import (
    FlagTransition,
    LegDelta,
    ScoreMover,
    WeeklyDelta,
    compute_weekly_delta,
    main,
    render_weekly_briefing_markdown,
)
from arf.db import init_db, upsert_snapshot


@pytest.fixture
def conn(tmp_path):
    c = init_db(tmp_path / "alerts.db")
    yield c
    c.close()


def _row(
    ticker: str,
    as_of: date,
    *,
    leg: str = "US",
    cohort: str = "core",
    layer: str = "L2",
    name: str | None = None,
    arf: float | None = 50.0,
    decile: int | None = 5,
    froth_flag: bool | None = False,
    solvency_stress_flag: bool | None = False,
    implied_growth_gap: float | None = 0.05,
    net_debt_to_ebitda: float | None = 1.5,
    interest_coverage: float | None = 8.0,
    ps_ratio: float | None = 10.0,
    roe: float | None = 0.20,
) -> dict[str, object]:
    return {
        "ticker": ticker,
        "name": name or f"Name {ticker}",
        "as_of_date": as_of,
        "leg": leg,
        "cohort": cohort,
        "layer": layer,
        "arf": arf,
        "decile": decile,
        "froth_flag": froth_flag,
        "solvency_stress_flag": solvency_stress_flag,
        "implied_growth_gap": implied_growth_gap,
        "net_debt_to_ebitda": net_debt_to_ebitda,
        "interest_coverage": interest_coverage,
        "ps_ratio": ps_ratio,
        "roe": roe,
        "policy_premium": False,
        "data_source": "test",
        "currency": "USD" if leg == "US" else "CNY",
        "fx_rate_usd": 1.0 if leg == "US" else 7.2,
    }


def test_transitions_movers_and_leg_deltas(conn):
    d1 = date(2026, 11, 23)
    d2 = date(2026, 11, 30)

    prev_rows = [
        # Enters solvency (None -> True) and moves up +15 ARF (decile 4 -> 2)
        _row("AAA", d1, leg="US", arf=65.0, decile=4, solvency_stress_flag=None, froth_flag=False, implied_growth_gap=0.04),
        # Exits solvency (True -> False), small ARF move (-2)
        _row("BBB", d1, leg="US", arf=80.0, decile=2, solvency_stress_flag=True, froth_flag=True, implied_growth_gap=0.08),
        # Moves by decile threshold only (|arf_delta| = 5 < 10, |decile_delta| = 2 >= 2)
        _row("CCC", d1, leg="US", arf=50.0, decile=6, solvency_stress_flag=False, froth_flag=False, implied_growth_gap=0.02),
        # China core: enters froth, drops -20 ARF
        _row("300308.SZ", d1, leg="China", arf=70.0, decile=3, froth_flag=False, solvency_stress_flag=False, implied_growth_gap=0.10),
        # China newcomer: transitions tracked, excluded from core leg_deltas
        _row("NEW1", d1, leg="China", cohort="newcomer", arf=90.0, decile=1, froth_flag=False, solvency_stress_flag=False, implied_growth_gap=0.50),
    ]
    curr_rows = [
        _row("AAA", d2, leg="US", arf=80.0, decile=2, solvency_stress_flag=True, froth_flag=False, implied_growth_gap=0.09, net_debt_to_ebitda=5.5, interest_coverage=1.2),
        _row("BBB", d2, leg="US", arf=78.0, decile=3, solvency_stress_flag=False, froth_flag=False, implied_growth_gap=0.06),
        _row("CCC", d2, leg="US", arf=55.0, decile=4, solvency_stress_flag=False, froth_flag=False, implied_growth_gap=0.03),
        _row("300308.SZ", d2, leg="China", arf=50.0, decile=5, froth_flag=True, solvency_stress_flag=False, implied_growth_gap=0.04, ps_ratio=32.0, roe=0.05),
        _row("NEW1", d2, leg="China", cohort="newcomer", arf=95.0, decile=1, froth_flag=True, solvency_stress_flag=True, implied_growth_gap=0.60),
    ]
    upsert_snapshot(conn, pd.DataFrame(prev_rows), d1)
    upsert_snapshot(conn, pd.DataFrame(curr_rows), d2)

    delta = compute_weekly_delta(conn, min_arf_move=10.0, min_decile_move=2)
    assert delta.as_of_date == d2
    assert delta.previous_as_of_date == d1

    assert [t.ticker for t in delta.solvency_entered] == ["NEW1", "AAA"]
    assert [t.ticker for t in delta.solvency_exited] == ["BBB"]
    assert [t.ticker for t in delta.froth_entered] == ["NEW1", "300308.SZ"]
    assert [t.ticker for t in delta.froth_exited] == ["BBB"]

    # Sorted by abs(arf_delta) DESC, ticker ASC
    assert [(m.ticker, m.arf_delta, m.direction) for m in delta.movers] == [
        ("300308.SZ", -20.0, "down"),
        ("AAA", 15.0, "up"),
        ("CCC", 5.0, "up"),
    ]

    by_leg = {ld.leg: ld for ld in delta.leg_deltas}
    us = by_leg["US"]
    assert us.company_count == 3
    assert us.median_arf_prev == pytest.approx(65.0)
    assert us.median_arf_curr == pytest.approx(78.0)
    assert us.median_arf_delta == pytest.approx(13.0)
    assert us.median_growth_gap_delta == pytest.approx(0.02)  # 0.06 - 0.04
    assert us.froth_count_delta == -1  # 1 -> 0
    assert us.solvency_count_delta == 0  # 1 -> 1

    cn = by_leg["China"]
    assert cn.company_count == 1  # newcomer excluded from core aggregate
    assert cn.median_arf_prev == pytest.approx(70.0)
    assert cn.median_arf_curr == pytest.approx(50.0)
    assert cn.median_arf_delta == pytest.approx(-20.0)
    assert cn.median_growth_gap_delta == pytest.approx(-0.06)
    assert cn.froth_count_delta == 1
    assert cn.solvency_count_delta == 0


def test_requires_two_dates_and_validates_requested_dates(conn):
    d1 = date(2026, 11, 23)
    upsert_snapshot(conn, pd.DataFrame([_row("NVDA", d1)]), d1)

    with pytest.raises(ValueError, match="At least 2 snapshot dates"):
        compute_weekly_delta(conn)

    d2 = date(2026, 11, 30)
    upsert_snapshot(conn, pd.DataFrame([_row("NVDA", d2)]), d2)

    with pytest.raises(ValueError, match="not found"):
        compute_weekly_delta(conn, as_of=date(2026, 12, 7))
    with pytest.raises(ValueError, match="not found"):
        compute_weekly_delta(conn, previous_as_of=date(2026, 11, 1))
    with pytest.raises(ValueError, match="strictly earlier"):
        compute_weekly_delta(conn, as_of=d1, previous_as_of=d2)


def test_pd_na_and_nan_safety(conn):
    d1 = date(2026, 11, 23)
    d2 = date(2026, 11, 30)

    df1 = pd.DataFrame([
        _row("NVDA", d1, arf=None, decile=None, implied_growth_gap=float("nan"), solvency_stress_flag=None, froth_flag=None),
        _row("AMD", d1, arf=60.0, decile=4, implied_growth_gap=0.05, solvency_stress_flag=True, froth_flag=False),
    ])
    df2 = pd.DataFrame([
        _row("NVDA", d2, arf=float("nan"), decile=None, implied_growth_gap=None, solvency_stress_flag=True, froth_flag=False),
        _row("AMD", d2, arf=60.0, decile=4, implied_growth_gap=float("nan"), solvency_stress_flag=None, froth_flag=None),
    ])
    upsert_snapshot(conn, df1, d1)
    upsert_snapshot(conn, df2, d2)

    delta = compute_weekly_delta(conn)
    assert [t.ticker for t in delta.solvency_entered] == ["NVDA"]
    assert [t.ticker for t in delta.solvency_exited] == ["AMD"]
    assert delta.movers == []
    us_leg = next(ld for ld in delta.leg_deltas if ld.leg == "US")
    assert us_leg.median_growth_gap_delta is None


def test_min_arf_move_zero_omits_unchanged_flat_tickers(conn):
    d1 = date(2026, 11, 23)
    d2 = date(2026, 11, 30)

    upsert_snapshot(
        conn,
        pd.DataFrame([
            _row("FLAT_US", d1, leg="US", arf=62.5, decile=4),
            _row("FLAT_CN", d1, leg="China", arf=45.0, decile=6),
        ]),
        d1,
    )
    upsert_snapshot(
        conn,
        pd.DataFrame([
            _row("FLAT_US", d2, leg="US", arf=62.5, decile=4),
            _row("FLAT_CN", d2, leg="China", arf=45.0, decile=6),
        ]),
        d2,
    )

    delta = compute_weekly_delta(conn, min_arf_move=0.0, min_decile_move=1)
    assert delta.movers == []


def test_legacy_db_missing_optional_columns(tmp_path):
    db_path = tmp_path / "legacy_alerts.db"
    c = duckdb.connect(str(db_path))
    c.execute(
        """
        CREATE TABLE snapshots (
            ticker VARCHAR,
            as_of_date DATE,
            leg VARCHAR,
            arf DOUBLE,
            decile INTEGER
        )
        """
    )
    c.execute(
        """
        INSERT INTO snapshots VALUES
            ('NVDA', DATE '2026-11-23', 'US', 50.0, 5),
            ('NVDA', DATE '2026-11-30', 'US', 65.0, 3)
        """
    )
    try:
        delta = compute_weekly_delta(c)
    finally:
        c.close()

    assert delta.solvency_entered == []
    assert delta.froth_entered == []
    assert [m.ticker for m in delta.movers] == ["NVDA"]
    us_leg = next(ld for ld in delta.leg_deltas if ld.leg == "US")
    assert us_leg.company_count == 1
    assert us_leg.median_growth_gap_delta is None


def test_render_weekly_briefing_en_and_zh(conn):
    d1 = date(2026, 11, 23)
    d2 = date(2026, 11, 30)
    upsert_snapshot(
        conn,
        pd.DataFrame([_row("CRWV", d1, name="CoreWeave | AI", arf=70.0, decile=3, solvency_stress_flag=False)]),
        d1,
    )
    upsert_snapshot(
        conn,
        pd.DataFrame([_row("CRWV", d2, name="CoreWeave | AI", arf=88.0, decile=1, solvency_stress_flag=True, froth_flag=True)]),
        d2,
    )
    delta = compute_weekly_delta(conn)

    md_en = render_weekly_briefing_markdown(delta, lang="en")
    assert "ARF 2.0 Monday SFO Briefing: 2026-11-30" in md_en
    assert "CoreWeave \\| AI" in md_en
    assert "CRWV" in md_en
    assert "Solvency Stress (S-Flag) Transitions" in md_en

    md_zh = render_weekly_briefing_markdown(delta, lang="zh")
    assert "ARF 2.0 周度简报：2026-11-30" in md_zh
    assert "偿债压力标记（S-Flag）变动" in md_zh
    assert "显著分数与分位异动" in md_zh

    with pytest.raises(ValueError, match="Unsupported language"):
        render_weekly_briefing_markdown(delta, lang="fr")  # type: ignore[arg-type]


def test_pydantic_models_forbid_extra_fields():
    with pytest.raises(ValidationError):
        FlagTransition(ticker="NVDA", leg="US", extra_field=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        ScoreMover(ticker="NVDA", leg="US", extra_field=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        LegDelta(leg="US", company_count=1, extra_field=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        WeeklyDelta(
            as_of_date=date(2026, 11, 30),
            previous_as_of_date=date(2026, 11, 23),
            min_arf_move=10.0,
            min_decile_move=2,
            extra_field=1,  # type: ignore[call-arg]
        )


def test_cli_writes_output_file(tmp_path, monkeypatch):
    db_path = tmp_path / "cli_alerts.db"
    out_path = tmp_path / "briefings" / "monday.md"
    c = init_db(db_path)
    d1, d2 = date(2026, 11, 23), date(2026, 11, 30)
    upsert_snapshot(c, pd.DataFrame([_row("NVDA", d1, arf=55.0, decile=5)]), d1)
    upsert_snapshot(c, pd.DataFrame([_row("NVDA", d2, arf=70.0, decile=3)]), d2)
    c.close()

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "arf-alerts",
            "--db", str(db_path),
            "--lang", "zh",
            "--output", str(out_path),
        ],
    )
    main()
    text = out_path.read_text(encoding="utf-8")
    assert "ARF 2.0 周度简报：2026-11-30" in text
    assert "NVDA" in text
