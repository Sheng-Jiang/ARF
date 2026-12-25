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


def test_scorecard_forbids_extra_fields_and_bad_weights():
    with pytest.raises(ValidationError):
        DiligenceCriterion(id="a", criterion="A", weight=1.0, extra_field=True)  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="must sum to 1.0"):
        DiligenceScorecard(
            id="bad",
            name="Bad",
            purpose="Bad weights",
            criteria=[DiligenceCriterion(id="a", criterion="A", weight=0.5)],
        )

    with pytest.raises(ValidationError, match="duplicate criterion IDs"):
        DiligenceScorecard(
            id="dup",
            name="Dup",
            purpose="Duplicate IDs",
            criteria=[
                DiligenceCriterion(id="a", criterion="A1", weight=0.5),
                DiligenceCriterion(id="a", criterion="A2", weight=0.5),
            ],
        )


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

