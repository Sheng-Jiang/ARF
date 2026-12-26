"""Tests for ARF 2.0 flagship HTML memo renderer and flagged-names builder."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from arf.db import init_db, upsert_snapshot
from arf.memo import build_flagged_names_table
from arf.memo_render import default_shock_scenarios, render_flagship_memo_html

AS_OF = date(2026, 12, 24)
VALUE_CHAIN_PATH = Path(__file__).parent.parent / "config" / "value_chain.yaml"


def _sample_frames() -> dict[str, pd.DataFrame]:
    three_pole = pd.DataFrame(
        [
            {
                "leg": "US",
                "cohort": "core",
                "company_count": 36,
                "median_arf": 52.4,
                "median_v_score": 48.1,
                "median_e_score": 61.3,
                "froth_count": 2,
                "s_flag_count": 1,
            },
            {
                "leg": "China",
                "cohort": "core",
                "company_count": 37,
                "median_arf": 49.8,
                "median_v_score": 44.0,
                "median_e_score": 55.2,
                "froth_count": 1,
                "s_flag_count": 1,
            },
        ]
    )
    froth_solvency = pd.DataFrame(
        [
            {
                "leg": "US",
                "froth": True,
                "solvency_stress": True,
                "company_count": 1,
                "median_arf": 94.5,
            },
            {
                "leg": "US",
                "froth": True,
                "solvency_stress": False,
                "company_count": 1,
                "median_arf": 92.1,
            },
        ]
    )
    themes = pd.DataFrame(
        [
            {
                "theme": "ai_biopharma",
                "leg": "US",
                "company_count": 5,
                "median_arf": 64.2,
                "s_flag_count": 1,
            },
            {
                "theme": "optical_interconnect",
                "leg": "China",
                "company_count": 4,
                "median_arf": 71.0,
                "s_flag_count": 0,
            },
        ]
    )
    vertical_scurves = pd.DataFrame(
        [
            {
                "leg": "US",
                "layer": "L2",
                "company_count": 10,
                "median_arf": 60.5,
                "median_revenue_3yr_cagr": 0.285,
                "median_free_cash_flow_usd": 4.2e9,
                "froth_count": 1,
                "s_flag_count": 0,
            },
            {
                "leg": "China",
                "layer": "L2",
                "company_count": 8,
                "median_arf": 57.1,
                "median_revenue_3yr_cagr": -0.04,
                "median_free_cash_flow_usd": -1.5e8,
                "froth_count": 0,
                "s_flag_count": 1,
            },
        ]
    )
    value_chain = pd.DataFrame(
        [
            {
                "leg": "US",
                "layer": "L2",
                "layer_name": "L2 芯片与设备",
                "market_cap_usd": 5.6e12,
            }
        ]
    )
    flagged_names = pd.DataFrame(
        [
            {
                "ticker": "CRWV",
                "name": "CoreWeave Inc.",
                "leg": "US",
                "cohort": "core",
                "layer": "L3",
                "arf": 94.5,
                "decile": 1,
                "froth_flag": True,
                "solvency_stress_flag": True,
                "roe": -0.18,
                "ps_ratio": 31.2,
                "net_debt_to_ebitda": 4.85,
                "interest_coverage": 1.4,
            },
            {
                "ticker": "PLTR",
                "name": "Palantir Technologies",
                "leg": "US",
                "cohort": "core",
                "layer": "L5",
                "arf": 92.1,
                "decile": 1,
                "froth_flag": True,
                "solvency_stress_flag": False,
                "roe": 0.11,
                "ps_ratio": 67.4,
                "net_debt_to_ebitda": -2.1,
                "interest_coverage": 42.0,
            },
        ]
    )
    return {
        "three_pole": three_pole,
        "froth_solvency": froth_solvency,
        "themes": themes,
        "vertical_scurves": vertical_scurves,
        "value_chain": value_chain,
        "flagged_names": flagged_names,
    }


def _snapshot_row(
    ticker: str,
    leg: str,
    *,
    cohort: str | None = "core",
    froth: bool | None = False,
    sflag: bool | None = False,
    arf: float | None = 50.0,
) -> dict:
    return {
        "ticker": ticker,
        "as_of_date": AS_OF,
        "leg": leg,
        "layer": "L2",
        "name": f"{ticker} Corp",
        "cohort": cohort,
        "arf": arf,
        "e_score": 55.0,
        "v_score": 45.0,
        "decile": 1 if froth else 5,
        "froth_flag": froth,
        "solvency_stress_flag": sflag,
        "roe": 0.15,
        "market_cap_usd": 1e10,
        "price": 100.0,
        "ps_ratio": 12.0,
        "net_debt_to_ebitda": 2.5 if sflag else 0.5,
        "interest_coverage": 1.8 if sflag else 12.0,
        "policy_premium": False,
        "data_source": "test",
        "currency": "USD",
        "fx_rate_usd": 1.0,
    }


def test_render_en_html_self_contained_with_tearsheet():
    frames = _sample_frames()
    scenarios = default_shock_scenarios(VALUE_CHAIN_PATH)
    html = render_flagship_memo_html(
        AS_OF,
        **frames,
        lang="en",
        include_tearsheet=True,
        shock_scenarios=scenarios,
    )

    assert 'lang="en"' in html
    assert "ARF 2.0 Quarterly Intelligence Briefing" in html
    assert "2026-12-24" in html
    assert "Companies Covered" in html
    assert "Froth Count" in html
    assert "S-Flag Count" in html
    assert "Active Themes" in html
    assert "★ Froth" in html
    assert "⚠ S-Flag" in html
    assert "CoreWeave Inc." in html
    assert "Palantir Technologies" in html
    assert "$4.20B" in html
    assert "-$150.0M" in html
    assert "+28.5%" in html
    assert "EU:L2 -40% Downstream EUV Bottleneck" in html
    assert "US:L3 -25% Upstream Credit Squeeze" in html
    # Tearsheet offers & pricing
    assert "page-break-before" in html
    assert "48-Hr Red-Flag Wrapper Audit" in html
    assert "HK$25k–40k" in html
    assert "Deep Technical &amp; Eval DD" in html
    assert "HK$80k–150k" in html
    assert "Retained SFO/Venture Advisor" in html
    assert "HK$40k–60k/mo + carry/co-invest" in html
    assert "No LLM Discretion on Gates" in html
    # Strictly zero external CDNs
    assert "http://" not in html
    assert "https://" not in html


def test_render_zh_html_and_without_tearsheet():
    frames = _sample_frames()
    html = render_flagship_memo_html(
        AS_OF,
        **frames,
        lang="zh",
        include_tearsheet=False,
        shock_scenarios=default_shock_scenarios(VALUE_CHAIN_PATH),
    )

    assert 'lang="zh-Hans"' in html
    assert "ARF 2.0 季度研究简报" in html
    assert "覆盖公司数" in html
    assert "三极横向对比" in html
    assert "EU:L2 -40% 下游 EUV 光刻瓶颈传导" in html
    assert "US:L3 -25% 上游算力信贷紧缩传导" in html
    assert "advisory-tearsheet" not in html
    assert "HK$25k–40k" not in html
    assert "http://" not in html
    assert "https://" not in html


def test_render_escapes_xss_in_company_names_and_fields():
    frames = _sample_frames()
    payload = "<script>alert('xss')</script>"
    frames["flagged_names"] = frames["flagged_names"].copy()
    frames["flagged_names"].loc[0, "name"] = payload
    frames["flagged_names"].loc[0, "ticker"] = "<img src=x onerror=alert(1)>"
    frames["themes"] = frames["themes"].copy()
    frames["themes"].loc[0, "theme"] = "<b>bad-theme</b>"

    html = render_flagship_memo_html(
        AS_OF,
        **frames,
        lang="en",
        shock_scenarios=[],
    )

    assert "<script>" not in html
    assert "&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;" in html
    assert "<img src=x" not in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html
    assert "<b>bad-theme</b>" not in html
    assert "&lt;b&gt;bad-theme&lt;/b&gt;" in html


def test_render_handles_na_nan_inf_and_empty_shock_scenarios():
    three_pole = pd.DataFrame(
        [
            {
                "leg": "US",
                "cohort": "core",
                "company_count": 3,
                "median_arf": float("nan"),
                "median_v_score": float("inf"),
                "median_e_score": float("-inf"),
                "froth_count": pd.NA,
                "s_flag_count": None,
            }
        ]
    )
    flagged = pd.DataFrame(
        [
            {
                "ticker": "NA_TEST",
                "name": None,
                "leg": "US",
                "cohort": pd.NA,
                "layer": "L4",
                "arf": float("nan"),
                "decile": pd.NA,
                "froth_flag": pd.NA,
                "solvency_stress_flag": True,
                "roe": float("inf"),
                "ps_ratio": float("-inf"),
                "net_debt_to_ebitda": pd.NA,
                "interest_coverage": None,
            }
        ]
    )
    scurves = pd.DataFrame(
        [
            {
                "leg": "US",
                "layer": "L4",
                "company_count": 1,
                "median_arf": pd.NA,
                "median_revenue_3yr_cagr": float("nan"),
                "median_free_cash_flow_usd": float("inf"),
                "froth_count": 0,
                "s_flag_count": 1,
            }
        ]
    )

    html = render_flagship_memo_html(
        AS_OF,
        three_pole=three_pole,
        froth_solvency=pd.DataFrame(),
        themes=pd.DataFrame(),
        vertical_scurves=scurves,
        value_chain=pd.DataFrame(),
        flagged_names=flagged,
        lang="en",
        include_tearsheet=True,
        shock_scenarios=[],
    )

    assert "—" in html
    assert "<NA>" not in html
    assert ">nan<" not in html.lower()
    assert ">inf<" not in html.lower()
    assert "No shock scenarios available" in html


def test_render_rejects_invalid_lang():
    frames = _sample_frames()
    with pytest.raises(ValueError, match="Unsupported lang"):
        render_flagship_memo_html(AS_OF, **frames, lang="fr", shock_scenarios=[])  # type: ignore[arg-type]


def test_default_shock_scenarios_valid_and_missing_yaml(tmp_path):
    scenarios = default_shock_scenarios(VALUE_CHAIN_PATH)
    assert len(scenarios) == 2
    by_id = {sc["id"]: sc for sc in scenarios}
    euv = by_id["eu_l2_euv_bottleneck"]
    assert euv["source"] == "EU:L2"
    assert euv["magnitude"] == pytest.approx(-0.40)
    assert euv["direction"] == "downstream"
    assert euv["horizon_months"] == 18
    assert euv["affected_nodes"] >= 3
    assert len(euv["rows"]) >= 3

    squeeze = by_id["us_l3_credit_squeeze"]
    assert squeeze["source"] == "US:L3"
    assert squeeze["magnitude"] == pytest.approx(-0.25)
    assert squeeze["direction"] == "upstream"
    assert squeeze["horizon_months"] == 18
    assert squeeze["affected_nodes"] >= 3
    assert len(squeeze["rows"]) >= 3

    assert default_shock_scenarios(tmp_path / "does_not_exist.yaml") == []


def test_default_shock_scenarios_resolves_outside_repo_root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    scenarios = default_shock_scenarios()
    assert len(scenarios) == 2
    assert {sc["id"] for sc in scenarios} == {
        "eu_l2_euv_bottleneck",
        "us_l3_credit_squeeze",
    }


def test_render_shock_missing_impact_and_month_uses_neutral_and_dash():
    frames = _sample_frames()
    scenarios = [
        {
            "id": "missing_fields_case",
            "source": "EU:L2",
            "magnitude": -0.10,
            "direction": "downstream",
            "horizon_months": 12,
            "affected_nodes": 3,
            "title_en": "Missing & Zero Case",
            "description_en": "Checks neutral styling and dash formatting.",
            "rows": [
                {"month": None, "node": "US:L1", "impact": None},
                {"month": 6, "node": "US:L2", "impact": 0.0},
                {"month": "bad", "node": "US:L3", "impact": "oops"},
                {"month": 12, "node": "US:L4", "impact": 0.15},
                {"month": 18, "node": "US:L5", "impact": -0.20},
            ],
        }
    ]
    html = render_flagship_memo_html(
        AS_OF,
        **frames,
        lang="en",
        shock_scenarios=scenarios,
    )

    assert "M+—" not in html
    assert '<td class="center mono">—</td>' in html
    assert '<td class="num impact-neutral">—</td>' in html
    assert '<td class="num impact-neutral">+0.0%</td>' in html
    assert '<td class="num impact-pos">+15.0%</td>' in html
    assert '<td class="num impact-neg">-20.0%</td>' in html
    assert 'bar-fill neutral' in html
    assert "Core + Newcomer" in html


def test_build_flagged_names_table_ordering_cohort_and_empty(tmp_path):
    conn = init_db(tmp_path / "flagged.db")
    try:
        rows = [
            _snapshot_row("CLEAN", "US", froth=False, sflag=False, arf=80.0),
            _snapshot_row("EU_BAD", "Europe-ref", froth=True, sflag=True, arf=99.0),
            _snapshot_row("NULL_FLAG", "China", froth=None, sflag=None, arf=55.0),
            _snapshot_row("FROTH_B", "US", cohort=None, froth=True, sflag=False, arf=91.0),
            _snapshot_row("FROTH_A", "China", cohort="newcomer", froth=True, sflag=False, arf=91.0),
            _snapshot_row("SFLAG_ONLY", "China", cohort="core", froth=False, sflag=True, arf=None),
            _snapshot_row("BOTH_FLAG", "US", cohort="core", froth=True, sflag=True, arf=96.0),
            _snapshot_row("SFLAG_HIGH", "US", cohort="core", froth=False, sflag=True, arf=70.0),
            # Watch cohorts are fetched into snapshots with S-Flags populated but
            # are unscored; they must not leak into the memo flagged-names table.
            _snapshot_row("WATCH_FLAGGED", "US", cohort="watch", froth=True, sflag=True, arf=None),
            _snapshot_row("WATCH_CN", "China", cohort="watch", froth=False, sflag=True, arf=None),
        ]
        upsert_snapshot(conn, pd.DataFrame(rows), AS_OF)

        flagged = build_flagged_names_table(conn, AS_OF)
        expected_cols = [
            "ticker",
            "name",
            "leg",
            "cohort",
            "layer",
            "arf",
            "decile",
            "froth_flag",
            "solvency_stress_flag",
            "roe",
            "ps_ratio",
            "net_debt_to_ebitda",
            "interest_coverage",
        ]
        assert list(flagged.columns) == expected_cols
        # Order: solvency_stress DESC, froth DESC, arf DESC NULLS LAST, ticker ASC
        assert flagged["ticker"].tolist() == [
            "BOTH_FLAG",
            "SFLAG_HIGH",
            "SFLAG_ONLY",
            "FROTH_A",
            "FROTH_B",
        ]
        # NULL cohort coerced to 'core'
        assert flagged.loc[flagged["ticker"] == "FROTH_B", "cohort"].iloc[0] == "core"
        assert flagged.loc[flagged["ticker"] == "FROTH_A", "cohort"].iloc[0] == "newcomer"

        empty = build_flagged_names_table(conn, date(2025, 1, 1))
        assert empty.empty
        assert list(empty.columns) == expected_cols
    finally:
        conn.close()
