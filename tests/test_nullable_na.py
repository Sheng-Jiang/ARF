"""Regression tests for DuckDB 2.x + Pandas 3.x nullable pd.NA columns."""

from __future__ import annotations

from datetime import date

import duckdb
import pandas as pd
import pyarrow as pa

from arf.agent.thesis import _quant_snapshot
from arf.health import calibration_check
from arf.reporting import _froth_marker, _leg_table
from arf.scoring import compute_arf
from webapp.ui import _build_display_df, _row_style, scatter_plot


def _duckdb_nullable_snapshot() -> pd.DataFrame:
    """Produce a DataFrame via DuckDB .df() with NULLs in INTEGER/BOOLEAN/DOUBLE cols."""
    con = duckdb.connect(":memory:")
    try:
        return con.execute("""
            SELECT * FROM (VALUES
                ('NVDA', 'NVIDIA', 'US', 'L2', 55.0, 5, FALSE, 95.0, 30.0, 12.0, 20.0, 0.50, 1.10, 1.0e12),
                ('PLTR', 'Palantir', 'US', 'L4', 96.0, 1, TRUE, 90.0, 99.0, 80.0, 65.0, 0.40, 0.05, 2.0e11),
                ('NEW1', 'NewCo', 'US', 'L3', NULL::DOUBLE, NULL::INTEGER, NULL::BOOLEAN, NULL::DOUBLE, NULL::DOUBLE, NULL::DOUBLE, NULL::DOUBLE, NULL::DOUBLE, NULL::DOUBLE, NULL::DOUBLE)
            ) AS t(
                ticker, name, leg, layer, arf, decile, froth_flag,
                e_score, v_score, forward_pe, ps_ratio, revenue_yoy_growth, roe, market_cap_usd
            )
        """).df()
    finally:
        con.close()


def test_duckdb_produces_nullable_extension_dtypes():
    df = _duckdb_nullable_snapshot()
    assert pd.isna(df.loc[df["ticker"] == "NEW1", "decile"].iloc[0])
    assert pd.isna(df.loc[df["ticker"] == "NEW1", "froth_flag"].iloc[0])


def test_webapp_ui_handles_pd_na_and_pyarrow():
    df = _duckdb_nullable_snapshot()
    display = _build_display_df(df)
    assert len(display) == 3
    ticker_col = "Ticker" if "Ticker" in display.columns else "代码"
    new_row = display[display[ticker_col] == "NEW1"].iloc[0]
    assert new_row["★"] == ""
    assert bool(new_row["_froth"]) is False

    # _row_style and scatter_plot must tolerate pd.NA without TypeError
    for _, row in display.iterrows():
        styles = _row_style(row)
        assert len(styles) == len(row)

    fig = scatter_plot(df, "US")
    assert len(fig.data) == 1

    # PyArrow conversion (used by st.dataframe) must succeed
    pa.Table.from_pandas(display.drop(columns=["_decile", "_froth"]))


def test_executive_overview_top5_expression_handles_pd_na_and_pyarrow():
    df = _duckdb_nullable_snapshot()
    top = df.sort_values("arf", ascending=False, na_position="last").head(5)[
        ["ticker", "name", "decile", "arf", "froth_flag"]
    ].copy()
    top["D"] = top["decile"].apply(lambda d: f"D{int(d)}" if pd.notna(d) else "—")
    top["ARF"] = top["arf"].apply(lambda v: f"{float(v):.1f}" if pd.notna(v) else "—")
    top["★"] = top["froth_flag"].apply(lambda f: "★" if (pd.notna(f) and bool(f)) else "")

    new_row = top[top["ticker"] == "NEW1"].iloc[0]
    assert new_row["D"] == "—"
    assert new_row["ARF"] == "—"
    assert new_row["★"] == ""
    assert top[top["ticker"] == "PLTR"].iloc[0]["★"] == "★"

    # Mixed int/str used to crash Arrow; all-string D column serializes cleanly.
    pa.Table.from_pandas(top[["ticker", "name", "D", "ARF", "★"]])


def test_health_calibration_reporting_thesis_and_scoring_handle_pd_na():
    df = _duckdb_nullable_snapshot()

    report = calibration_check(df, as_of=date(2026, 12, 20))
    assert report.as_of == date(2026, 12, 20)

    table_md = _leg_table(df)
    assert "NEW1" in table_md
    assert _froth_marker(df[df["ticker"] == "NEW1"].iloc[0]) == ""
    assert _froth_marker(df[df["ticker"] == "PLTR"].iloc[0]) == "★"

    profile = {
        "ticker": "NEW1",
        "name": "NewCo",
        "leg": "US",
        "layer": "L3",
        "as_of_date": pd.NA,
        "arf": pd.NA,
        "decile": pd.NA,
        "e_score": pd.NA,
        "v_score": pd.NA,
        "froth_flag": pd.NA,
        "ma_bullish": pd.NA,
    }
    snap = _quant_snapshot(profile)
    assert snap.froth_flag is False
    assert snap.ma_bullish is False
    assert snap.as_of_date == ""

    scored = compute_arf(pd.DataFrame([
        {
            "ticker": "AAA",
            "name": "AAA",
            "leg": "US",
            "layer": "L2",
            "cohort": "core",
            "pure_play_pct": 0.9,
            "gross_margin": 0.7,
            "revenue_ntm_growth": 0.4,
            "revenue_yoy_growth": 0.4,
            "forward_pe": 25.0,
            "eps_2yr_cagr": 0.3,
            "ev_sales_5yr_percentile": 0.5,
            "roe": 0.5,
            "ps_ratio": 10.0,
            "market_cap_usd": 1e11,
            "free_cash_flow": 5e9,
            "fx_rate_usd": 1.0,
        },
        {
            "ticker": "BBB",
            "name": "BBB",
            "leg": "US",
            "layer": "L4",
            "cohort": "core",
            "pure_play_pct": 0.5,
            "gross_margin": pd.NA,
            "revenue_ntm_growth": pd.NA,
            "revenue_yoy_growth": pd.NA,
            "forward_pe": pd.NA,
            "eps_2yr_cagr": pd.NA,
            "ev_sales_5yr_percentile": pd.NA,
            "roe": pd.NA,
            "ps_ratio": pd.NA,
            "market_cap_usd": pd.NA,
            "free_cash_flow": pd.NA,
            "fx_rate_usd": 1.0,
        },
    ]))
    assert len(scored) == 2

