"""Deterministic productized diligence scorecard engine and memo renderer."""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path
from typing import Any, Literal, Self

import pandas as pd
import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DiligenceVerdict = Literal["GO", "CONDITIONAL", "NO_GO"]

DEFAULT_SKILLS_DIR = Path(__file__).resolve().parents[1] / "config" / "skills"

CRITICAL_VETO_MIN_WEIGHT = 0.12
CRITICAL_VETO_MAX_SCORE = 3.0
NO_GO_THRESHOLD = 5.5
GO_THRESHOLD = 7.5
_EPS = 1e-9


def _is_bool_like(value: object) -> bool:
    """Reject Python bool and NumPy 1.x/2.x boolean scalars from numeric fields."""
    return isinstance(value, bool) or type(value).__name__ in ("bool", "bool_")


class DiligenceCriterion(BaseModel):
    """Single weighted criterion inside a 0–10 diligence scorecard."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    criterion: str = Field(min_length=1)
    weight: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    guidance: str = ""

    @field_validator("weight", mode="before")
    @classmethod
    def _reject_bool_weight(cls, value: object) -> object:
        if _is_bool_like(value):
            raise ValueError("weight must be numeric, not bool")
        return value


class DiligenceScorecard(BaseModel):
    """Strictly validated 0–10 investment or technical diligence scorecard."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: Literal["diligence"] = "diligence"
    purpose: str = Field(min_length=1)
    version: str = "1.0"
    scoring_scale: Literal["0-10"] = "0-10"
    criteria: list[DiligenceCriterion] = Field(min_length=10, max_length=10)

    @property
    def total_weight(self) -> float:
        return sum(item.weight for item in self.criteria)

    @model_validator(mode="after")
    def validate_weights_and_ids(self) -> Self:
        ids = [item.id for item in self.criteria]
        if len(ids) != len(set(ids)):
            raise ValueError(f"{self.id}: duplicate criterion IDs in scorecard")
        if abs(self.total_weight - 1.0) > _EPS:
            raise ValueError(
                f"{self.id}: criterion weights must sum to 1.0 (got {self.total_weight})"
            )
        return self


class CriterionResult(BaseModel):
    """Scored outcome for a single diligence criterion."""

    model_config = ConfigDict(extra="forbid")

    id: str
    criterion: str
    weight: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    score: float = Field(ge=0.0, le=10.0, allow_inf_nan=False)
    weighted_contribution: float = Field(ge=0.0, le=10.0, allow_inf_nan=False)
    is_critical_veto: bool
    note: str = ""

    @field_validator("weight", "score", "weighted_contribution", mode="before")
    @classmethod
    def _reject_bool_numbers(cls, value: object) -> object:
        if _is_bool_like(value):
            raise ValueError("numeric field cannot be bool")
        return value


class DiligenceAssessment(BaseModel):
    """Complete deterministic output of evaluating one target on a scorecard."""

    model_config = ConfigDict(extra="forbid")

    scorecard_id: str
    scorecard_name: str
    target_name: str
    ticker: str | None = None
    as_of_date: date
    evaluator: str = "ARF 2.0 Intelligence Desk"
    weighted_score: float = Field(ge=0.0, le=10.0, allow_inf_nan=False)
    verdict: DiligenceVerdict
    critical_vetoes: list[str] = Field(default_factory=list)
    results: list[CriterionResult] = Field(default_factory=list)
    quant_context: dict[str, object] = Field(default_factory=dict)
    executive_summary: str = ""

    @field_validator("weighted_score", mode="before")
    @classmethod
    def _reject_bool_weighted(cls, value: object) -> object:
        if _is_bool_like(value):
            raise ValueError("weighted_score must be numeric, not bool")
        return value


def load_scorecards(
    skills_dir: Path = DEFAULT_SKILLS_DIR,
) -> dict[str, DiligenceScorecard]:
    """Load all diligence scorecards (YAML templates containing ``criteria``)."""
    scorecards: dict[str, DiligenceScorecard] = {}
    for path in sorted(skills_dir.glob("*.yaml")):
        with path.open(encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}
        if not isinstance(raw, dict) or "criteria" not in raw:
            continue
        card = DiligenceScorecard.model_validate(raw)
        if card.id in scorecards:
            raise ValueError(f"Duplicate scorecard id: {card.id!r}")
        scorecards[card.id] = card
    if not scorecards:
        raise ValueError(f"No diligence scorecards found in {skills_dir}")
    return scorecards


def _validate_score(criterion_id: str, value: object) -> float:
    if _is_bool_like(value):
        raise ValueError(f"Score for {criterion_id!r} must be numeric, not bool")
    try:
        numeric = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Score for {criterion_id!r} must be numeric") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"Score for {criterion_id!r} must be finite")
    if numeric < 0.0 or numeric > 10.0:
        raise ValueError(
            f"Score for {criterion_id!r} must be between 0 and 10 (got {numeric})"
        )
    return 0.0 if numeric == 0.0 else numeric


def evaluate_scorecard(
    scorecard: DiligenceScorecard,
    target_name: str,
    scores: dict[str, float],
    notes: dict[str, str] | None = None,
    *,
    ticker: str | None = None,
    as_of_date: date | None = None,
    evaluator: str = "ARF 2.0 Intelligence Desk",
    quant_context: dict[str, object] | None = None,
    executive_summary: str = "",
) -> DiligenceAssessment:
    """Deterministically score a target and apply red-flag veto gates."""
    target = target_name.strip()
    if not target:
        raise ValueError("target_name must be non-empty")

    expected_ids = {item.id for item in scorecard.criteria}
    provided_ids = set(scores.keys())
    missing = sorted(expected_ids - provided_ids)
    unknown = sorted(provided_ids - expected_ids)
    if missing:
        raise ValueError(f"Missing criterion scores: {', '.join(missing)}")
    if unknown:
        raise ValueError(f"Unknown criterion IDs: {', '.join(unknown)}")

    note_map = notes or {}
    results: list[CriterionResult] = []
    vetoes: list[str] = []
    weighted_total = 0.0

    for item in scorecard.criteria:
        score = _validate_score(item.id, scores[item.id])
        contribution = round(item.weight * score, 4)
        weighted_total += item.weight * score
        is_veto = (
            item.weight >= CRITICAL_VETO_MIN_WEIGHT - _EPS
            and score <= CRITICAL_VETO_MAX_SCORE + _EPS
        )
        if is_veto:
            vetoes.append(item.criterion)
        results.append(
            CriterionResult(
                id=item.id,
                criterion=item.criterion,
                weight=item.weight,
                score=score,
                weighted_contribution=min(10.0, max(0.0, contribution)),
                is_critical_veto=is_veto,
                note=str(note_map.get(item.id, "") or "").strip(),
            )
        )

    # Evaluate verdict gates on the unrounded total with float tolerance so
    # 7.496 never rounds up across the 7.50 GO threshold.
    if weighted_total < NO_GO_THRESHOLD - _EPS or len(vetoes) >= 2:
        verdict: DiligenceVerdict = "NO_GO"
    elif weighted_total < GO_THRESHOLD - _EPS or len(vetoes) == 1:
        verdict = "CONDITIONAL"
    else:
        verdict = "GO"

    # Floor (with tiny epsilon for exact binary floats) so displayed score
    # stays consistent with threshold-based verdicts.
    floored = math.floor((weighted_total + 1e-12) * 100.0) / 100.0
    weighted_score = min(10.0, max(0.0, 0.0 if floored == 0.0 else floored))

    cleaned_ticker = ticker.strip().upper() if ticker and ticker.strip() else None
    return DiligenceAssessment(
        scorecard_id=scorecard.id,
        scorecard_name=scorecard.name,
        target_name=target,
        ticker=cleaned_ticker,
        as_of_date=as_of_date or date.today(),
        evaluator=evaluator.strip() or "ARF 2.0 Intelligence Desk",
        weighted_score=weighted_score,
        verdict=verdict,
        critical_vetoes=vetoes,
        results=results,
        quant_context=dict(quant_context or {}),
        executive_summary=executive_summary.strip(),
    )


def _fmt_inline(value: object) -> str:
    if value is None:
        return "—"
    text = str(value).replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()
    return text if text else "—"


def _fmt_cell(value: object) -> str:
    if value is None:
        return "—"
    text = (
        str(value)
        .replace("\r\n", " ")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("\\", "\\\\")
        .replace("|", "\\|")
        .strip()
    )
    return text if text else "—"


def _fmt_weight(weight: float) -> str:
    pct = weight * 100.0
    if abs(pct - round(pct)) < 1e-6:
        return f"{round(pct)}%"
    return f"{pct:.1f}%"


def render_diligence_memo_markdown(assessment: DiligenceAssessment) -> str:
    """Render a client-ready Go / No-Go diligence memo in Markdown."""
    verdict_badge = {
        "GO": "🟢 GO",
        "CONDITIONAL": "🟡 CONDITIONAL",
        "NO_GO": "🔴 NO-GO",
    }[assessment.verdict]

    target_label = _fmt_inline(assessment.target_name)
    title_target = (
        f"{target_label} ({_fmt_inline(assessment.ticker)})"
        if assessment.ticker
        else target_label
    )
    safe_id = _fmt_inline(assessment.scorecard_id).replace("`", "")
    lines = [
        f"# {_fmt_inline(assessment.scorecard_name)}: {title_target}",
        "",
        f"- **Verdict:** **{verdict_badge}**",
        f"- **Weighted Score:** **{assessment.weighted_score:.2f} / 10.00**",
        f"- **Assessment Date:** {assessment.as_of_date.isoformat()}",
        f"- **Prepared By:** {_fmt_inline(assessment.evaluator)}",
        f"- **Scorecard ID:** `{safe_id}`",
        "",
    ]

    if assessment.executive_summary:
        lines.extend([
            "## Executive Summary",
            "",
            assessment.executive_summary,
            "",
        ])

    if assessment.quant_context:
        lines.extend([
            "## ARF 2.0 Quantitative Context",
            "",
            "| Metric | Value |",
            "| --- | --- |",
        ])
        for key, value in assessment.quant_context.items():
            lines.append(f"| {_fmt_cell(key)} | {_fmt_cell(value)} |")
        lines.append("")

    if assessment.critical_vetoes:
        lines.extend([
            "## Critical Red-Flag Vetoes Triggered",
            "",
            *(
                f"- ⚠️ **{_fmt_inline(name)}** "
                f"(high-weight criterion scored ≤ {CRITICAL_VETO_MAX_SCORE:.1f}/10)"
                for name in assessment.critical_vetoes
            ),
            "",
        ])

    lines.extend([
        f"## {len(assessment.results)}-Criterion Scorecard Breakdown",
        "",
        "| Criterion | Weight | Score (/10) | Weighted | Flag | Evidence / Notes |",
        "| --- | ---: | ---: | ---: | :---: | --- |",
    ])
    for item in assessment.results:
        flag = "⚠️ VETO" if item.is_critical_veto else "—"
        score_disp = 0.0 if item.score == 0.0 else item.score
        lines.append(
            f"| {_fmt_cell(item.criterion)} "
            f"| {_fmt_weight(item.weight)} "
            f"| {score_disp:.2f} "
            f"| {item.weighted_contribution:.2f} "
            f"| {flag} "
            f"| {_fmt_cell(item.note)} |"
        )

    lines.extend([
        "",
        "---",
        "",
        "### Deterministic Verdict Rules",
        "",
        f"- **Critical Veto:** Any criterion with weight ≥ {CRITICAL_VETO_MIN_WEIGHT:.0%} "
        f"scored ≤ {CRITICAL_VETO_MAX_SCORE:.1f}/10.",
        f"- **NO-GO:** Weighted score < {NO_GO_THRESHOLD:.1f} **OR** ≥ 2 critical vetoes.",
        f"- **CONDITIONAL:** Weighted score {NO_GO_THRESHOLD:.1f}–{GO_THRESHOLD - 0.01:.2f} "
        "**OR** 1 critical veto.",
        f"- **GO:** Weighted score ≥ {GO_THRESHOLD:.1f} **AND** 0 critical vetoes.",
        "",
        "_Generated deterministically by the ARF 2.0 Intelligence Desk. "
        "Verdicts and vetoes are computed outside any LLM._",
    ])
    return "\n".join(lines).rstrip() + "\n"


def extract_snapshot_quant_context(
    conn: Any,
    ticker: str,
    *,
    as_of_date: date | None = None,
) -> dict[str, object]:
    """Read-only snapshot quantitative context lookup for a scored ticker."""
    clean = ticker.strip().upper()
    if not clean:
        return {}
    try:
        if as_of_date is not None:
            df = conn.execute(
                """
                SELECT * FROM snapshots
                WHERE UPPER(ticker) = ? AND as_of_date <= ?
                ORDER BY as_of_date DESC LIMIT 1
                """,
                [clean, as_of_date],
            ).fetchdf()
        else:
            df = conn.execute(
                """
                SELECT * FROM snapshots
                WHERE UPPER(ticker) = ?
                ORDER BY as_of_date DESC LIMIT 1
                """,
                [clean],
            ).fetchdf()
    except Exception:
        return {}

    if df.empty:
        return {}

    row = df.iloc[0].to_dict()
    fields = (
        ("as_of_date", "as_of_date"),
        ("leg", "leg"),
        ("layer", "layer"),
        ("cohort", "cohort"),
        ("price", "price"),
        ("currency", "currency"),
        ("market_cap_usd", "market_cap_usd"),
        ("arf", "arf"),
        ("decile", "decile"),
        ("e_score", "e_score"),
        ("v_score", "v_score"),
        ("roe", "roe"),
        ("ps_ratio", "ps_ratio"),
        ("forward_pe", "forward_pe"),
        ("implied_growth", "implied_growth"),
        ("froth_flag", "froth_flag"),
        ("solvency_stress_flag", "solvency_stress_flag"),
        ("net_debt_to_ebitda", "net_debt_to_ebitda"),
        ("interest_coverage", "interest_coverage"),
    )
    out: dict[str, object] = {}
    for col, label in fields:
        val = row.get(col)
        if val is None or pd.isna(val):
            continue
        if isinstance(val, pd.Timestamp):
            out[label] = val.date().isoformat()
        elif isinstance(val, date):
            out[label] = val.isoformat()
        elif _is_bool_like(val):
            out[label] = bool(val)
        elif isinstance(val, (int, float)):
            num = float(val)
            if not math.isfinite(num):
                continue
            out[label] = int(round(num)) if col == "decile" else round(num, 4)
        else:
            out[label] = str(val)
    return out
