from datetime import date
from pathlib import Path

import pandas as pd
import pytest
import yaml
from pydantic import ValidationError

from arf.db import init_db, upsert_snapshot
from arf.memo import (
    SkillTemplate,
    WetLabScorecard,
    build_flagged_names_table,
    build_froth_solvency_matrix,
    build_theme_cohort_table,
    build_three_pole_table,
    build_vertical_scurve_table,
    export_memo_data_pack,
    load_skill_templates,
)

SKILLS_PATH = Path(__file__).parent.parent / "config" / "skills"
UNIVERSE_PATH = Path(__file__).parent.parent / "config" / "universe.yaml"


@pytest.fixture
def conn(tmp_path):
    connection = init_db(tmp_path / "memo.db")
    yield connection
    connection.close()


def _snapshot(ticker: str, leg: str, theme: str = "") -> dict:
    return {
        "ticker": ticker,
        "as_of_date": date(2026, 12, 24),
        "leg": leg,
        "layer": "L2",
        "name": ticker,
        "cohort": "core",
        "arf": 70.0 if ticker == "NVDA" else 30.0,
        "e_score": 65.0,
        "v_score": 75.0,
        "decile": 3,
        "froth_flag": ticker == "PLTR",
        "solvency_stress_flag": ticker == "CRWV",
        "roe": 0.20,
        "market_cap_usd": 1e10,
        "price": 100.0,
        "revenue_3yr_cagr": 0.12,
        "free_cash_flow": 1e9,
        "forward_pe": 20.0,
        "ps_ratio": 5.0,
        "policy_premium": False,
        "data_source": "test",
        "currency": "USD",
        "fx_rate_usd": 1.0,
    }


def test_skill_templates_load_and_validate_strictly():
    templates = load_skill_templates(SKILLS_PATH)
    assert len(templates) == 4
    ids = {template.id for template in templates}
    assert ids == {
        "ai_biopharma_wetlab_diligence",
        "wrapper_red_flag_audit",
        "flagship_memo_q1_2027",
        "risk_governance_gatekeeper",
    }
    wetlab = next(
        template
        for template in templates
        if isinstance(template, WetLabScorecard)
        and template.id == "ai_biopharma_wetlab_diligence"
    )
    assert len(wetlab.criteria) == 10
    assert wetlab.total_weight == pytest.approx(1.0)


def test_skill_template_extra_fields_forbidden():
    with pytest.raises(ValidationError):
        SkillTemplate(
            id="bad",
            name="Bad",
            category="memo",
            purpose="Bad",
            unexpected=True,
        )


def test_wetlab_scorecard_rejects_wrong_count_or_weight(tmp_path):
    raw = (SKILLS_PATH / "ai_biopharma_wetlab_diligence.yaml").read_text()
    data = yaml.safe_load(raw)
    data["criteria"] = data["criteria"][:9]
    with pytest.raises(ValidationError):
        WetLabScorecard.model_validate(data)

    data = yaml.safe_load(raw)
    data["criteria"][0]["weight"] = 0.99
    skill_dir = tmp_path / "skills"
    skill_dir.mkdir()
    (skill_dir / "bad.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValueError, match="must sum"):
        load_skill_templates(skill_dir)


def test_export_memo_pack_is_complete_sorted_and_nullable_safe(conn, tmp_path):
    rows = [
        _snapshot("NVDA", "US"),
        _snapshot("PLTR", "US"),
        _snapshot("300394.SZ", "China"),
        _snapshot("CRWV", "US"),
    ]
    upsert_snapshot(
        conn,
        pd.DataFrame(rows),
        date(2026, 12, 24),
    )

    paths = export_memo_data_pack(
        conn,
        tmp_path / "memo",
        date(2026, 12, 24),
        UNIVERSE_PATH,
        SKILLS_PATH,
    )

    assert set(paths) == {
        "three_pole",
        "froth_solvency",
        "theme_cohorts",
        "vertical_scurves",
        "value_chain",
        "json",
        "markdown",
        "html",
    }

    json_text = (tmp_path / "memo" / "arf_memo_2026-12-24.json").read_text()
    assert '"s_flag_count"' in json_text
    assert '"theme_cohorts"' in json_text
    assert '"skills"' in json_text

    markdown = (tmp_path / "memo" / "arf_memo_2026-12-24.md").read_text()
    assert "# Q1 2027 Flagship Memo Data Pack" in markdown
    assert "S-Flag vs. Froth Matrix" in markdown

    html_path = Path(paths["html"])
    assert html_path == tmp_path / "memo" / "arf_memo_2026-12-24_en.html"
    assert html_path.exists()
    html_text = html_path.read_text(encoding="utf-8")
    assert "ARF 2.0 Quarterly Intelligence Briefing" in html_text
    assert "AI Supply Chain, Solvency &amp; Vertical S-Curves" in html_text

    csv_text = (
        tmp_path / "memo" / "arf_memo_2026-12-24_three_pole.csv"
    ).read_text()
    assert "leg,cohort,company_count" in csv_text


def test_export_memo_pack_no_html_and_zh_lang(conn, tmp_path):
    upsert_snapshot(
        conn,
        pd.DataFrame([_snapshot("NVDA", "US"), _snapshot("PLTR", "US")]),
        date(2026, 12, 24),
    )

    paths_no_html = export_memo_data_pack(
        conn,
        tmp_path / "no_html",
        date(2026, 12, 24),
        UNIVERSE_PATH,
        SKILLS_PATH,
        emit_html=False,
    )
    assert "html" not in paths_no_html

    paths_zh = export_memo_data_pack(
        conn,
        tmp_path / "zh",
        date(2026, 12, 24),
        UNIVERSE_PATH,
        SKILLS_PATH,
        lang="zh",
        include_tearsheet=False,
    )
    zh_html_path = Path(paths_zh["html"])
    assert zh_html_path.name == "arf_memo_2026-12-24_zh.html"
    zh_html = zh_html_path.read_text(encoding="utf-8")
    assert "ARF 2.0 季度研究简报" in zh_html
    assert "advisory-tearsheet" not in zh_html


def test_export_rejects_missing_as_of(conn, tmp_path):
    with pytest.raises(ValueError, match="No snapshot exists"):
        export_memo_data_pack(
            conn,
            tmp_path / "memo",
            date(1999, 1, 1),
            UNIVERSE_PATH,
            SKILLS_PATH,
        )


def test_three_pole_merges_legacy_null_and_explicit_core_cohorts(conn):
    rows = [
        _snapshot("NVDA", "US"),
        _snapshot("AMD", "US"),
    ]
    rows[0]["cohort"] = None
    rows[1]["cohort"] = "core"
    upsert_snapshot(conn, pd.DataFrame(rows), date(2026, 12, 24))

    table = build_three_pole_table(conn, date(2026, 12, 24))
    us_core = table[(table["leg"] == "US") & (table["cohort"] == "core")]

    assert len(us_core) == 1
    assert int(us_core.iloc[0]["company_count"]) == 2


def test_newcomer_sflag_consistent_across_three_pole_matrix_and_flagged(conn):
    core_clean = _snapshot("NVDA", "US")
    core_clean["cohort"] = "core"
    core_clean["solvency_stress_flag"] = False
    core_clean["froth_flag"] = False

    newcomer_sflag = _snapshot("CRWV", "US")
    newcomer_sflag["cohort"] = "newcomer"
    newcomer_sflag["solvency_stress_flag"] = True
    newcomer_sflag["froth_flag"] = False

    newcomer_sflag_cn = _snapshot("NBIS", "China")
    newcomer_sflag_cn["cohort"] = "newcomer"
    newcomer_sflag_cn["solvency_stress_flag"] = True
    newcomer_sflag_cn["froth_flag"] = False

    as_of = date(2026, 12, 24)
    upsert_snapshot(conn, pd.DataFrame([core_clean, newcomer_sflag, newcomer_sflag_cn]), as_of)

    three_pole = build_three_pole_table(conn, as_of)
    matrix = build_froth_solvency_matrix(conn, as_of)
    flagged = build_flagged_names_table(conn, as_of)

    assert int(three_pole["s_flag_count"].sum()) == 2
    assert int(matrix.loc[matrix["solvency_stress"], "company_count"].sum()) == 2
    assert int(matrix["company_count"].sum()) == int(three_pole["company_count"].sum())
    assert set(flagged["ticker"]) == {"CRWV", "NBIS"}
    assert set(flagged["cohort"]) == {"newcomer"}


def test_theme_table_explodes_multi_theme_companies(conn, tmp_path):
    universe_path = tmp_path / "universe.yaml"
    universe_path.write_text(
        yaml.safe_dump([
            {
                "ticker": "TEST",
                "name": "Test",
                "leg": "US",
                "themes": ["ai_biopharma", "private_watch"],
            }
        ]),
        encoding="utf-8",
    )
    upsert_snapshot(
        conn,
        pd.DataFrame([_snapshot("TEST", "US")]),
        date(2026, 12, 24),
    )

    table = build_theme_cohort_table(
        conn,
        date(2026, 12, 24),
        universe_path,
    )

    assert set(table["theme"]) == {"ai_biopharma", "private_watch"}


def test_vertical_scurve_normalizes_fcf_to_usd(conn):
    cn = _snapshot("CNTEST", "China")
    cn["free_cash_flow"] = 7.2e9  # CNY 7.2B -> $1.0B USD
    cn["financial_fx_usd"] = 7.2
    cn["fx_rate_usd"] = 7.2

    adr = _snapshot("TSM", "US")
    adr["free_cash_flow"] = 64.0e9  # TWD 64B -> $2.0B USD (trading fx is USD)
    adr["financial_fx_usd"] = 32.0
    adr["fx_rate_usd"] = 1.0

    upsert_snapshot(conn, pd.DataFrame([cn, adr]), date(2026, 12, 24))
    table = build_vertical_scurve_table(conn, date(2026, 12, 24))

    cn_row = table[table["leg"] == "China"].iloc[0]
    us_row = table[table["leg"] == "US"].iloc[0]
    assert cn_row["median_free_cash_flow_usd"] == pytest.approx(1.0e9)
    assert us_row["median_free_cash_flow_usd"] == pytest.approx(2.0e9)


def test_vertical_scurve_guards_nan_fx_and_non_usd_missing_fx(conn):
    from arf.memo import _clean_scalar

    assert _clean_scalar(float("inf")) is None
    assert _clean_scalar(float("-inf")) is None
    assert _clean_scalar(float("nan")) is None

    good_cn = _snapshot("CN_GOOD", "China")
    good_cn["free_cash_flow"] = 7.2e9
    good_cn["currency"] = "CNY"
    good_cn["financial_currency"] = "CNY"
    good_cn["financial_fx_usd"] = 7.2
    good_cn["fx_rate_usd"] = 7.2

    nan_fx_cn = _snapshot("CN_NAN", "China")
    nan_fx_cn["free_cash_flow"] = 5.0e9
    nan_fx_cn["currency"] = "CNY"
    nan_fx_cn["financial_currency"] = "CNY"
    nan_fx_cn["financial_fx_usd"] = float("nan")
    nan_fx_cn["fx_rate_usd"] = 7.2

    # ADR trades in USD (fx_rate_usd=1.0) but reports in CNY with missing financial_fx_usd.
    adr_missing = _snapshot("BABA_MISS", "China")
    adr_missing["free_cash_flow"] = 72.0e9
    adr_missing["currency"] = "USD"
    adr_missing["financial_currency"] = "CNY"
    adr_missing["financial_fx_usd"] = None
    adr_missing["fx_rate_usd"] = 1.0

    upsert_snapshot(conn, pd.DataFrame([good_cn, nan_fx_cn, adr_missing]), date(2026, 12, 24))
    table = build_vertical_scurve_table(conn, date(2026, 12, 24))
    cn_row = table[table["leg"] == "China"].iloc[0]

    # CN_GOOD = $1.0B, CN_NAN falls back to fx_rate_usd=7.2 -> ~$0.694B,
    # BABA_MISS is excluded (NULL) rather than misclassified as $72B USD.
    expected = (1.0e9 + 5.0e9 / 7.2) / 2.0
    assert cn_row["median_free_cash_flow_usd"] == pytest.approx(expected, rel=1e-5)
    assert int(cn_row["froth_count"]) == 0
    assert cn_row["froth_count"].dtype.kind in ("i", "u")
