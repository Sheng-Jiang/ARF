"""Tests for forensic memo numeric verifier and repo-native ADR-003 SKILL.md playbooks."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
import yaml

from arf.db import init_db, upsert_snapshot
from scripts.verify_memo_numbers import (
    VerificationReport,
    main,
    verify_markdown_claims,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = REPO_ROOT / "skills"

EXPECTED_SKILLS = (
    "cio-morning-brief",
    "monday-ic-rotation",
    "vertical-diligence",
    "flagship-publishing",
)
WRITE_GATED_SKILLS = ("monday-ic-rotation", "vertical-diligence")


def _sample_snapshots() -> list[dict[str, object]]:
    return [
        {
            "ticker": "NVDA",
            "as_of_date": date(2026, 12, 28),
            "leg": "US",
            "layer": "L2",
            "name": "NVIDIA",
            "cohort": "core",
            "arf": 61.0,
            "e_score": 97.8,
            "v_score": 38.0,
            "decile": 4,
            "froth_flag": False,
            "solvency_stress_flag": False,
            "roe": 1.14,
            "ps_ratio": 21.0,
        },
        {
            "ticker": "PLTR",
            "as_of_date": date(2026, 12, 28),
            "leg": "US",
            "layer": "L5",
            "name": "Palantir",
            "cohort": "core",
            "arf": 96.4,
            "e_score": 92.0,
            "v_score": 99.0,
            "decile": 1,
            "froth_flag": True,
            "solvency_stress_flag": False,
            "roe": 0.18,
            "ps_ratio": 67.0,
        },
        {
            "ticker": "300308.SZ",
            "as_of_date": date(2026, 12, 28),
            "leg": "China",
            "layer": "L3",
            "name": "Innolight",
            "cohort": "core",
            "arf": 42.5,
            "e_score": 88.0,
            "v_score": 20.5,
            "decile": 6,
            "froth_flag": False,
            "solvency_stress_flag": False,
            "roe": 0.358,
            "ps_ratio": 12.4,
        },
        {
            "ticker": "0700.HK",
            "as_of_date": date(2026, 12, 28),
            "leg": "China",
            "layer": "L5",
            "name": "Tencent",
            "cohort": "core",
            "arf": 24.0,
            "e_score": 60.0,
            "v_score": 9.6,
            "decile": 8,
            "froth_flag": False,
            "solvency_stress_flag": False,
            "roe": 0.225,
            "ps_ratio": 6.2,
        },
        {
            "ticker": "688256.SH",
            "as_of_date": date(2026, 12, 28),
            "leg": "China",
            "layer": "L2",
            "name": "Cambricon",
            "cohort": "core",
            "arf": 95.2,
            "e_score": 94.0,
            "v_score": 96.4,
            "decile": 1,
            "froth_flag": True,
            "solvency_stress_flag": False,
            "roe": -0.052,
            "ps_ratio": 88.0,
        },
        {
            "ticker": "CRWV",
            "as_of_date": date(2026, 12, 28),
            "leg": "US",
            "layer": "L3",
            "name": "CoreWeave",
            "cohort": "newcomer",
            "arf": None,
            "e_score": None,
            "v_score": None,
            "decile": None,
            "froth_flag": False,
            "solvency_stress_flag": True,
            "roe": -0.145,
            "ps_ratio": 14.2,
        },
    ]


def test_verify_markdown_claims_passes_accurate_prose_and_tables() -> None:
    draft = """---
title: Q1 2027 Flagship Memo
---

# Q1 2027 Cross-Pacific Solvency & Bottleneck Memo

In ARF 2.0, `NVDA` compounds cash flow at ARF 61.2 (D4) with 114.5% ROE and P/S 21.4x.
Meanwhile, Innolight (`300308.SZ`) delivers ROE 35.8% at ARF=42.5, D6, and P/S: 12.4x, whereas Cambricon (`688256.SH`, ARF: 95.0, D1, ROE=-5.0%, P/S=87.5) triggers Froth.
`0700.HK` anchors China L5 ballast (ARF 24.0, Decile 8, ROE 22.5%, 6.2x P/S), and `CRWV` remains an S-Flag canary (P/S 14.0x, ROE -14.5%).
Philosophy reminder: reject core entries with P/S > 30 and ROE < 10%, and favor D4–D10 compounders (historical band ARF 50–60, P/S 67–100).

| Ticker | Name | ARF | Decile | ROE | P/S |
| :--- | :--- | ---: | :---: | ---: | ---: |
| `NVDA` | NVIDIA | 61.0 | D4 | 114.0% | 21.0x |
| `PLTR` | Palantir | 96.4 | D1 | 18.0% | 67.0 |
| `300308.SZ` | Innolight | 38.0 → 42.5 | D7 → D6 | 35.8% | 12.4 |

```markdown
NVDA ARF 99.9 D1 ROE 5.0% P/S 99.0x inside a fenced example is ignored.
```
"""
    report = verify_markdown_claims(draft, _sample_snapshots())
    assert isinstance(report, VerificationReport)
    assert report.passed is True
    assert report.mismatches == []
    assert report.as_of_date == "2026-12-28"
    # 5 tickers in prose (4+4+4+4+2 = 18) + 3 rows * 4 cols in table (12) = 30 checked claims.
    assert len(report.checked_claims) == 30
    assert all(item.matched for item in report.checked_claims)


def test_verify_markdown_claims_catches_fabricated_arf_score() -> None:
    draft = "Core L2 monopoly NVDA trades at a frothy ARF 88.5 in our latest screen."
    report = verify_markdown_claims(draft, _sample_snapshots())
    assert report.passed is False
    assert len(report.mismatches) == 1
    mismatch = report.mismatches[0]
    assert mismatch.ticker == "NVDA"
    assert mismatch.metric == "arf"
    assert mismatch.claimed_value == pytest.approx(88.5)
    assert mismatch.actual_value == pytest.approx(61.0)
    assert "61.00" in mismatch.diagnostic


def test_verify_markdown_claims_catches_wrong_decile() -> None:
    draft = "Palantir (`PLTR`) cooled into D5 this week despite elevated multiples."
    report = verify_markdown_claims(draft, _sample_snapshots())
    assert report.passed is False
    assert len(report.mismatches) == 1
    mismatch = report.mismatches[0]
    assert mismatch.ticker == "PLTR"
    assert mismatch.metric == "decile"
    assert mismatch.claimed_value == 5
    assert mismatch.actual_value == 1
    assert "D1" in mismatch.diagnostic
    assert "D5" in mismatch.diagnostic


def test_verify_markdown_claims_catches_wrong_roe_and_ps_in_prose_and_table() -> None:
    draft = """
Innolight (300308.SZ) expanded to ROE 62.0% at P/S=25.0x.

| Ticker | ARF | Decile | ROE | P/S |
| :--- | ---: | :---: | ---: | ---: |
| `688256.SH` | 95.2 | D1 | 40.0% | 12.0x |
"""
    report = verify_markdown_claims(draft, _sample_snapshots())
    assert report.passed is False
    by_key = {(m.ticker, m.metric): m for m in report.mismatches}
    assert set(by_key) == {
        ("300308.SZ", "roe"),
        ("300308.SZ", "ps_ratio"),
        ("688256.SH", "roe"),
        ("688256.SH", "ps_ratio"),
    }
    assert by_key[("300308.SZ", "roe")].actual_value == pytest.approx(35.8)
    assert by_key[("300308.SZ", "ps_ratio")].actual_value == pytest.approx(12.4)
    assert by_key[("688256.SH", "roe")].actual_value == pytest.approx(-5.2)
    assert by_key[("688256.SH", "ps_ratio")].actual_value == pytest.approx(88.0)


def test_verify_markdown_claims_flags_fabricated_number_when_snapshot_metric_is_null() -> None:
    draft = "CoreWeave (`CRWV`) recorded ARF 74.0 on its leveraged GPU cloud fleet."
    report = verify_markdown_claims(draft, _sample_snapshots())
    assert report.passed is False
    assert len(report.mismatches) == 1
    assert report.mismatches[0].ticker == "CRWV"
    assert report.mismatches[0].metric == "arf"
    assert report.mismatches[0].actual_value is None
    assert "NULL/missing" in report.mismatches[0].diagnostic


def test_verify_markdown_claims_handles_ranges_coordinated_tickers_and_summary_tables() -> None:
    draft = """
Calibration check: `NVDA` historically sits in D2–D4 with 90 – 120% ROE and 20x – 25x P/S, currently at ARF 61.0.
Froth cohort: `PLTR` and `688256.SH` both land in D1.

| Ticker | Thesis Summary |
| :--- | :--- |
| `0700.HK` | China L5 ecosystem anchor; ARF 24.0, D8, ROE 22.5%, P/S 6.2x. |
"""
    report = verify_markdown_claims(draft, _sample_snapshots())
    assert report.passed is True
    assert report.mismatches == []
    keys = [(c.ticker, c.metric, c.claimed_value) for c in report.checked_claims]
    assert keys == [
        ("NVDA", "arf", 61.0),
        ("PLTR", "decile", 1),
        ("688256.SH", "decile", 1),
        ("0700.HK", "arf", 24.0),
        ("0700.HK", "decile", 8),
        ("0700.HK", "roe", 22.5),
        ("0700.HK", "ps_ratio", 6.2),
    ]


def test_cli_main_exits_0_on_valid_draft_and_1_on_divergent_draft(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "arf.db"
    conn = init_db(db_path)
    try:
        upsert_snapshot(conn, pd.DataFrame(_sample_snapshots()), date(2026, 12, 28))
    finally:
        conn.close()

    good_draft = tmp_path / "good_memo.md"
    good_draft.write_text(
        "# Weekly Note\n\n"
        "`NVDA` holds ARF 61.0 (D4, ROE 114.0%, P/S 21.0x) while `PLTR` stays in D1 (ARF 96.4, P/S 67.0x).\n",
        encoding="utf-8",
    )
    rc_ok = main(["--draft", str(good_draft), "--db", str(db_path), "--format", "json"])
    assert rc_ok == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert len(payload["checked_claims"]) == 7
    assert payload["mismatches"] == []

    bad_draft = tmp_path / "bad_memo.md"
    bad_draft.write_text(
        "# Weekly Note\n\n"
        "`PLTR` sits in D5 with ARF 40.0, ROE 85.0%, and P/S 15.0x.\n",
        encoding="utf-8",
    )
    rc_bad = main(
        [
            "--draft",
            str(bad_draft),
            "--db",
            str(db_path),
            "--as-of",
            "2026-12-28",
            "--format",
            "text",
        ]
    )
    assert rc_bad == 1
    err = capsys.readouterr().err
    assert "[FAIL]" in err
    assert "PLTR Decile" in err
    assert "PLTR ARF" in err
    assert "PLTR ROE" in err
    assert "PLTR P/S" in err

    # Verify standalone subprocess execution without PYTHONPATH and directive --as-of error.
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "verify_memo_numbers.py"),
            "--draft",
            str(good_draft),
            "--db",
            str(db_path),
            "--as-of",
            "2026-01-01",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "2026-12-28" in proc.stderr


def _parse_frontmatter(text: str) -> dict[str, object]:
    lines = text.splitlines()
    assert lines and lines[0].strip() == "---", "Missing opening YAML frontmatter fence"
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    assert end_idx is not None, "Missing closing YAML frontmatter fence"
    parsed = yaml.safe_load("\n".join(lines[1:end_idx]))
    assert isinstance(parsed, dict)
    return parsed


@pytest.mark.parametrize("skill_slug", EXPECTED_SKILLS)
def test_repo_native_skills_frontmatter_line_budget_and_writegate(skill_slug: str) -> None:
    skill_path = SKILLS_DIR / skill_slug / "SKILL.md"
    assert skill_path.is_file(), f"Missing expected skill card: {skill_path}"

    content = skill_path.read_text(encoding="utf-8")
    line_count = len(content.splitlines())
    assert line_count < 110, f"{skill_path} has {line_count} lines (must be <110 / <=120)"
    assert line_count <= 120

    meta = _parse_frontmatter(content)
    name = meta.get("name")
    description = meta.get("description")
    assert isinstance(name, str) and name.strip() == skill_slug
    assert isinstance(description, str) and len(description.strip()) >= 20

    if skill_slug in WRITE_GATED_SKILLS:
        lower = content.lower()
        assert " plan" in lower
        assert " apply" in lower
        assert "human" in lower and ("approval" in lower or "sign-off" in lower)

    if skill_slug == "flagship-publishing":
        assert "scripts/verify_memo_numbers.py" in content

    if skill_slug == "cio-morning-brief":
        assert "gs://arf-data-ai-rf/packets/latest_brief.json" in content
        assert "ALL_CLEAR" in content


def test_adr003_operations_reference_exists_and_covers_core_pillars() -> None:
    doc_path = REPO_ROOT / "docs" / "ADR003_AGENTIC_OPERATIONS.md"
    assert doc_path.is_file()
    text = doc_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert 100 <= len(lines) <= 210
    for keyword in (
        "Interaction Form",
        "arf-mcp",
        "stock.thekingfilter.com",
        "WriteGate",
        "Lethal Trifecta",
        "verify_memo_numbers.py",
    ):
        assert keyword in text


def test_verifier_catches_chinese_fullwidth_colon_and_percent() -> None:
    draft = "NVDA ARF：88.5，D1，ROE：99.0％，P/S：88.0x。"
    report = verify_markdown_claims(draft, _sample_snapshots())
    assert report.passed is False
    metrics = {m.metric for m in report.mismatches}
    assert metrics == {"arf", "decile", "roe", "ps_ratio"}


def test_verifier_carries_single_ticker_across_sentences_and_resets_on_blank_line() -> None:
    draft = (
        "NVDA is expensive. ARF 88.5 and D1.\n"
        "\n"
        "Unrelated paragraph mentions ARF 99.0 and D1 with no ticker.\n"
    )
    report = verify_markdown_claims(draft, _sample_snapshots())
    assert report.passed is False
    assert [(m.line_number, m.ticker, m.metric) for m in report.mismatches] == [
        (1, "NVDA", "arf"),
        (1, "NVDA", "decile"),
    ]


def test_flagship_publishing_skill_omits_invalid_replay_audit_detail_arg() -> None:
    text = (SKILLS_DIR / "flagship-publishing" / "SKILL.md").read_text(encoding="utf-8")
    assert 'get_replay_audit(detail=' not in text

