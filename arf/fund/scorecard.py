"""Scorecard — analyst hit rates / IC and strategy sleeve attribution.

Carved out from `hedge_fund/scorecard/{models,analysts,strategies,__init__}.py`
at commit `0b0f366`.
"""

from __future__ import annotations

from math import sqrt

import numpy as np
from pydantic import BaseModel, ConfigDict, computed_field

from arf.fund.pipeline import SessionRecord

# A date's IC needs this many ranked names to mean anything at all.
_MIN_VIEWS_PER_DATE = 3


class AnalystScore(BaseModel):
    """How one alpha model's views held up over the fund's own horizon."""
    model_config = ConfigDict(extra="forbid")

    name: str
    n_views: int
    n_directional: int
    n_abstained: int
    hit_rate: float | None
    slugging: float | None
    ic_mean: float | None
    ic_std: float | None
    ic_t_stat: float | None
    n_dates: int


class StrategyScore(BaseModel):
    """What one strategy's sleeve earned, period by period, between executions."""
    model_config = ConfigDict(extra="forbid")

    name: str
    n_periods: int
    pnl: float
    return_pct: float
    win_rate: float | None
    share_of_pnl: float | None
    max_drawdown_pct: float


class Scorecard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fund: str
    first_session: str
    last_session: str
    horizon: str | None
    analysts: list[AnalystScore]
    strategies: list[StrategyScore]
    fund_pnl: float

    @computed_field
    @property
    def unattributed(self) -> float:
        """Fund P&L no sleeve explains: whole-share rounding, cash, and costs."""
        return self.fund_pnl - sum(s.pnl for s in self.strategies)


def score_analysts(records: list[SessionRecord]) -> list[AnalystScore]:
    """One score per analyst that gave a view in a decision followed by another."""
    decided = [r for r in records if r.decision is not None]
    views: dict[str, list[tuple[str, float, float, float]]] = {}
    abstained: dict[str, int] = {}
    for current, following in zip(decided, decided[1:], strict=False):
        benchmark_return = following.benchmark_close / current.benchmark_close - 1
        seen: set[tuple[str, str]] = set()
        for strategy in current.decision.strategies:
            for signal in strategy.signals:
                key = (signal.model_name, signal.ticker)
                if key in seen:
                    continue
                seen.add(key)
                if signal.metadata.get("abstained") is True:
                    abstained[signal.model_name] = abstained.get(signal.model_name, 0) + 1
                    continue
                price_now = current.price_at(signal.ticker)
                price_next = following.price_at(signal.ticker)
                if price_now is None or price_next is None:
                    continue
                forward = price_next / price_now - 1
                views.setdefault(signal.model_name, []).append(
                    (current.session, signal.value, forward, forward - benchmark_return)
                )
    names = sorted(set(views) | set(abstained))
    return [_score_analyst(name, views.get(name, []), abstained.get(name, 0)) for name in names]


def score_strategies(records: list[SessionRecord]) -> list[StrategyScore]:
    """One score per strategy that appeared in an execution followed by another."""
    executions = [r for r in records if r.executed is not None]
    total = fund_pnl(records)
    period_returns: dict[str, list[float]] = {}
    dollars: dict[str, float] = {}
    for current, following in zip(executions, executions[1:], strict=False):
        equity = current.executed.equity_before
        for strategy in current.executed.strategies:
            period = 0.0
            for ticker, fraction in strategy.final_contribution.items():
                if fraction == 0:
                    continue
                price_now = current.price_at(ticker)
                price_next = following.price_at(ticker)
                if price_now is None or price_next is None:
                    continue
                period += fraction * (price_next / price_now - 1)
            period_returns.setdefault(strategy.name, []).append(period)
            dollars[strategy.name] = dollars.get(strategy.name, 0.0) + period * equity

    scores: list[StrategyScore] = []
    for name, returns in period_returns.items():
        scores.append(
            StrategyScore(
                name=name,
                n_periods=len(returns),
                pnl=dollars[name],
                return_pct=_compound(returns),
                win_rate=sum(1 for r in returns if r > 0) / len(returns),
                share_of_pnl=dollars[name] / total if total != 0 else None,
                max_drawdown_pct=_max_drawdown(returns),
            )
        )
    return scores


def fund_pnl(records: list[SessionRecord]) -> float:
    """Pre-fill equity at the last execution minus the first."""
    executions = [r for r in records if r.executed is not None]
    if len(executions) < 2:
        return 0.0
    return executions[-1].executed.equity_before - executions[0].executed.equity_before


def score(records: list[SessionRecord]) -> Scorecard:
    """Grade *records*, in session order. Raises ValueError on an empty list."""
    if not records:
        raise ValueError("nothing to score: no sessions recorded")
    first_decision = next((r.decision for r in records if r.decision is not None), None)
    return Scorecard(
        fund=records[0].fund,
        first_session=records[0].session,
        last_session=records[-1].session,
        horizon=first_decision.spec.cadence_label if first_decision is not None else None,
        analysts=score_analysts(records),
        strategies=score_strategies(records),
        fund_pnl=fund_pnl(records),
    )


def _score_analyst(
    name: str,
    views: list[tuple[str, float, float, float]],
    n_abstained: int,
) -> AnalystScore:
    directional = [(value, excess) for _, value, _, excess in views if value != 0]
    hits = [
        abs(excess)
        for value, excess in directional
        if excess != 0 and (value > 0) == (excess > 0)
    ]
    misses = [
        abs(excess)
        for value, excess in directional
        if excess == 0 or (value > 0) != (excess > 0)
    ]
    hit_rate = len(hits) / len(directional) if directional else None
    slugging = None
    if hits and misses and sum(misses) > 0:
        slugging = (sum(hits) / len(hits)) / (sum(misses) / len(misses))

    by_date: dict[str, list[tuple[float, float]]] = {}
    for session, value, forward, _ in views:
        by_date.setdefault(session, []).append((value, forward))
    ics: list[float] = []
    for pairs in by_date.values():
        if len(pairs) < _MIN_VIEWS_PER_DATE:
            continue
        ic = _spearman(np.array([v for v, _ in pairs]), np.array([f for _, f in pairs]))
        if ic is not None:
            ics.append(ic)
    ic_mean = float(np.mean(ics)) if ics else None
    ic_std = float(np.std(ics, ddof=1)) if len(ics) >= 2 else None
    ic_t_stat = ic_mean / ic_std * sqrt(len(ics)) if ic_std else None

    return AnalystScore(
        name=name,
        n_views=len(views),
        n_directional=len(directional),
        n_abstained=n_abstained,
        hit_rate=hit_rate,
        slugging=slugging,
        ic_mean=ic_mean,
        ic_std=ic_std,
        ic_t_stat=ic_t_stat,
        n_dates=len(ics),
    )


def _spearman(x: np.ndarray, y: np.ndarray) -> float | None:
    """Pearson correlation of average ranks; None with <3 points or zero variance."""
    if len(x) < _MIN_VIEWS_PER_DATE:
        return None
    rx = _average_ranks(x)
    ry = _average_ranks(y)
    dx = rx - rx.mean()
    dy = ry - ry.mean()
    denominator = sqrt(float((dx * dx).sum()) * float((dy * dy).sum()))
    if denominator == 0:
        return None
    return float((dx * dy).sum() / denominator)


def _average_ranks(values: np.ndarray) -> np.ndarray:
    """1-based ranks; a tie group shares the mean of the positions it spans."""
    _, inverse, counts = np.unique(values, return_inverse=True, return_counts=True)
    last_position = np.cumsum(counts)
    return (last_position - (counts - 1) / 2)[inverse]


def _compound(returns: list[float]) -> float:
    value = 1.0
    for r in returns:
        value *= 1 + r
    return value - 1


def _max_drawdown(returns: list[float]) -> float:
    value = 1.0
    peak = 1.0
    worst = 0.0
    for r in returns:
        value *= 1 + r
        if value > peak:
            peak = value
        drawdown = (peak - value) / peak
        if drawdown > worst:
            worst = drawdown
    return worst
