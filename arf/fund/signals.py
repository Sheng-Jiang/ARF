"""Alpha model interfaces, ARF quant models, and static model registry.

Carved out from `hedge_fund/signals/{base,arf,arf_forecast,__init__}.py` at
commit `0b0f366`. Contains only pure-quant ARF models (zero LLM personas,
zero `langchain*` imports).
"""

from __future__ import annotations

import logging
import os
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import ClassVar, Literal, TypeAlias, cast

import duckdb
import numpy as np
import pandas as pd

from arf.fund.clock import bar_time, is_intraday, session_date
from arf.fund.models import PriceClient, Signal

logger = logging.getLogger(__name__)


def _filter_timestamp_cutoff(
    df: pd.DataFrame,
    col: str,
    date: str,
    as_of: pd.Timestamp,
    *,
    intraday: bool,
) -> pd.DataFrame:
    """Filter naive-UTC audit timestamps against a daily EOD or NY bar cutoff."""
    if col not in df.columns:
        return df
    ts = pd.to_datetime(df[col], errors="coerce")
    if ts.dt.tz is not None:
        ts = ts.dt.tz_convert("UTC").dt.tz_localize(None)
    if intraday:
        cutoff = pd.Timestamp(bar_time(date)).tz_convert("UTC").tz_localize(None)
    else:
        cutoff = as_of + pd.Timedelta(days=1)
    return df[ts.isna() | (ts <= cutoff)]


def _version_sort_key(value: object) -> tuple[int, ...]:
    """Natural numeric tuple key for version strings (e.g. 'v10.0' > 'v2.0')."""
    if pd.isna(value):
        return ()
    return tuple(int(part) for part in re.findall(r"\d+", str(value)))

# Default location for the ARF DuckDB database. Override with ARF_DB_PATH so
# the models work outside one developer's machine and inside the webapp image.
DEFAULT_ARF_DB_PATH = Path(os.getenv("ARF_DB_PATH", "data/arf.db"))

InvestmentApproach: TypeAlias = Literal["long_only", "long_short"]


class AlphaModel(ABC):
    """Abstract base for all alpha models. Forms a view, returns a Signal."""

    investment_approach: ClassVar[InvestmentApproach]

    @property
    @abstractmethod
    def name(self) -> str:
        """Model identifier (e.g. 'arf', 'arf_forecast')."""
        ...

    @abstractmethod
    def predict(
        self,
        ticker: str,
        date: str,
        data_client: PriceClient,
    ) -> Signal:
        """Form a point-in-time view on *ticker* as of *date*.

        Use only information available on or before *date*. Return conviction
        in [-1, +1]; zero is neutral. Set metadata["abstained"] to True when
        the model cannot form a view.
        """
        ...


class QuantModel(AlphaModel):
    """Base for pure-math alpha models (no LLM)."""

    @staticmethod
    def _safe_float(value: object, default: float = 0.0) -> float:
        """Convert to float, returning *default* for NaN / None / errors."""
        if value is None:
            return default
        try:
            f = float(value)
            return default if (np.isnan(f) or np.isinf(f)) else f
        except (ValueError, TypeError):
            return default

    @staticmethod
    def _percentile_rank(value: float, values: list[float]) -> float:
        """Return the percentile rank (0-100) of *value* within *values*."""
        if not values:
            return 50.0
        below = sum(1 for v in values if v < value)
        return (below / len(values)) * 100.0

    @staticmethod
    def _normalize_to_signal(raw: float, low: float = -1.0, high: float = 1.0) -> float:
        """Clamp *raw* into [low, high]."""
        return max(low, min(high, raw))

    @staticmethod
    def _sigmoid(x: float, scale: float = 5.0) -> float:
        """Map an unbounded value into (-1, +1) via scaled tanh."""
        return float(np.tanh(x * scale))

    @staticmethod
    def _compute_rsi(prices: pd.Series, period: int = 14) -> float:
        """Compute the latest RSI value for a price series."""
        delta = prices.diff()
        gain = delta.where(delta > 0, 0.0).rolling(window=period).mean()
        loss = (-delta.where(delta < 0, 0.0)).rolling(window=period).mean()
        rs = gain / loss
        rsi = 100.0 - (100.0 / (1.0 + rs))
        latest = rsi.iloc[-1]
        if pd.isna(latest):
            return 50.0
        return float(latest)


class ARFModel(QuantModel):
    """Alpha model powered by the AI Relevance Factor (ARF) framework.

    Evaluates AI ecosystem stocks across:
    - E-score: 5-layer AI stack exposure
    - V-score: Multi-factor valuation stretch (Reverse-DCF, PEG, EV/S 5yr pct, ROE)
    - Froth Flag: D1 valuation bubble with ROE < Cost of Equity and P/S > 25
    - Implied Growth Gap: Reverse-DCF implied growth vs. consensus CAGR

    Conviction formulation:
    - Froth Flag -> Hard -1.0 short conviction (maximum bubble hazard).
    - Fundamental L/S Tilt -> (E_score - V_score) / 100 clamped into [-1.0, +1.0],
      boosted for high-ROE compounders and penalised for cash-burning multiples.
    """

    investment_approach = "long_short"

    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        snapshots_df: pd.DataFrame | None = None,
        froth_conviction: float = -1.0,
        quality_roe_threshold: float = 0.20,
        quality_bonus: float = 0.15,
        speculative_penalty: float = 0.20,
    ) -> None:
        self._froth_conviction = froth_conviction
        self._quality_roe_threshold = quality_roe_threshold
        self._quality_bonus = quality_bonus
        self._speculative_penalty = speculative_penalty

        if snapshots_df is not None:
            self._df = snapshots_df.copy()
        else:
            path = Path(db_path) if db_path is not None else DEFAULT_ARF_DB_PATH
            self._df = self._load_from_db(path)

        if not self._df.empty:
            self._df["as_of_date"] = pd.to_datetime(self._df["as_of_date"])

    @property
    def name(self) -> str:
        return "arf"

    def predict(self, ticker: str, date: str, data_client: PriceClient) -> Signal:
        """Form a point-in-time view on *ticker* as of *date* using ARF metrics."""
        if self._df.empty:
            return self._abstain(ticker, date, "No ARF snapshot data loaded")

        ticker_clean = ticker.strip().upper()
        as_of = pd.to_datetime(date)
        intraday = is_intraday(date)

        # Strict point-in-time: for daily dates allow same-day snapshots and
        # revisions fetched through end of day; for intraday bars only allow
        # strictly prior-day snapshots and revisions fetched by the bar time.
        if intraday:
            cutoff_day = pd.Timestamp(session_date(date))
            visible = self._df[self._df["as_of_date"] < cutoff_day]
        else:
            visible = self._df[self._df["as_of_date"] <= as_of]
        visible = _filter_timestamp_cutoff(
            visible, "fetched_at", date, as_of, intraday=intraday
        )
        matches = visible[visible["ticker"] == ticker_clean]
        sort_cols = ["as_of_date"] + (["revision"] if "revision" in matches.columns else [])
        matches = matches.sort_values(sort_cols, ascending=False)

        if matches.empty:
            return self._abstain(
                ticker,
                date,
                f"{ticker_clean} not found in ARF universe on or before {date}",
            )

        row = matches.iloc[0]
        snapshot_date = row["as_of_date"].strftime("%Y-%m-%d")

        arf_score = self._safe_float(row.get("arf"), 50.0)
        decile = int(self._safe_float(row.get("decile"), 5))
        e_score = self._safe_float(row.get("e_score"), 50.0)
        v_score = self._safe_float(row.get("v_score"), 50.0)
        froth_flag = self._safe_bool(row.get("froth_flag", False))
        roe = self._safe_float(row.get("roe"), 0.0)
        ps_ratio = self._safe_float(row.get("ps_ratio"), 0.0)
        growth_gap = row.get("implied_growth_gap")
        growth_gap_val = self._safe_float(growth_gap, 0.0) if pd.notna(growth_gap) else None

        if froth_flag:
            value = self._froth_conviction
            reasoning = (
                f"ARF Froth Warning: D{decile} valuation bubble (V={v_score:.0f}, P/S={ps_ratio:.1f}) "
                f"with ROE={roe:.1%} below Cost of Equity. High multiple contraction risk."
            )
        else:
            raw_conviction = (e_score - v_score) / 100.0
            if roe >= self._quality_roe_threshold and e_score >= 50.0 and v_score <= 50.0:
                raw_conviction += self._quality_bonus
            elif roe < 0.0 and v_score >= 70.0:
                raw_conviction -= self._speculative_penalty

            value = self._normalize_to_signal(raw_conviction)

            bias = "Bullish" if value > 0.15 else ("Bearish" if value < -0.15 else "Neutral")
            gap_str = f", Growth Gap={growth_gap_val:+.1%}" if growth_gap_val is not None else ""
            reasoning = (
                f"ARF {bias} (D{decile}, Score={arf_score:.1f}): Exposure E={e_score:.0f}, "
                f"Stretch V={v_score:.0f}, ROE={roe:.1%}{gap_str} (as of {snapshot_date})."
            )

        components = {
            "arf": round(arf_score, 2),
            "decile": float(decile),
            "e_score": round(e_score, 2),
            "v_score": round(v_score, 2),
            "froth_flag": 1.0 if froth_flag else 0.0,
            "roe": round(roe, 4),
        }
        if growth_gap_val is not None:
            components["implied_growth_gap"] = round(growth_gap_val, 4)

        return Signal(
            model_name=self.name,
            ticker=ticker_clean,
            date=date,
            value=round(value, 2),
            reasoning=reasoning,
            components=components,
            metadata={
                "snapshot_date": snapshot_date,
                "leg": str(row.get("leg", "")),
                "froth_flag": froth_flag,
            },
        )

    def _abstain(self, ticker: str, date: str, reason: str) -> Signal:
        return Signal(
            model_name=self.name,
            ticker=ticker.strip().upper(),
            date=date,
            value=0.0,
            reasoning=reason,
            metadata={"abstained": True},
        )

    @staticmethod
    def _safe_bool(value: object, default: bool = False) -> bool:
        """Parse a SQL/Pandas boolean without treating NaN as True."""
        if value is None or value is pd.NA:
            return default
        try:
            if pd.isna(value):
                return default
        except (TypeError, ValueError):
            pass
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "t", "yes"}
        return bool(value)

    @staticmethod
    def _load_from_db(path: Path) -> pd.DataFrame:
        """Load the ARF snapshot history from DuckDB, read-only."""
        if not path.exists():
            logger.warning("ARF DuckDB file not found at %s", path)
            return pd.DataFrame()
        cols = [
            "ticker",
            "as_of_date",
            "leg",
            "arf",
            "decile",
            "froth_flag",
            "e_score",
            "v_score",
            "implied_growth_gap",
            "roe",
            "ps_ratio",
        ]
        try:
            con = duckdb.connect(str(path), read_only=True)
            try:
                query = f"SELECT {', '.join(cols)}, revision, fetched_at FROM snapshot_revisions"
                return con.execute(query).df()
            except duckdb.Error:
                query = f"SELECT {', '.join(cols)} FROM snapshots"
                return con.execute(query).df()
            finally:
                con.close()
        except Exception as exc:
            logger.error("Failed to load snapshots from %s: %s", path, exc)
            return pd.DataFrame()


class ARFForecastModel(QuantModel):
    """Alpha model powered by the 4-layer predictive forecasting engine.

    Forms point-in-time forward investment views based on:
    - Layer 1: Supply-Chain Demand Pull & Expected Beat Margin
    - Layer 2: Revision Velocity (14d/30d analyst momentum & EPS surprise prob)
    - Layer 3: Multi-Stage DCF Forward Fair-Value Fan (P10, P50, P90)
    - Layer 4: CYQ Microstructure Regime Breakout Probability
    """

    investment_approach = "long_short"

    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        forecasts_df: pd.DataFrame | None = None,
        target_horizon_days: int = 90,
        model_version: str | None = None,
    ) -> None:
        self._target_horizon_days = target_horizon_days
        self._model_version = model_version

        if forecasts_df is not None:
            self._df = forecasts_df.copy()
        else:
            path = Path(db_path) if db_path is not None else DEFAULT_ARF_DB_PATH
            self._df = self._load_from_db(path)

        if not self._df.empty:
            self._df["as_of_date"] = pd.to_datetime(self._df["as_of_date"])
            if "created_at" in self._df.columns:
                self._df["created_at"] = pd.to_datetime(self._df["created_at"], errors="coerce")

    @property
    def name(self) -> str:
        return "arf_forecast"

    def predict(self, ticker: str, date: str, data_client: PriceClient) -> Signal:
        """Form a point-in-time view on *ticker* as of *date* using the 4-layer forecast."""
        if self._df.empty:
            return self._abstain(ticker, date, "No ARF forecast data loaded")

        ticker_clean = ticker.strip().upper()
        as_of = pd.to_datetime(date)
        intraday = is_intraday(date)

        if intraday:
            cutoff_day = pd.Timestamp(session_date(date))
            visible = self._df[self._df["as_of_date"] < cutoff_day]
        else:
            visible = self._df[self._df["as_of_date"] <= as_of]
        visible = _filter_timestamp_cutoff(
            visible, "created_at", date, as_of, intraday=intraday
        )
        matches = visible[visible["ticker"] == ticker_clean]
        if "horizon_days" in matches.columns:
            matches = matches[matches["horizon_days"] == self._target_horizon_days]
        if self._model_version is not None and "model_version" in matches.columns:
            matches = matches[matches["model_version"] == self._model_version]
        if matches.empty:
            return self._abstain(
                ticker,
                date,
                f"{ticker_clean} has no ARF forecast on or before {date}",
            )

        sort_cols = ["as_of_date"]
        if "created_at" in matches.columns:
            sort_cols.append("created_at")
        if "model_version" in matches.columns:
            matches = matches.assign(_version_key=matches["model_version"].map(_version_sort_key))
            sort_cols.append("_version_key")
        if "revision" in matches.columns:
            sort_cols.append("revision")
        matches = matches.sort_values(sort_cols, ascending=False, na_position="last")
        row = matches.iloc[0]
        forecast_date = row["as_of_date"].strftime("%Y-%m-%d")

        pred_rev_growth = self._safe_float(row.get("predicted_rev_growth"), 0.15)
        cons_rev_growth = row.get("consensus_rev_growth")
        cons_growth_val = (
            self._safe_float(cons_rev_growth, 0.15) if pd.notna(cons_rev_growth) else None
        )
        expected_beat = row.get("expected_beat_pct")
        expected_beat_val = self._safe_float(expected_beat, 0.0) if pd.notna(expected_beat) else 0.0

        surprise_prob = self._safe_float(row.get("eps_surprise_prob"), 0.50)
        v14 = row.get("revision_velocity_14d")
        v14_val = self._safe_float(v14, 0.0) if pd.notna(v14) else 0.0

        p10 = row.get("fair_value_p10")
        p50 = row.get("fair_value_p50")
        p90 = row.get("fair_value_p90")
        exp_return_p50 = row.get("expected_return_p50")
        exp_ret_val = self._safe_float(exp_return_p50, 0.0) if pd.notna(exp_return_p50) else 0.0

        breakout_prob = self._safe_float(row.get("regime_breakout_prob"), 0.50)
        chip_conc = row.get("chip_concentration_ratio")

        signal_return = float(np.clip(exp_ret_val / 0.30, -1.0, 1.0))
        signal_beat = float(np.clip(expected_beat_val / 0.15, -1.0, 1.0))
        signal_rev = float(np.clip(v14_val / 0.10, -0.5, 0.5))

        raw_conviction = (0.45 * signal_return) + (0.35 * signal_beat) + (0.20 * signal_rev)

        if breakout_prob >= 0.70 and raw_conviction > 0:
            raw_conviction *= 1.15
        elif breakout_prob <= 0.35 and raw_conviction > 0:
            raw_conviction *= 0.70

        conviction = self._normalize_to_signal(raw_conviction)

        bias = "Bullish" if conviction > 0.15 else ("Bearish" if conviction < -0.15 else "Neutral")
        beat_str = (
            f"Expected Rev Beat {expected_beat_val:+.1%}"
            if pd.notna(expected_beat)
            else f"Pred Growth {pred_rev_growth:.1%}"
        )
        p50_str = f", P50 Target Upside {exp_ret_val:+.1%}" if pd.notna(p50) else ""
        breakout_str = f", Breakout Prob {breakout_prob:.0%}"
        reasoning = (
            f"ARF Barometer {bias} ({conviction:+.2f}): {beat_str}, "
            f"EPS Surprise Prob {surprise_prob:.0%}{p50_str}{breakout_str} "
            f"(forecast as of {forecast_date})."
        )

        components = {
            "predicted_rev_growth": round(pred_rev_growth, 4),
            "expected_beat_pct": round(expected_beat_val, 4),
            "eps_surprise_prob": round(surprise_prob, 4),
            "revision_velocity_14d": round(v14_val, 4),
            "expected_return_p50": round(exp_ret_val, 4),
            "regime_breakout_prob": round(breakout_prob, 4),
        }
        if cons_growth_val is not None:
            components["consensus_rev_growth"] = round(cons_growth_val, 4)
        if pd.notna(p10):
            components["fair_value_p10"] = round(float(p10), 2)
        if pd.notna(p50):
            components["fair_value_p50"] = round(float(p50), 2)
        if pd.notna(p90):
            components["fair_value_p90"] = round(float(p90), 2)
        if pd.notna(chip_conc):
            components["chip_concentration_ratio"] = round(float(chip_conc), 4)

        return Signal(
            model_name=self.name,
            ticker=ticker_clean,
            date=date,
            value=round(conviction, 2),
            reasoning=reasoning,
            components=components,
            metadata={
                "forecast_date": forecast_date,
                "horizon_days": int(row.get("horizon_days") or self._target_horizon_days),
                "model_version": str(row.get("model_version") or "v1.0"),
            },
        )

    def _abstain(self, ticker: str, date: str, reason: str) -> Signal:
        return Signal(
            model_name=self.name,
            ticker=ticker.strip().upper(),
            date=date,
            value=0.0,
            reasoning=reason,
            metadata={"abstained": True},
        )

    @staticmethod
    def _load_from_db(path: Path) -> pd.DataFrame:
        """Load forecast history from DuckDB."""
        if not path.exists():
            logger.warning("ARF DuckDB file not found at %s", path)
            return pd.DataFrame()
        try:
            con = duckdb.connect(str(path), read_only=True)
            try:
                try:
                    return con.execute("SELECT * FROM forecast_revisions").df()
                except duckdb.CatalogException:
                    return con.execute("SELECT * FROM forecasts").df()
            finally:
                con.close()
        except Exception as exc:
            logger.error("Failed to load forecasts from %s: %s", path, exc)
            return pd.DataFrame()


ALPHA_MODEL_REGISTRY: dict[str, type[AlphaModel]] = {
    "arf": ARFModel,
    "arf_forecast": ARFForecastModel,
}


def get_investment_approach(name: str) -> InvestmentApproach:
    """Read an analyst's declared approach without constructing a model or client.

    Raise ValueError for an unknown analyst or missing or invalid metadata.
    Profiles must be declared on the registered class, not inherited.
    """
    if name not in ALPHA_MODEL_REGISTRY:
        raise ValueError(
            f"unknown analyst {name!r}; available: {', '.join(sorted(ALPHA_MODEL_REGISTRY))}"
        )
    approach = vars(ALPHA_MODEL_REGISTRY[name]).get("investment_approach")
    if approach not in ("long_only", "long_short"):
        raise ValueError(
            f"analyst {name!r} must declare investment_approach as long_only or long_short"
        )
    return cast(InvestmentApproach, approach)
