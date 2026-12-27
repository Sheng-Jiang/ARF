"""AI CIO replay engine.

The cockpit does not invent a portfolio: it replays the ARF mandate over the
US leg with the native `arf.fund` engine, then reads the last
`SessionRecord` to build the book, the pending orders and the scorecard.

This module is deliberately Streamlit-free so it can be unit-tested and run
from a notebook. Data loading lives in `webapp.data` for the webapp and in
`arf.storage` for the batch job.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from math import isfinite
from pathlib import Path
from typing import Any

import pandas as pd

from arf.fetchers.fx import (
    DEFAULT_CHF,
    DEFAULT_CNY,
    DEFAULT_DKK,
    DEFAULT_EUR,
    DEFAULT_GBP,
    DEFAULT_HKD,
)
from arf.fund import (
    ALPHA_MODEL_REGISTRY,
    Fund,
    FundBacktestResult,
    Price,
    PriceSnapshot,
    Scorecard,
    backtest_fund,
    load_spec,
    score,
)

logger = logging.getLogger(__name__)

LAYER_LABELS = {
    "L1": "L1 能源与算力中心",
    "L2": "L2 芯片与硬件系统",
    "L3": "L3 网络与光互联",
    "L4": "L4 云计算与基础模型",
    "L5": "L5 行业 AI 软件应用",
}

LAYER_LABELS_EN = {
    "L1": "L1 Energy & Power",
    "L2": "L2 Compute Chips & Hardware",
    "L3": "L3 Networking & Optical Interconnects",
    "L4": "L4 Cloud & Foundation Models",
    "L5": "L5 Enterprise AI Applications",
}


_DEFAULT_FX_PER_USD: dict[str, float] = {
    "USD": 1.0,
    "CNY": DEFAULT_CNY,
    "HKD": DEFAULT_HKD,
    "EUR": DEFAULT_EUR,
    "CHF": DEFAULT_CHF,
    "DKK": DEFAULT_DKK,
    "GBP": DEFAULT_GBP,
}

_CURRENCY_SYMBOLS: dict[str, str] = {
    "USD": "$",
    "CNY": "¥",
    "HKD": "HK$",
    "EUR": "€",
    "CHF": "CHF ",
    "GBP": "£",
}


def default_mandate_path() -> Path:
    """The ARF US L/S benchmark mandate shipped with this repository/image."""
    return Path(__file__).resolve().parents[1] / "config" / "arf-mandate.yaml"


def cn_hk_mandate_path() -> Path:
    """The China A+HK ¥100K long-only operational mandate."""
    return Path(__file__).resolve().parents[1] / "config" / "mandate_cn_hk.yaml"


def us_mandate_path() -> Path:
    """The US $10K long-only operational mandate."""
    return Path(__file__).resolve().parents[1] / "config" / "mandate_us.yaml"


def _ticker_trading_currency(ticker: str) -> str:
    t = ticker.strip().upper()
    if t.endswith((".SZ", ".SH")):
        return "CNY"
    if t.endswith(".HK"):
        return "HKD"
    return "USD"


def normalize_prices_to_currency(
    prices: dict[str, pd.DataFrame],
    *,
    target_currency: str = "USD",
    fx_rates: dict[str, float] | None = None,
    align_dates: list[date] | None = None,
    max_ffill_days: int = 3,
) -> dict[str, pd.DataFrame]:
    """Scale OHLC price frames into *target_currency* and optionally align holiday gaps.

    When *align_dates* is provided (e.g. benchmark trading sessions), each frame is
    forward-filled strictly from prior closes (``<= session``, zero look-ahead) up to
    *max_ffill_days* consecutive sessions so short cross-exchange holidays (e.g. HK
    closed on Dec 25 while SSE is open) bridge cleanly without fabricating flat prices
    for longer suspensions (停牌), delistings, or failed fetches.
    """
    if max_ffill_days < 0:
        raise ValueError("max_ffill_days must be >= 0")

    rates = dict(_DEFAULT_FX_PER_USD)
    if fx_rates:
        for ccy, rate in fx_rates.items():
            if rate and rate > 0:
                rates[str(ccy).strip().upper()] = float(rate)

    target = target_currency.strip().upper()
    target_rate = rates.get(target, 1.0)
    align_sorted = sorted({pd.Timestamp(d).date() for d in align_dates}) if align_dates else None

    out: dict[str, pd.DataFrame] = {}
    for ticker, frame in prices.items():
        if frame is None or frame.empty:
            continue
        df = frame.copy()
        df["date"] = pd.to_datetime(df["date"]).dt.date
        df = df.drop_duplicates(subset=["date"], keep="last").sort_values("date")

        src_ccy = _ticker_trading_currency(ticker)
        src_rate = rates.get(src_ccy, 1.0)
        factor = (target_rate / src_rate) if (src_ccy != target and src_rate > 0) else 1.0
        if factor != 1.0:
            for col in ("open", "high", "low", "close"):
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce") * factor

        if align_sorted:
            first_dt = df["date"].min()
            valid_dates = [d for d in align_sorted if d >= first_dt]
            if valid_dates:
                df = df.set_index("date").reindex(sorted(set(df["date"]).union(valid_dates)))
                # Strictly forward-fill from prior trading days only, bounded to
                # short cross-exchange holidays (zero look-ahead; longer gaps stay missing).
                if "close" in df.columns and max_ffill_days > 0:
                    df["close"] = df["close"].ffill(limit=max_ffill_days)
                for col in ("open", "high", "low"):
                    if col in df.columns:
                        if max_ffill_days > 0:
                            df[col] = df[col].ffill(limit=max_ffill_days)
                        if "close" in df.columns:
                            df[col] = df[col].fillna(df["close"])
                if "volume" in df.columns:
                    df["volume"] = df["volume"].fillna(0)
                df["ticker"] = ticker
                df = df.loc[df.index.isin(valid_dates)]
                if "close" in df.columns:
                    df = df.dropna(subset=["close"])
                df = df.reset_index().rename(columns={"index": "date"})

        out[ticker] = df.reset_index(drop=True)
    return out


class PreloadedDataClient:
    """A `PriceClient` that serves prices already read from ARF's DuckDB.

    The webapp cannot open its own read-only DuckDB connection while it holds
    the shared read-write one, and a replay asks for a rolling window on every
    session. Preloading the frames once and slicing them in memory avoids both
    problems. It satisfies `arf.fund.PriceClient` (`get_prices` and
    `get_snapshot`).
    """

    def __init__(self, prices: dict[str, pd.DataFrame]) -> None:
        self._frames = {ticker.strip().upper(): frame for ticker, frame in prices.items()}
        self._bars: dict[str, list[Price]] = {}

    def _all_bars(self, ticker: str) -> list[Price]:
        ticker = ticker.strip().upper()
        if ticker not in self._bars:
            frame = self._frames.get(ticker)
            self._bars[ticker] = self._to_prices(frame) if frame is not None else []
        return self._bars[ticker]

    @staticmethod
    def _to_prices(frame: pd.DataFrame) -> list[Price]:
        bars: list[Price] = []
        for row in frame.itertuples(index=False):
            close = row.close
            if close is None or pd.isna(close) or close <= 0:
                continue
            bars.append(
                Price(
                    time=f"{pd.Timestamp(row.date):%Y-%m-%d}T20:00:00Z",
                    open=float(row.open) if pd.notna(row.open) else float(close),
                    high=float(row.high) if pd.notna(row.high) else float(close),
                    low=float(row.low) if pd.notna(row.low) else float(close),
                    close=float(close),
                    volume=int(row.volume) if pd.notna(row.volume) else 0,
                )
            )
        return bars

    def get_prices(
        self,
        ticker: str,
        start_date: str,
        end_date: str,
        interval: str = "day",
        interval_multiplier: int = 1,
        **kwargs: Any,
    ) -> list[Price]:
        if interval != "day":
            return []
        start = start_date[:10]
        end = end_date[:10]
        return [bar for bar in self._all_bars(ticker) if start <= bar.time[:10] <= end]

    def get_snapshot(self, ticker: str) -> PriceSnapshot | None:
        bars = self._all_bars(ticker)
        if not bars:
            return None
        last = bars[-1]
        return PriceSnapshot(ticker=ticker.strip().upper(), price=last.close, time=last.time)


@dataclass
class CockpitState:
    """Everything the page renders, derived from one replay."""

    kpis: dict[str, float | int | str | None]
    positions: pd.DataFrame
    layer_exposure: pd.DataFrame
    staged_orders: pd.DataFrame
    clamps: pd.DataFrame
    pod_weights: pd.DataFrame
    nav_curve: pd.DataFrame
    scorecard: Scorecard | None
    last_session: str
    order_note: str = ""
    notes: list[str] = field(default_factory=list)


def filter_complete_replay_universe(
    universe: Sequence[str],
    prices: dict[str, pd.DataFrame],
    required_dates: Sequence[date],
) -> tuple[list[str], list[str]]:
    """Keep only tickers that have a finite positive close on every date in *required_dates*.

    Returns ``(kept_tickers, dropped_tickers)`` preserving input order and deduplicating
    tickers in uppercase. When *required_dates* is empty, all unique tickers are kept.
    """
    unique_universe = list(
        dict.fromkeys(str(t).strip().upper() for t in universe if str(t).strip())
    )
    req_set = {pd.Timestamp(d).date() for d in required_dates}
    if not req_set:
        return unique_universe, []

    frames_by_ticker = {
        str(k).strip().upper(): df for k, df in prices.items() if df is not None and not df.empty
    }
    kept: list[str] = []
    dropped: list[str] = []
    for ticker in unique_universe:
        frame = frames_by_ticker.get(ticker)
        if frame is None or "date" not in frame.columns or "close" not in frame.columns:
            dropped.append(ticker)
            continue
        valid_dates: set[date] = set()
        for raw_d, raw_c in zip(frame["date"], frame["close"], strict=False):
            if pd.isna(raw_d) or pd.isna(raw_c):
                continue
            try:
                close_val = float(raw_c)
            except (TypeError, ValueError):
                continue
            if isfinite(close_val) and close_val > 0:
                valid_dates.add(pd.Timestamp(raw_d).date())
        if req_set.issubset(valid_dates):
            kept.append(ticker)
        else:
            dropped.append(ticker)
    return kept, dropped


def run_replay(
    *,
    snapshots_df: pd.DataFrame,
    prices: dict[str, pd.DataFrame],
    mandate_path: str | Path,
    universe: list[str] | tuple[str, ...],
    start: str,
    end: str,
    forecasts_df: pd.DataFrame | None = None,
) -> FundBacktestResult:
    """Replay the mandate over *universe* using preloaded ARF inputs."""

    spec = load_spec(Path(mandate_path))
    models: dict[str, list[Any]] = {}
    for strategy in spec.strategies:
        staff: list[Any] = []
        for model_spec in strategy.models:
            cls = ALPHA_MODEL_REGISTRY[model_spec.name]
            params = dict(model_spec.params)
            if model_spec.name == "arf":
                params["snapshots_df"] = snapshots_df
            elif model_spec.name == "arf_forecast" and forecasts_df is not None:
                params["forecasts_df"] = forecasts_df
            staff.append(cls(**params))
        models[strategy.name] = staff

    active_universe = list(universe)
    prices_upper = {str(k).strip().upper(): v for k, v in prices.items()}
    bench_df = prices_upper.get(spec.benchmark.strip().upper())
    if bench_df is not None and not bench_df.empty and "date" in bench_df.columns:
        start_d = date.fromisoformat(start)
        end_d = date.fromisoformat(end)
        req_dates = sorted(
            {
                pd.Timestamp(d).date()
                for d in bench_df["date"].dropna()
                if start_d <= pd.Timestamp(d).date() <= end_d
            }
        )
        if req_dates:
            active_universe, dropped = filter_complete_replay_universe(
                universe, prices, req_dates
            )
            if dropped:
                logger.warning(
                    "run_replay(%s): excluded %d ticker(s) with incomplete bar coverage over %s..%s: %s",
                    spec.name,
                    len(dropped),
                    start,
                    end,
                    ", ".join(dropped),
                )

    fund = Fund(spec, models=models)
    client = PreloadedDataClient(prices)
    return backtest_fund(fund, start, end, client, active_universe)


def replay_window(as_of: date, days: int = 120) -> tuple[str, str]:
    """A replay window ending at *as_of*, long enough for several rebalances."""
    return (as_of - timedelta(days=days)).isoformat(), as_of.isoformat()


def build_cockpit(
    result: FundBacktestResult,
    *,
    snapshot_df: pd.DataFrame,
    spec_path: str | Path,
    lang: str = "zh",
    currency: str = "USD",
) -> CockpitState:
    """Turn a completed replay into the cockpit's tables and KPI values."""
    is_en = lang == "en"
    base_ccy = currency.strip().upper()
    ccy_sym = _CURRENCY_SYMBOLS.get(base_ccy, f"{base_ccy} ")
    layer_labels = LAYER_LABELS_EN if is_en else LAYER_LABELS
    col_ticker = "Ticker" if is_en else "代码"
    col_company = "Company" if is_en else "公司"
    col_side = "Side" if is_en else "方向"
    col_layer = "Layer" if is_en else "层级"
    col_shares = "Shares" if is_en else "持股数"
    col_close = "Close" if is_en else "收盘价"
    col_mkt_val = f"Market Value ({ccy_sym.strip()})" if is_en else f"持仓市值 ({ccy_sym.strip()})"
    col_weight = "Portfolio Weight" if is_en else "组合权重"
    col_cap = "Single-Name Cap (20%)" if is_en else "单票上限 (20%)"

    col_action = "Side" if is_en else "操作"
    col_qty = "Quantity" if is_en else "数量"
    col_fill_px = "Est. Fill Price" if is_en else "预估成交价"
    col_notional = f"Notional ({ccy_sym.strip()})" if is_en else f"金额 ({ccy_sym.strip()})"
    col_target_w = "Target Weight" if is_en else "目标权重"

    spec = load_spec(Path(spec_path))
    last = result.records[-1]
    snapshot = snapshot_df.set_index("ticker", drop=False) if not snapshot_df.empty else None

    positions_rows: list[dict[str, Any]] = []
    layer_values: dict[str, float] = {}
    for ticker, shares in last.positions.items():
        if not shares:
            continue
        mark = last.marks.get(ticker) or last.price_at(ticker) or 0.0
        value = shares * mark
        meta = snapshot.loc[ticker] if snapshot is not None and ticker in snapshot.index else None
        layer = str(meta["layer"]) if meta is not None else "—"
        weight = value / last.nav if last.nav else 0.0
        if abs(weight) > spec.risk.max_position_pct:
            cap_status = "⚠️ Breach" if is_en else "⚠️ 超限"
        else:
            cap_status = "✅ Within Limit" if is_en else "✅ 达标"
        positions_rows.append({
            col_ticker: ticker,
            col_company: meta["name"] if meta is not None else ticker,
            col_side: "LONG" if shares > 0 else "SHORT",
            col_layer: layer,
            col_shares: int(shares),
            col_close: round(float(mark), 2),
            col_mkt_val: round(float(value), 0),
            col_weight: weight,
            col_cap: cap_status,
        })
        layer_values[layer] = layer_values.get(layer, 0.0) + value

    layer_rows = [
        {"Layer": layer_labels.get(layer, layer), "Exposure": layer_values.get(layer, 0.0)}
        for layer in sorted(layer_labels)
    ]

    decision = last.decision
    last_cycle = next(
        (record.executed for record in reversed(result.records) if record.executed is not None),
        None,
    )
    order_rows: list[dict[str, Any]] = []
    order_note = ""
    if decision is not None:
        # A decision made at the last close: derive the shares it would trade.
        for ticker, weight in decision.final_weights.items():
            mark = decision.marks.get(ticker) or last.marks.get(ticker)
            if not mark:
                continue
            target = int(weight * last.nav / mark)
            delta = target - last.positions.get(ticker, 0)
            if delta == 0:
                continue
            order_rows.append({
                col_ticker: ticker,
                col_action: "BUY" if delta > 0 else "SELL",
                col_qty: abs(int(delta)),
                col_fill_px: round(float(mark), 2),
                col_notional: round(abs(delta) * float(mark), 0),
                col_target_w: weight,
            })
        prefix = "Pending decision" if is_en else "待执行决策"
        order_note = f"{prefix} · {decision.as_of}"
    elif last_cycle is not None:
        # The replay window ended between rebalances: show what was last done.
        for order in last_cycle.orders:
            order_rows.append({
                col_ticker: order.ticker,
                col_action: order.side.upper(),
                col_qty: order.quantity,
                col_fill_px: round(float(order.price), 2),
                col_notional: round(order.quantity * float(order.price), 0),
                col_target_w: last_cycle.final_weights.get(order.ticker),
            })
        prefix = "Last executed rebalance" if is_en else "最近一次已执行调仓"
        order_note = f"{prefix} · {last_cycle.as_of}"

    clamp_source = decision.clamps if decision is not None else (
        last_cycle.clamps if last_cycle is not None else []
    )
    clamp_rows = [
        {
            "Ticker": clamp.ticker or "FUND",
            "Limit": clamp.limit,
            "Before": clamp.before,
            "After": clamp.after,
            "Status": "Clamped" if clamp.before != clamp.after else "Passed",
        }
        for clamp in clamp_source
    ]

    net = sum(shares * (last.marks.get(t, 0.0) or 0.0) for t, shares in last.positions.items())
    gross = sum(
        abs(shares * (last.marks.get(t, 0.0) or 0.0))
        for t, shares in last.positions.items()
    )
    metrics = result.metrics
    kpis: dict[str, Any] = {
        "currency": base_ccy,
        "currency_symbol": ccy_sym,
        "nav": float(last.nav),
        "total_return": float(metrics.total_return_pct),
        "cash": float(last.cash),
        "cash_pct": float(last.cash / last.nav) if last.nav else None,
        "net_exposure": float(net / last.nav) if last.nav else None,
        "gross_exposure": float(gross / last.nav) if last.nav else None,
        "excess_return": float(metrics.excess_return_pct),
        "benchmark_return": float(metrics.benchmark_return_pct),
        "sharpe": float(metrics.sharpe_ratio),
        "max_drawdown": float(metrics.max_drawdown_pct),
        "n_cycles": int(metrics.n_cycles),
        "n_orders": int(metrics.n_orders),
    }

    nav_curve = pd.DataFrame({
        "Date": pd.to_datetime(result.dates),
        "ARF Fund NAV": result.nav,
        "SPY Benchmark": result.benchmark_nav,
    })

    pod_weights = pd.DataFrame([
        {
            "Pod": strategy.display_name or strategy.name,
            "Weight": strategy.weight,
            "Models": ", ".join(model.name for model in strategy.models),
        }
        for strategy in spec.strategies
    ])

    notes: list[str] = []
    if decision is None:
        notes.append(
            "The replay window ended between rebalances; the order table shows the last executed rebalance."
            if is_en
            else "回放窗口在两次调仓之间结束；订单表显示最近一次已执行调仓。"
        )

    try:
        scorecard = score(result.records)
    except ValueError as exc:
        scorecard = None
        notes.append(f"Scorecard unavailable: {exc}" if is_en else f"计分卡不可用：{exc}")

    return CockpitState(
        kpis=kpis,
        positions=pd.DataFrame(positions_rows),
        layer_exposure=pd.DataFrame(layer_rows),
        staged_orders=pd.DataFrame(order_rows),
        clamps=pd.DataFrame(clamp_rows),
        pod_weights=pod_weights,
        nav_curve=nav_curve,
        scorecard=scorecard,
        last_session=last.session,
        order_note=order_note,
        notes=notes,
    )


def fetch_benchmark(ticker: str, start: date, end: date) -> pd.DataFrame:
    """Benchmark bars for the replay; ARF's yfinance fetcher has retries."""
    from arf.fetchers.prices import fetch_daily_prices_any

    return fetch_daily_prices_any(ticker, start.isoformat(), end.isoformat())
