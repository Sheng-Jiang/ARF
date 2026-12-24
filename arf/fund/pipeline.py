"""Pipeline records, order sizing, two-stage execution, and session loop.

Carved out from `hedge_fund/pipeline/{models,execution,stages,session}.py` at
commit `0b0f366`. The `hedge_fund.llm` dependency has been removed;
`SessionRecord.llm_model` is preserved as an optional field defaulting to None.
"""

from __future__ import annotations

import hashlib
import subprocess
from datetime import date as _date
from datetime import timedelta
from functools import lru_cache
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _version
from math import isclose, isfinite
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from arf.fund.broker import Broker
from arf.fund.clock import Clock, MissingPriceError, clock_for, execution_policy, is_intraday
from arf.fund.models import Fill, Order, Position, PriceClient, Signal
from arf.fund.portfolio import WEIGHT_TOLERANCE, FlatReason, blend_signals, validate_targets
from arf.fund.risk import ClampEvent, apply_limits
from arf.fund.signals import get_investment_approach
from arf.fund.spec import Fund, FundSpec, normalize_universe

# How far back to look for the most recent close: covers weekends, holiday
# clusters, and short trading halts without reaching into stale history.
_MARK_LOOKBACK_DAYS = 7

# Cash is compared to the cent: fills are whole shares at a float price, so
# two honest books can differ by float noise, never by money.
_CASH_TOLERANCE = 0.01


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


class TickerSkip(BaseModel):
    """A requested name that could not be traded this cycle, and why."""
    model_config = ConfigDict(extra="forbid")

    ticker: str
    reason: str


class StrategyRecord(BaseModel):
    """One strategy's slice of a cycle: its analysts' views and its sleeve."""
    model_config = ConfigDict(extra="forbid")

    name: str
    slice: float  # normalized capital slice of the fund
    signals: list[Signal]
    convictions: dict[str, float]
    weights: dict[str, float]
    eligible_scores: dict[str, float] = Field(default_factory=dict)
    flat_reason: FlatReason | None = None
    final_contribution: dict[str, float] = Field(default_factory=dict)


class DecisionRecord(BaseModel):
    """An auditable assessment, without orders or broker accounting."""
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2] = 2
    fund: str
    as_of: str
    spec: FundSpec
    universe: list[str]
    marks: dict[str, float]
    skipped: list[TickerSkip]
    strategies: list[StrategyRecord]
    target_weights: dict[str, float]
    clamps: list[ClampEvent]
    final_weights: dict[str, float]
    risk_scale_factor: float | None = None


class CycleRecord(BaseModel):
    """One tick of the fund, fully serialized."""
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2] = 2
    fund: str
    as_of: str
    spec: FundSpec
    universe: list[str]
    marks: dict[str, float]
    skipped: list[TickerSkip]
    strategies: list[StrategyRecord]
    target_weights: dict[str, float]
    clamps: list[ClampEvent]
    final_weights: dict[str, float]
    equity_before: float
    cash_before: float
    orders: list[Order]
    fills: list[Fill]
    positions: dict[str, int]
    cash: float
    nav: float
    risk_scale_factor: float | None = None
    original_assessment: DecisionRecord | None = None
    refreshed_assessment: DecisionRecord | None = None
    execution_as_of: str | None = None
    execution_policy: Literal["next_close", "next_bar"] | None = None


# ---------------------------------------------------------------------------
# Order construction
# ---------------------------------------------------------------------------


def build_orders(
    target_weights: dict[str, float],
    positions: dict[str, Position],
    marks: dict[str, float],
    equity: float,
) -> list[Order]:
    """Diff the target book against the broker's current book.

    Sizing floors toward zero so targets are never overshot. All sells are
    emitted before buys, sorted alphabetically within each group.
    """
    sells: list[Order] = []
    buys: list[Order] = []

    for ticker in sorted(set(target_weights) | set(positions)):
        mark = marks[ticker]
        target_shares = int(target_weights.get(ticker, 0.0) * equity / mark)
        current_shares = positions[ticker].shares if ticker in positions else 0
        delta = target_shares - current_shares
        if delta == 0:
            continue
        order = Order(
            ticker=ticker,
            side="buy" if delta > 0 else "sell",
            quantity=abs(delta),
            price=mark,
        )
        (buys if delta > 0 else sells).append(order)

    return sells + buys


# ---------------------------------------------------------------------------
# Two-stage pipeline: assess -> execute
# ---------------------------------------------------------------------------


def assess_fund(
    fund: Fund,
    as_of: str,
    data_client: PriceClient,
    universe: list[str],
    clock: Clock | None = None,
) -> DecisionRecord:
    """Construct validated target weights using only the assessment cutoff."""
    clock = clock or clock_for(fund.spec, data_client)
    if not clock.is_complete(as_of):
        raise ValueError(f"assessment {as_of} requires complete data")
    spec = fund.spec.model_copy(deep=True)
    universe = normalize_universe(universe)
    if is_intraday(as_of):
        marks, skipped = _mark_intraday_prices(universe, as_of, clock)
    else:
        marks, skipped = _mark_prices(universe, clock.session_date(as_of), data_client)

    tradeable = [t for t in universe if t in marks]

    total_slice = sum(s.weight for s, _ in fund.strategies)
    strategy_records: list[StrategyRecord] = []
    netted: dict[str, float] = dict.fromkeys(tradeable, 0.0)
    for strategy, staff in fund.strategies:
        signals: list[Signal] = []
        for ticker in tradeable:
            for model in staff:
                signals.append(model.predict(ticker, as_of, data_client))
        blend = blend_signals(
            signals,
            strategy.model_weights,
            strategy.blend.gross_target,
            mode=strategy.blend.mode,
            investment_approaches={
                m.name: get_investment_approach(m.name) for m in strategy.models
            },
        )
        slice_ = strategy.weight / total_slice
        for ticker, weight in blend.weights.items():
            netted[ticker] += slice_ * weight
        strategy_records.append(
            StrategyRecord(
                name=strategy.name,
                slice=slice_,
                signals=signals,
                convictions=blend.convictions,
                weights=blend.weights,
                eligible_scores=blend.eligible_scores,
                flat_reason=blend.flat_reason,
            )
        )

    preserve_proportions = any(s.blend.mode == "dollar_neutral" for s in spec.strategies)
    risk = apply_limits(netted, spec.risk, preserve_proportions=preserve_proportions)
    if risk.scale_factor is not None:
        multipliers = dict.fromkeys(netted, risk.scale_factor)
    else:
        multipliers = {
            ticker: risk.weights[ticker] / weight if weight != 0 else 1.0
            for ticker, weight in netted.items()
        }
    for record in strategy_records:
        record.final_contribution = {
            ticker: record.slice * weight * multipliers[ticker]
            for ticker, weight in record.weights.items()
        }
    validate_targets(spec, strategy_records, risk.weights)

    return DecisionRecord(
        fund=spec.name,
        as_of=as_of,
        spec=spec,
        universe=universe,
        marks=marks,
        skipped=skipped,
        strategies=strategy_records,
        target_weights=netted,
        clamps=risk.clamps,
        risk_scale_factor=risk.scale_factor,
        final_weights=risk.weights,
    )


def execute_decision(
    fund: Fund,
    original: DecisionRecord,
    session: str,
    broker: Broker,
    data_client: PriceClient,
    clock: Clock | None = None,
) -> CycleRecord:
    """Refresh views before sizing a complete rebalance at exact session prices."""
    clock = clock or clock_for(fund.spec, data_client)
    if session <= original.as_of or not clock.is_complete(session):
        raise ValueError(f"execution session {session} must follow {original.as_of} and be complete")
    if fund.spec != original.spec:
        raise ValueError("fund mandate changed after assessment; create a new assessment")
    cutoff = clock.previous(session)
    effective = (
        original
        if cutoff == original.as_of
        else assess_fund(fund, cutoff, data_client, original.universe, clock)
    )
    spec = effective.spec
    validate_targets(spec, effective.strategies, effective.final_weights)
    held = broker.positions()
    targets = {t: w for t, w in effective.final_weights.items() if w != 0}
    marks = clock.marks(list(set(held) | set(targets)), session).prices
    cash_before = broker.cash()
    equity_before = cash_before + sum(p.shares * marks[t] for t, p in held.items())
    if not isfinite(equity_before) or equity_before <= 0:
        raise ValueError(f"{spec.name}: equity on {session} must be finite and positive")
    orders = build_orders(targets, held, marks, equity_before)
    projected = {t: p.shares for t, p in held.items()}
    for order in orders:
        projected[order.ticker] = projected.get(order.ticker, 0) + (
            order.quantity if order.side == "buy" else -order.quantity
        )
    weights = {t: shares * marks[t] / equity_before for t, shares in projected.items()}
    for ticker, weight in weights.items():
        if not isfinite(weight) or abs(weight) > spec.risk.max_position_pct + WEIGHT_TOLERANCE:
            raise ValueError(f"{ticker}: projected position violates max_position_pct")
    if sum(abs(w) for w in weights.values()) > spec.risk.max_gross_exposure + WEIGHT_TOLERANCE:
        raise ValueError("projected portfolio violates max_gross_exposure")
    fills: list[Fill] = [broker.place_order(order) for order in orders]
    positions = {t: p.shares for t, p in broker.positions().items()}
    cash = broker.cash()
    fields = effective.model_dump(exclude={"as_of", "marks"})
    return CycleRecord(
        **fields,
        as_of=original.as_of,
        marks=marks,
        equity_before=equity_before,
        cash_before=cash_before,
        orders=orders,
        fills=fills,
        positions=positions,
        cash=cash,
        nav=cash + sum(shares * marks[t] for t, shares in positions.items()),
        original_assessment=original.model_copy(deep=True),
        refreshed_assessment=effective.model_copy(deep=True),
        execution_as_of=session,
        execution_policy=execution_policy(session),
    )


def mark_lookback_start(as_of: str) -> str:
    """The first date a mark for *as_of* may come from."""
    return (_date.fromisoformat(as_of) - timedelta(days=_MARK_LOOKBACK_DAYS)).isoformat()


def _mark_intraday_prices(
    tickers: list[str],
    as_of: str,
    clock: Clock,
) -> tuple[dict[str, float], list[TickerSkip]]:
    """Mark tickers at the intraday session cutoff, batching when all exist."""
    if not tickers:
        return {}, []
    try:
        return dict(clock.marks(tickers, as_of).prices), []
    except MissingPriceError:
        pass

    marks: dict[str, float] = {}
    skipped: list[TickerSkip] = []
    for ticker in tickers:
        try:
            marks[ticker] = clock.marks([ticker], as_of).prices[ticker]
        except MissingPriceError as exc:
            skipped.append(TickerSkip(ticker=ticker, reason=str(exc)))
    return marks, skipped


def _mark_prices(
    tickers: list[str],
    as_of: str,
    data_client: PriceClient,
) -> tuple[dict[str, float], list[TickerSkip]]:
    """Analytical lookback marks; names without data are excluded from assessment."""
    start = mark_lookback_start(as_of)
    marks: dict[str, float] = {}
    skipped: list[TickerSkip] = []

    for ticker in tickers:
        prices = data_client.get_prices(ticker, start, as_of)
        bars = [p for p in prices if start <= p.time[:10] <= as_of]
        if bars:
            marks[ticker] = max(bars, key=lambda p: p.time).close
            if not isfinite(marks[ticker]) or marks[ticker] <= 0:
                raise ValueError(
                    f"{ticker}: analytical close on {as_of} must be finite and positive"
                )
        else:
            skipped.append(
                TickerSkip(
                    ticker=ticker,
                    reason=f"no close within {_MARK_LOOKBACK_DAYS} days of {as_of}",
                )
            )

    return marks, skipped


# ---------------------------------------------------------------------------
# Session state and loop
# ---------------------------------------------------------------------------


class FundHalted(RuntimeError):
    """The fund's kill switch is set; nothing trades until it is cleared."""


class BookMismatch(RuntimeError):
    """The broker's book and the ledger's book disagree."""


class FundState(BaseModel):
    """What the fund carries between sessions."""
    model_config = ConfigDict(extra="forbid")

    positions: dict[str, int] = Field(default_factory=dict)
    cash: float
    last_session: str | None = None
    pending: DecisionRecord | None = None
    prev_hash: str | None = None
    halted: str | None = None

    @classmethod
    def initial(cls, capital: float) -> FundState:
        return cls(cash=capital)


class SessionRecord(BaseModel):
    """One session of the fund, fully serialized and hash-chained."""
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2] = 2
    fund: str
    session: str
    universe: list[str]
    nav: float
    cash: float
    positions: dict[str, int]
    marks: dict[str, float]
    benchmark: str
    benchmark_close: float
    rebalance: bool
    executed: CycleRecord | None = None
    decision: DecisionRecord | None = None
    prev_hash: str | None = None
    hash: str = ""
    code_version: str
    mandate_hash: str
    llm_model: str | None = None
    snapshot_times: dict[str, str] | None = None

    def compute_hash(self) -> str:
        exclude = {"hash"} | ({"snapshot_times"} if self.snapshot_times is None else set())
        payload = self.model_dump_json(exclude=exclude)
        return hashlib.sha256(payload.encode()).hexdigest()

    def price_at(self, ticker: str) -> float | None:
        """The best price this record has for *ticker* at its session."""
        if self.executed is not None and ticker in self.executed.marks:
            return self.executed.marks[ticker]
        if ticker in self.marks:
            return self.marks[ticker]
        if (
            self.decision is not None
            and not is_intraday(self.session)
            and ticker in self.decision.marks
        ):
            return self.decision.marks[ticker]
        return None


def advance(
    fund: Fund,
    state: FundState,
    session: str,
    broker: Broker,
    data_client: PriceClient,
    universe: list[str],
    clock: Clock | None = None,
) -> SessionRecord:
    """Advance *fund* through one completed *session*."""
    spec = fund.spec
    clock = clock or clock_for(spec, data_client)
    if state.halted is not None:
        raise FundHalted(f"{spec.name} is halted: {state.halted}")
    if state.last_session is not None and session <= state.last_session:
        raise ValueError(
            f"{spec.name}: session {session} is not after the last recorded "
            f"session {state.last_session}"
        )
    if not clock.is_complete(session):
        raise ValueError(f"{spec.name}: session {session} is not complete yet")
    universe = normalize_universe(universe)
    reconcile(state, broker, spec.name)

    executed: CycleRecord | None = None
    if state.pending is not None:
        executed = execute_decision(fund, state.pending, session, broker, data_client, clock)

    held = broker.positions()
    marked = clock.marks([*held, spec.benchmark], session)
    marks = {t: marked.prices[t] for t in sorted(held)}
    cash = broker.cash()
    positions = {t: p.shares for t, p in sorted(held.items())}
    nav = cash + sum(shares * marks[t] for t, shares in positions.items())

    rebalance = is_rebalance_session(session, state.last_session, spec.rebalance)
    decision = assess_fund(fund, session, data_client, universe, clock) if rebalance else None

    record = SessionRecord(
        fund=spec.name,
        session=session,
        universe=universe,
        nav=nav,
        cash=cash,
        positions=positions,
        marks=marks,
        benchmark=spec.benchmark,
        benchmark_close=marked.prices[spec.benchmark],
        rebalance=rebalance,
        executed=executed,
        decision=decision,
        prev_hash=state.prev_hash,
        code_version=code_version(),
        mandate_hash=mandate_hash(spec),
        llm_model=None,
        snapshot_times=marked.times,
    )
    record.hash = record.compute_hash()
    return record


def next_state(state: FundState, record: SessionRecord) -> FundState:
    """The state after *record*. Pure; the ledger replays with it."""
    return FundState(
        positions=dict(record.positions),
        cash=record.cash,
        last_session=record.session,
        pending=record.decision,
        prev_hash=record.hash,
        halted=state.halted,
    )


def reconcile(state: FundState, broker: Broker, name: str) -> None:
    """Raise BookMismatch unless the broker holds exactly what the state says."""
    held = {t: p.shares for t, p in broker.positions().items() if p.shares != 0}
    expected = {t: s for t, s in state.positions.items() if s != 0}
    problems: list[str] = []
    for ticker in sorted(set(held) | set(expected)):
        if held.get(ticker, 0) != expected.get(ticker, 0):
            problems.append(
                f"{ticker}: broker {held.get(ticker, 0):+d} vs ledger {expected.get(ticker, 0):+d}"
            )
    if not isclose(broker.cash(), state.cash, rel_tol=0, abs_tol=_CASH_TOLERANCE):
        problems.append(f"cash: broker {broker.cash():,.2f} vs ledger {state.cash:,.2f}")
    if problems:
        raise BookMismatch(f"{name}: broker and ledger disagree — " + "; ".join(problems))


def is_rebalance_session(session: str, last_session: str | None, cadence: str) -> bool:
    """First session of each period; the fund's first session always rebalances."""
    if cadence not in ("minute", "daily", "weekly", "monthly"):
        raise ValueError(f"unknown rebalance cadence {cadence!r}")
    if cadence in ("minute", "daily") or last_session is None:
        return True
    return _period(session, cadence) != _period(last_session, cadence)


def _period(day: str, cadence: str) -> tuple[int, int]:
    d = _date.fromisoformat(day[:10])
    if cadence == "weekly":
        iso = d.isocalendar()
        return (iso[0], iso[1])
    return (d.year, d.month)


def mandate_hash(spec: FundSpec) -> str:
    return hashlib.sha256(spec.model_dump_json().encode()).hexdigest()


@lru_cache(maxsize=1)
def code_version() -> str:
    """Package version, plus the git commit when running from a checkout."""
    try:
        version = _version("arf")
    except PackageNotFoundError:
        version = "dev"
    root = Path(__file__).resolve().parents[2]
    try:
        sha = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        sha = ""
    return f"{version}+{sha}" if sha else version
