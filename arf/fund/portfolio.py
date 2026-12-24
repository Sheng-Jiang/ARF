"""Deterministic portfolio target construction and validation."""

from __future__ import annotations

from collections.abc import Mapping
from math import isfinite
from typing import TYPE_CHECKING, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field

from arf.fund.models import Signal
from arf.fund.signals import InvestmentApproach, get_investment_approach

if TYPE_CHECKING:
    from arf.fund.pipeline import StrategyRecord
    from arf.fund.spec import FundSpec, PortfolioMode

FlatReason: TypeAlias = Literal["no_eligible_positions", "missing_long_side", "missing_short_side"]
WEIGHT_TOLERANCE = 1e-9


class BlendResult(BaseModel):
    """Raw opinions, permitted sizing scores, and strategy target weights."""
    model_config = ConfigDict(extra="forbid")

    convictions: dict[str, float]
    weights: dict[str, float]
    eligible_scores: dict[str, float] = Field(default_factory=dict)
    flat_reason: FlatReason | None = None


def blend_signals(
    signals: list[Signal],
    model_weights: Mapping[str, float],
    gross_target: float,
    *,
    mode: PortfolioMode,
    investment_approaches: Mapping[str, InvestmentApproach],
) -> BlendResult:
    """Blend voting opinions, respecting each analyst's permission to short.

    Abstentions are excluded from both averages; neutral opinions still vote.
    All opinions contribute to ownership. Only short-capable analysts' signed
    opinions and long-only analysts' positive opinions contribute to the short
    assessment. Long-only bearishness can therefore reduce ownership without
    creating or strengthening short evidence.

    Eligible scores are normalized to gross_target. Dollar-neutral strategies
    allocate half to each side, or target zero when either side is missing.
    Invalid modes, profiles, weights, or signal values raise ValueError.
    """
    if mode not in ("long_only", "long_short", "dollar_neutral"):
        raise ValueError(f"unknown portfolio mode {mode!r}")
    if not isfinite(gross_target) or gross_target <= 0:
        raise ValueError("gross_target must be finite and positive")
    for name, weight in model_weights.items():
        if not isfinite(weight) or weight <= 0:
            raise ValueError(f"analyst {name!r}: blend weight must be finite and positive")
        if investment_approaches.get(name) not in ("long_only", "long_short"):
            raise ValueError(f"analyst {name!r}: missing or invalid investment approach")

    weighted_sum: dict[str, float] = {}
    short_sum: dict[str, float] = {}
    weight_total: dict[str, float] = {}
    for signal in signals:
        name, ticker, value = signal.model_name, signal.ticker, signal.value
        if name not in model_weights:
            raise ValueError(f"{ticker}: analyst {name!r} has no blend weight")
        if not isfinite(value) or not -1 <= value <= 1:
            raise ValueError(f"{ticker}: analyst {name!r} signal must be finite and within [-1, 1]")
        if signal.metadata.get("abstained") is True:
            continue
        weight = model_weights[name]
        short_value = value if investment_approaches[name] == "long_short" else max(value, 0.0)
        weighted_sum[ticker] = weighted_sum.get(ticker, 0.0) + weight * value
        short_sum[ticker] = short_sum.get(ticker, 0.0) + weight * short_value
        weight_total[ticker] = weight_total.get(ticker, 0.0) + weight
        if not all(
            isfinite(v) for v in (weighted_sum[ticker], short_sum[ticker], weight_total[ticker])
        ):
            raise ValueError(f"{ticker}: blended signal totals must be finite")

    tickers = sorted({s.ticker for s in signals})
    convictions = {
        t: weighted_sum[t] / weight_total[t] if weight_total.get(t) else 0.0 for t in tickers
    }
    short_assessments = {
        t: short_sum[t] / weight_total[t] if weight_total.get(t) else 0.0 for t in tickers
    }
    scores = {
        t: max(convictions[t], 0.0) + (min(short_assessments[t], 0.0) if mode != "long_only" else 0.0)
        for t in tickers
    }
    weights = dict.fromkeys(tickers, 0.0)
    flat_reason: FlatReason | None = None
    if mode == "dollar_neutral":
        longs = sum(max(score, 0.0) for score in scores.values())
        shorts = sum(-min(score, 0.0) for score in scores.values())
        if longs < WEIGHT_TOLERANCE and shorts < WEIGHT_TOLERANCE:
            flat_reason = "no_eligible_positions"
        elif longs < WEIGHT_TOLERANCE:
            flat_reason = "missing_long_side"
        elif shorts < WEIGHT_TOLERANCE:
            flat_reason = "missing_short_side"
        else:
            weights = {
                t: score / (longs if score > 0 else shorts) * (gross_target / 2)
                for t, score in scores.items()
            }
    else:
        gross = sum(abs(score) for score in scores.values())
        if gross < WEIGHT_TOLERANCE:
            flat_reason = "no_eligible_positions"
        else:
            weights = {t: score / gross * gross_target for t, score in scores.items()}

    return BlendResult(
        convictions=convictions,
        eligible_scores=scores,
        weights=weights,
        flat_reason=flat_reason,
    )


def validate_targets(
    spec: FundSpec,
    strategies: list[StrategyRecord],
    final_weights: dict[str, float],
) -> None:
    """Raise ValueError if the proposed book violates its recorded mandate.

    Short evidence is recomputed from the signals and declared profiles rather
    than trusting the sizing output. All checks run before any orders are sent.
    Contributions are fractions of fund equity, not of strategy capital.
    """
    by_name = {s.name: s for s in spec.strategies}
    if len(strategies) != len(by_name) or {s.name for s in strategies} != set(by_name):
        raise ValueError(f"{spec.name}: strategy contributions do not match the mandate")
    total_slice = sum(s.weight for s in spec.strategies)
    if not isfinite(total_slice) or total_slice <= 0:
        raise ValueError(f"{spec.name}: strategy allocations must have a finite, positive total")
    combined: dict[str, float] = {}
    for record in strategies:
        strategy = by_name[record.name]
        scope = f"strategy {strategy.name!r}"
        expected_slice = strategy.weight / total_slice
        if (
            not isfinite(record.slice)
            or record.slice <= 0
            or abs(record.slice - expected_slice) > WEIGHT_TOLERANCE
        ):
            raise ValueError(f"{scope}: capital slice does not match the mandate")
        evidence = blend_signals(
            record.signals,
            strategy.model_weights,
            strategy.blend.gross_target,
            mode=strategy.blend.mode,
            investment_approaches={
                m.name: get_investment_approach(m.name) for m in strategy.models
            },
        )
        if record.eligible_scores.keys() != evidence.eligible_scores.keys():
            raise ValueError(f"{scope}: eligible score tickers do not match analyst signals")
        for ticker, score in record.eligible_scores.items():
            if not isfinite(score) or abs(score - evidence.eligible_scores[ticker]) > WEIGHT_TOLERANCE:
                raise ValueError(f"{scope}, {ticker}: eligible score does not match analyst evidence")
        for label, weights, gross_limit in (
            ("target", record.weights, strategy.blend.gross_target),
            ("final contribution", record.final_contribution, strategy.blend.gross_target * expected_slice),
        ):
            for ticker, weight in weights.items():
                if not isfinite(weight):
                    raise ValueError(f"{scope}, {ticker}: {label} must be finite")
                if strategy.blend.mode == "long_only" and weight < -WEIGHT_TOLERANCE:
                    raise ValueError(f"{scope}, {ticker}: long-only {label} cannot be negative")
                if weight < -WEIGHT_TOLERANCE and evidence.eligible_scores.get(ticker, 0.0) >= 0:
                    raise ValueError(
                        f"{scope}, {ticker}: negative {label} has no eligible short evidence"
                    )
                if evidence.flat_reason is not None and abs(weight) > WEIGHT_TOLERANCE:
                    raise ValueError(f"{scope}, {ticker}: {evidence.flat_reason} requires zero {label}")
            gross = sum(abs(w) for w in weights.values())
            if not isfinite(gross) or gross > gross_limit + WEIGHT_TOLERANCE:
                raise ValueError(f"{scope}: {label} exceeds strategy gross target")
            if strategy.blend.mode == "dollar_neutral" and abs(sum(weights.values())) > WEIGHT_TOLERANCE:
                raise ValueError(f"{scope}: {label} is not dollar-neutral")
        for ticker, weight in record.final_contribution.items():
            combined[ticker] = combined.get(ticker, 0.0) + weight

    for ticker in sorted(set(combined) | set(final_weights)):
        weight = final_weights.get(ticker, 0.0)
        contribution = combined.get(ticker, 0.0)
        if not isfinite(weight) or not isfinite(contribution):
            raise ValueError(f"{spec.name}, {ticker}: final weight and contributions must be finite")
        if abs(weight - contribution) > WEIGHT_TOLERANCE:
            raise ValueError(f"{spec.name}, {ticker}: strategy contributions do not sum to final weight")
        if abs(weight) > spec.risk.max_position_pct + WEIGHT_TOLERANCE:
            raise ValueError(f"{spec.name}, {ticker}: final weight exceeds max_position_pct")
    gross = sum(abs(w) for w in final_weights.values())
    if not isfinite(gross) or gross > spec.risk.max_gross_exposure + WEIGHT_TOLERANCE:
        raise ValueError(f"{spec.name}: final weights exceed max_gross_exposure")
