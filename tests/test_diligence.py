"""Unit tests for the deterministic ARF 2.0 diligence scorecard engine."""

from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from arf.diligence import (
    DiligenceCriterion,
    DiligenceScorecard,
    evaluate_scorecard,
    load_scorecards,
    render_diligence_memo_markdown,
)

SKILLS_DIR = Path(__file__).parent.parent / "config" / "skills"


def test_load_scorecards_loads_both_ten_point_templates():
    cards = load_scorecards(SKILLS_DIR)
    assert set(cards) == {"ai_biopharma_wetlab_diligence", "wrapper_red_flag_audit"}
    for card in cards.values():
        assert len(card.criteria) == 10
        assert card.total_weight == pytest.approx(1.0)


def test_scorecard_forbids_extra_fields_and_bad_weights(tmp_path: Path):
    import yaml

    with pytest.raises(ValidationError):
        DiligenceCriterion(id="a", criterion="A", weight=1.0, extra_field=True)  # type: ignore[call-arg]

    bad_weights = [
        DiligenceCriterion(id=f"c{i}", criterion=f"C{i}", weight=0.05) for i in range(10)
    ]
    with pytest.raises(ValidationError, match="must sum to 1.0"):
        DiligenceScorecard(
            id="bad",
            name="Bad",
            purpose="Bad weights",
            criteria=bad_weights,
        )

    dup_criteria = [
        DiligenceCriterion(id="a", criterion="A1", weight=0.1),
        DiligenceCriterion(id="a", criterion="A2", weight=0.1),
        *[
            DiligenceCriterion(id=f"c{i}", criterion=f"C{i}", weight=0.1)
            for i in range(8)
        ],
    ]
    with pytest.raises(ValidationError, match="duplicate criterion IDs"):
        DiligenceScorecard(
            id="dup",
            name="Dup",
            purpose="Duplicate IDs",
            criteria=dup_criteria,
        )

    nine_criteria = [
        {
            "id": f"c{i}",
            "criterion": f"C{i}",
            "weight": 0.2 if i == 0 else 0.1,
        }
        for i in range(9)
    ]
    nine_payload = {
        "id": "nine_point",
        "name": "Nine Point",
        "purpose": "Too few criteria",
        "criteria": nine_criteria,
    }
    with pytest.raises(ValidationError):
        DiligenceScorecard.model_validate(nine_payload)

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "nine.yaml").write_text(
        yaml.safe_dump(nine_payload), encoding="utf-8"
    )
    with pytest.raises(ValidationError):
        load_scorecards(skills_dir)


def test_evaluate_scorecard_verdicts_and_critical_veto_gates():
    card = load_scorecards(SKILLS_DIR)["wrapper_red_flag_audit"]
    all_eight = {item.id: 8.0 for item in card.criteria}

    go = evaluate_scorecard(card, "Acme Infra", all_eight, as_of_date=date(2026, 12, 25))
    assert go.verdict == "GO"
    assert go.weighted_score == pytest.approx(8.0)
    assert go.critical_vetoes == []

    # One high-weight criterion <= 3.0 downgrades an otherwise GO score to CONDITIONAL.
    one_veto_scores = {**all_eight, "frontier_2x_survival": 3.0}
    one_veto = evaluate_scorecard(card, "ThinWrapper AI", one_veto_scores)
    assert one_veto.weighted_score >= 7.0
    assert one_veto.verdict == "CONDITIONAL"
    assert one_veto.critical_vetoes == ["Frontier 2x capability survival"]

    # Two high-weight vetoes force NO_GO even when the weighted mean stays above 5.5.
    two_veto_scores = {
        **all_eight,
        "frontier_2x_survival": 2.0,
        "proprietary_data_flywheel": 2.0,
        "unit_economics_surplus": 10.0,
        "outside_model_guardrails": 10.0,
    }
    two_veto = evaluate_scorecard(card, "HypeWrapper Co", two_veto_scores)
    assert two_veto.weighted_score >= 6.0
    assert two_veto.verdict == "NO_GO"
    assert len(two_veto.critical_vetoes) == 2

    # Score below 5.5 forces NO_GO even without vetoes.
    low_scores = {item.id: 5.0 for item in card.criteria}
    low = evaluate_scorecard(card, "Weak Startup", low_scores)
    assert low.verdict == "NO_GO"
    assert low.critical_vetoes == []


def test_evaluate_scorecard_validates_keys_and_bounds():
    card = load_scorecards(SKILLS_DIR)["wrapper_red_flag_audit"]
    valid = {item.id: 6.0 for item in card.criteria}

    missing = dict(valid)
    missing.pop("frontier_2x_survival")
    with pytest.raises(ValueError, match="Missing criterion scores"):
        evaluate_scorecard(card, "X", missing)

    with pytest.raises(ValueError, match="Unknown criterion IDs"):
        evaluate_scorecard(card, "X", {**valid, "bogus": 5.0})

    with pytest.raises(ValueError, match="between 0 and 10"):
        evaluate_scorecard(card, "X", {**valid, "frontier_2x_survival": 11.0})

    with pytest.raises(ValueError, match="between 0 and 10"):
        evaluate_scorecard(card, "X", {**valid, "frontier_2x_survival": -0.5})

    with pytest.raises(ValueError, match="must be finite"):
        evaluate_scorecard(card, "X", {**valid, "frontier_2x_survival": float("nan")})


def test_render_diligence_memo_markdown_includes_all_sections():
    card = load_scorecards(SKILLS_DIR)["wrapper_red_flag_audit"]
    scores = {item.id: 8.0 for item in card.criteria}
    scores["frontier_2x_survival"] = 2.0
    notes = {"frontier_2x_survival": "Relies solely on prompt chaining."}

    assessment = evaluate_scorecard(
        card,
        "DemoWrap",
        scores,
        notes,
        ticker="WRAP",
        as_of_date=date(2026, 12, 25),
        quant_context={"ARF": 88.2, "S-Flag": True},
        executive_summary="High narrative heat with weak durability.",
    )
    md = render_diligence_memo_markdown(assessment)

    assert "# 48-Hour Red-Flag Wrapper Audit: DemoWrap (WRAP)" in md
    assert "🟡 CONDITIONAL" in md
    assert "ARF 2.0 Quantitative Context" in md
    assert "Critical Red-Flag Vetoes Triggered" in md
    assert "Relies solely on prompt chaining." in md
    for item in card.criteria:
        assert item.criterion in md


def test_evaluate_scorecard_rounds_after_gates_and_handles_float_eps():
    import numpy as np

    card = load_scorecards(SKILLS_DIR)["wrapper_red_flag_audit"]

    # 7.496 < 7.50 -> must stay CONDITIONAL and NOT display 7.50.
    scores_7496 = {item.id: 7.5 for item in card.criteria}
    scores_7496["team_production_proof"] = 7.6
    scores_7496["eval_regression_discipline"] = 7.4
    res = evaluate_scorecard(card, "EdgeCase", scores_7496)
    assert res.verdict == "CONDITIONAL"
    assert res.weighted_score < 7.5

    # 5.496 < 5.50 -> must stay NO_GO.
    scores_5496 = {item.id: 5.5 for item in card.criteria}
    scores_5496["team_production_proof"] = 5.6
    scores_5496["eval_regression_discipline"] = 5.4
    res_low = evaluate_scorecard(card, "LowEdge", scores_5496)
    assert res_low.verdict == "NO_GO"
    assert res_low.weighted_score < 5.5

    # Float representation boundary: (0.1 + 0.2) * 10 = 3.0000000000000004 must still veto.
    scores_veto_eps = {item.id: 8.0 for item in card.criteria}
    scores_veto_eps["frontier_2x_survival"] = (0.1 + 0.2) * 10.0
    res_veto = evaluate_scorecard(card, "EpsVeto", scores_veto_eps)
    assert res_veto.critical_vetoes == ["Frontier 2x capability survival"]
    assert res_veto.verdict == "CONDITIONAL"

    # Reject numpy.bool_.
    bad_bool = {item.id: 6.0 for item in card.criteria}
    bad_bool["frontier_2x_survival"] = np.bool_(True)  # type: ignore[assignment]
    with pytest.raises(ValueError, match="not bool"):
        evaluate_scorecard(card, "BoolBad", bad_bool)


def test_render_diligence_memo_escapes_backslashes_pipes_and_newlines():
    card = load_scorecards(SKILLS_DIR)["wrapper_red_flag_audit"]
    scores = {item.id: 8.0 for item in card.criteria}
    notes = {"frontier_2x_survival": "line1\r\nline2 \\| col"}
    assessment = evaluate_scorecard(
        card,
        "Pipe\\Co\nInc",
        scores,
        notes,
        as_of_date=date(2026, 12, 25),
    )
    md = render_diligence_memo_markdown(assessment)
    assert "Pipe\\Co Inc" in md
    assert "line1 line2 \\\\\\| col" in md
    assert "\r" not in md

