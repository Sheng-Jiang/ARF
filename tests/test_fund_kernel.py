"""Parity and end-to-end tests for the carved-out `arf.fund` engine."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from arf.cio import build_cockpit, default_mandate_path, run_replay
from arf.fund import (
    ALPHA_MODEL_REGISTRY,
    AlphaModel,
    ARFForecastModel,
    ARFModel,
    FundBacktestResult,
    Price,
    PriceSnapshot,
    QuantModel,
    RiskLimits,
    Scorecard,
    Signal,
    apply_limits,
    blend_signals,
    load_spec,
    score,
)


class _DummyPriceClient:
    """Minimal PriceClient for unit-testing alpha models."""

    def get_prices(
        self,
        ticker: str,
        start_date: str,
        end_date: str,
        interval: str = "day",
        interval_multiplier: int = 1,
        **kwargs: object,
    ) -> list[Price]:
        return []

    def get_snapshot(self, ticker: str) -> PriceSnapshot | None:
        return None


def _sig(model: str, ticker: str, value: float, *, abstained: bool = False) -> Signal:
    metadata = {"abstained": True} if abstained else {}
    return Signal(
        model_name=model,
        ticker=ticker,
        date="2026-06-01",
        value=value,
        metadata=metadata,
    )


@pytest.fixture
def sample_snapshots_df() -> pd.DataFrame:
    """Sample ARF snapshots spanning multiple dates."""
    return pd.DataFrame([
        {
            "ticker": "NVDA",
            "as_of_date": "2026-06-01",
            "leg": "US",
            "arf": 55.0,
            "decile": 5,
            "froth_flag": False,
            "e_score": 98.0,
            "v_score": 20.0,
            "implied_growth_gap": -0.85,
            "roe": 1.15,
            "ps_ratio": 18.0,
            "layer": "L2",
            "name": "NVIDIA",
        },
        {
            "ticker": "NVDA",
            "as_of_date": "2026-07-01",
            "leg": "US",
            "arf": 58.0,
            "decile": 5,
            "froth_flag": False,
            "e_score": 97.0,
            "v_score": 22.0,
            "implied_growth_gap": -0.88,
            "roe": 1.17,
            "ps_ratio": 17.5,
            "layer": "L2",
            "name": "NVIDIA",
        },
        {
            "ticker": "LITE",
            "as_of_date": "2026-06-01",
            "leg": "US",
            "arf": 100.0,
            "decile": 1,
            "froth_flag": True,
            "e_score": 87.0,
            "v_score": 100.0,
            "implied_growth_gap": None,
            "roe": -2.40,
            "ps_ratio": 28.0,
            "layer": "L3",
            "name": "Lumentum",
        },
        {
            "ticker": "INTC",
            "as_of_date": "2026-06-01",
            "leg": "US",
            "arf": 75.0,
            "decile": 3,
            "froth_flag": False,
            "e_score": 25.0,
            "v_score": 95.0,
            "implied_growth_gap": None,
            "roe": -0.05,
            "ps_ratio": 2.5,
            "layer": "L2",
            "name": "Intel",
        },
        {
            "ticker": "MSFT",
            "as_of_date": "2026-06-01",
            "leg": "US",
            "arf": 45.0,
            "decile": 6,
            "froth_flag": False,
            "e_score": 72.0,
            "v_score": 40.0,
            "implied_growth_gap": -0.10,
            "roe": 0.35,
            "ps_ratio": 11.0,
            "layer": "L4",
            "name": "Microsoft",
        },
    ])


@pytest.fixture
def sample_forecasts_df() -> pd.DataFrame:
    """Sample 4-layer forecasts spanning multiple dates."""
    return pd.DataFrame([
        {
            "ticker": "NVDA",
            "as_of_date": "2026-06-01",
            "horizon_days": 90,
            "predicted_rev_growth": 0.55,
            "consensus_rev_growth": 0.35,
            "expected_beat_pct": 0.20,
            "eps_surprise_prob": 0.88,
            "revision_velocity_14d": 0.08,
            "revision_velocity_30d": 0.15,
            "fair_value_p10": 110.0,
            "fair_value_p50": 150.0,
            "fair_value_p90": 200.0,
            "expected_return_p50": 0.25,
            "regime_breakout_prob": 0.82,
            "chip_concentration_ratio": 0.07,
            "model_version": "v1.0",
        },
        {
            "ticker": "NVDA",
            "as_of_date": "2026-07-01",
            "horizon_days": 90,
            "predicted_rev_growth": 0.58,
            "consensus_rev_growth": 0.38,
            "expected_beat_pct": 0.20,
            "eps_surprise_prob": 0.89,
            "revision_velocity_14d": 0.06,
            "revision_velocity_30d": 0.12,
            "fair_value_p10": 120.0,
            "fair_value_p50": 165.0,
            "fair_value_p90": 220.0,
            "expected_return_p50": 0.22,
            "regime_breakout_prob": 0.85,
            "chip_concentration_ratio": 0.06,
            "model_version": "v1.0",
        },
        {
            "ticker": "MSFT",
            "as_of_date": "2026-06-01",
            "horizon_days": 90,
            "predicted_rev_growth": 0.20,
            "consensus_rev_growth": 0.15,
            "expected_beat_pct": 0.05,
            "eps_surprise_prob": 0.65,
            "revision_velocity_14d": 0.02,
            "revision_velocity_30d": 0.04,
            "fair_value_p10": 380.0,
            "fair_value_p50": 460.0,
            "fair_value_p90": 520.0,
            "expected_return_p50": 0.10,
            "regime_breakout_prob": 0.58,
            "chip_concentration_ratio": 0.10,
            "model_version": "v1.0",
        },
        {
            "ticker": "LITE",
            "as_of_date": "2026-06-01",
            "horizon_days": 90,
            "predicted_rev_growth": 0.08,
            "consensus_rev_growth": 0.18,
            "expected_beat_pct": -0.10,
            "eps_surprise_prob": 0.30,
            "revision_velocity_14d": -0.05,
            "revision_velocity_30d": -0.09,
            "fair_value_p10": 55.0,
            "fair_value_p50": 72.0,
            "fair_value_p90": 95.0,
            "expected_return_p50": -0.18,
            "regime_breakout_prob": 0.28,
            "chip_concentration_ratio": 0.25,
            "model_version": "v1.0",
        },
        {
            "ticker": "INTC",
            "as_of_date": "2026-06-01",
            "horizon_days": 90,
            "predicted_rev_growth": -0.05,
            "consensus_rev_growth": 0.05,
            "expected_beat_pct": -0.10,
            "eps_surprise_prob": 0.22,
            "revision_velocity_14d": -0.08,
            "revision_velocity_30d": -0.12,
            "fair_value_p10": 15.0,
            "fair_value_p50": 20.0,
            "fair_value_p90": 26.0,
            "expected_return_p50": -0.20,
            "regime_breakout_prob": 0.25,
            "chip_concentration_ratio": 0.22,
            "model_version": "v1.0",
        },
    ])


# ---------------------------------------------------------------------------
# 1. Registry & Model Contracts
# ---------------------------------------------------------------------------


class TestRegistry:
    def test_registry_contains_only_arf_quant_models(self):
        assert dict(ALPHA_MODEL_REGISTRY) == {
            "arf": ARFModel,
            "arf_forecast": ARFForecastModel,
        }

    def test_model_inheritance_and_approach(self):
        for cls in ALPHA_MODEL_REGISTRY.values():
            assert issubclass(cls, QuantModel)
            assert issubclass(cls, AlphaModel)
            assert cls.investment_approach == "long_short"
        assert ARFModel(snapshots_df=pd.DataFrame()).name == "arf"
        assert ARFForecastModel(forecasts_df=pd.DataFrame()).name == "arf_forecast"


# ---------------------------------------------------------------------------
# 2. ARFModel
# ---------------------------------------------------------------------------


class TestARFModel:
    def test_froth_flag_triggers_strong_short(self, sample_snapshots_df: pd.DataFrame):
        model = ARFModel(snapshots_df=sample_snapshots_df)
        sig = model.predict("LITE", "2026-06-15", _DummyPriceClient())
        assert sig.value == -1.0
        assert sig.model_name == "arf"
        assert "Froth Warning" in sig.reasoning
        assert sig.components["froth_flag"] == 1.0

    def test_high_roe_compounder_bonus(self, sample_snapshots_df: pd.DataFrame):
        model = ARFModel(snapshots_df=sample_snapshots_df)
        sig = model.predict("NVDA", "2026-06-15", _DummyPriceClient())
        # (98 - 20) / 100 + 0.15 quality bonus = 0.93
        assert sig.value == pytest.approx(0.93)
        assert sig.model_name == "arf"
        assert "Bullish" in sig.reasoning
        assert sig.components["e_score"] == 98.0
        assert sig.components["v_score"] == 20.0

    def test_speculative_penalty(self, sample_snapshots_df: pd.DataFrame):
        model = ARFModel(snapshots_df=sample_snapshots_df)
        sig = model.predict("INTC", "2026-06-15", _DummyPriceClient())
        # (25 - 95) / 100 - 0.20 speculative penalty = -0.90
        assert sig.value == pytest.approx(-0.90)
        assert "Bearish" in sig.reasoning

    def test_point_in_time_as_of_date_filtering(self, sample_snapshots_df: pd.DataFrame):
        model = ARFModel(snapshots_df=sample_snapshots_df)
        june = model.predict("NVDA", "2026-06-15", _DummyPriceClient())
        july = model.predict("NVDA", "2026-07-05", _DummyPriceClient())
        assert june.metadata["snapshot_date"] == "2026-06-01"
        assert june.components["e_score"] == 98.0
        assert july.metadata["snapshot_date"] == "2026-07-01"
        assert july.components["e_score"] == 97.0

    def test_point_in_time_fetched_at_revision_filtering_df(self):
        frame = pd.DataFrame([
            {
                "ticker": "NVDA",
                "as_of_date": "2026-06-01",
                "revision": 1,
                "fetched_at": "2026-06-01 22:00:00",
                "leg": "US",
                "arf": 55.0,
                "decile": 5,
                "froth_flag": False,
                "e_score": 90.0,
                "v_score": 20.0,
                "implied_growth_gap": -0.85,
                "roe": 1.15,
                "ps_ratio": 18.0,
            },
            {
                "ticker": "NVDA",
                "as_of_date": "2026-06-01",
                "revision": 2,
                "fetched_at": "2026-10-01 22:00:00",
                "leg": "US",
                "arf": 55.0,
                "decile": 5,
                "froth_flag": False,
                "e_score": 40.0,
                "v_score": 20.0,
                "implied_growth_gap": -0.85,
                "roe": 1.15,
                "ps_ratio": 18.0,
            },
        ])
        model = ARFModel(snapshots_df=frame)
        assert model.predict("NVDA", "2026-06-15", _DummyPriceClient()).components["e_score"] == 90.0
        assert model.predict("NVDA", "2026-10-15", _DummyPriceClient()).components["e_score"] == 40.0

    def test_point_in_time_revision_filtering_duckdb(self, tmp_path: Path):
        duckdb = pytest.importorskip("duckdb")
        db_path = tmp_path / "arf.db"
        con = duckdb.connect(str(db_path))
        con.execute("""
            CREATE TABLE snapshot_revisions (
                ticker VARCHAR, as_of_date DATE, revision INTEGER, fetched_at TIMESTAMP,
                leg VARCHAR, arf DOUBLE, decile INTEGER, froth_flag BOOLEAN,
                e_score DOUBLE, v_score DOUBLE, implied_growth_gap DOUBLE,
                roe DOUBLE, ps_ratio DOUBLE
            )
        """)
        for revision, fetched, e_score in [
            (1, "2026-06-01 22:00:00", 90.0),
            (2, "2026-10-01 22:00:00", 40.0),
        ]:
            con.execute(
                "INSERT INTO snapshot_revisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    "NVDA",
                    "2026-06-01",
                    revision,
                    fetched,
                    "US",
                    55.0,
                    5,
                    False,
                    e_score,
                    20.0,
                    -0.85,
                    1.15,
                    18.0,
                ],
            )
        con.close()

        model = ARFModel(db_path=db_path)
        assert model.predict("NVDA", "2026-06-15", _DummyPriceClient()).components["e_score"] == 90.0
        assert model.predict("NVDA", "2026-10-15", _DummyPriceClient()).components["e_score"] == 40.0

    def test_falls_back_to_snapshots_view(self, tmp_path: Path):
        duckdb = pytest.importorskip("duckdb")
        db_path = tmp_path / "legacy.db"
        con = duckdb.connect(str(db_path))
        con.execute("""
            CREATE TABLE snapshots (
                ticker VARCHAR, as_of_date DATE, leg VARCHAR, arf DOUBLE,
                decile INTEGER, froth_flag BOOLEAN, e_score DOUBLE, v_score DOUBLE,
                implied_growth_gap DOUBLE, roe DOUBLE, ps_ratio DOUBLE
            )
        """)
        con.execute(
            "INSERT INTO snapshots VALUES "
            "('NVDA','2026-06-01','US',55,5,false,90,20,-0.85,1.15,18)"
        )
        con.close()

        model = ARFModel(db_path=db_path)
        assert model.predict("NVDA", "2026-06-15", _DummyPriceClient()).components["e_score"] == 90.0

    def test_nan_froth_flag_is_not_a_short(self):
        frame = pd.DataFrame([{
            "ticker": "NVDA",
            "as_of_date": "2026-06-01",
            "leg": "US",
            "arf": 55.0,
            "decile": 5,
            "froth_flag": float("nan"),
            "e_score": 90.0,
            "v_score": 20.0,
            "implied_growth_gap": -0.8,
            "roe": 1.1,
            "ps_ratio": 18.0,
        }])
        sig = ARFModel(snapshots_df=frame).predict("NVDA", "2026-06-15", _DummyPriceClient())
        assert sig.value > 0
        assert sig.components["froth_flag"] == 0.0

    def test_abstain_on_missing_ticker_or_empty_df(self, sample_snapshots_df: pd.DataFrame):
        client = _DummyPriceClient()
        missing = ARFModel(snapshots_df=sample_snapshots_df).predict("UNKNOWN_XYZ", "2026-06-15", client)
        assert missing.value == 0.0
        assert missing.metadata.get("abstained") is True

        empty = ARFModel(snapshots_df=pd.DataFrame()).predict("NVDA", "2026-06-15", client)
        assert empty.value == 0.0
        assert empty.metadata.get("abstained") is True

        too_early = ARFModel(snapshots_df=sample_snapshots_df).predict("NVDA", "2026-01-01", client)
        assert too_early.value == 0.0
        assert too_early.metadata.get("abstained") is True


# ---------------------------------------------------------------------------
# 3. ARFForecastModel
# ---------------------------------------------------------------------------


class TestARFForecastModel:
    def test_bullish_forecast_conviction(self, sample_forecasts_df: pd.DataFrame):
        sig = ARFForecastModel(forecasts_df=sample_forecasts_df).predict(
            "NVDA", "2026-06-15", _DummyPriceClient()
        )
        assert sig.value > 0.50
        assert sig.model_name == "arf_forecast"
        assert "ARF Barometer Bullish" in sig.reasoning
        assert sig.components["expected_beat_pct"] == 0.20
        assert sig.components["eps_surprise_prob"] == 0.88
        assert sig.components["regime_breakout_prob"] == 0.82
        assert sig.components["fair_value_p50"] == 150.0

    def test_bearish_forecast_conviction(self, sample_forecasts_df: pd.DataFrame):
        sig = ARFForecastModel(forecasts_df=sample_forecasts_df).predict(
            "INTC", "2026-06-15", _DummyPriceClient()
        )
        assert sig.value < -0.30
        assert "ARF Barometer Bearish" in sig.reasoning
        assert sig.components["expected_beat_pct"] == -0.10
        assert sig.components["expected_return_p50"] == -0.20

    def test_point_in_time_as_of_date_cutoff(self, sample_forecasts_df: pd.DataFrame):
        model = ARFForecastModel(forecasts_df=sample_forecasts_df)
        june = model.predict("NVDA", "2026-06-15", _DummyPriceClient())
        july = model.predict("NVDA", "2026-07-15", _DummyPriceClient())
        assert june.metadata["forecast_date"] == "2026-06-01"
        assert june.components["fair_value_p50"] == 150.0
        assert july.metadata["forecast_date"] == "2026-07-01"
        assert july.components["fair_value_p50"] == 165.0

    def test_abstain_on_missing_or_empty(self, sample_forecasts_df: pd.DataFrame):
        client = _DummyPriceClient()
        model = ARFForecastModel(forecasts_df=sample_forecasts_df)

        unknown = model.predict("UNKNOWN", "2026-06-15", client)
        assert unknown.value == 0.0
        assert unknown.metadata.get("abstained") is True

        before = model.predict("NVDA", "2026-01-01", client)
        assert before.value == 0.0
        assert before.metadata.get("abstained") is True

        empty = ARFForecastModel(forecasts_df=pd.DataFrame()).predict("NVDA", "2026-06-15", client)
        assert empty.value == 0.0
        assert empty.metadata.get("abstained") is True


# ---------------------------------------------------------------------------
# 4. Risk Limits
# ---------------------------------------------------------------------------


class TestApplyLimits:
    LIMITS = RiskLimits(max_position_pct=0.25, max_gross_exposure=1.0)

    def test_single_name_clamp_records_audit_event(self):
        result = apply_limits({"AAPL": 0.6, "MSFT": 0.2}, self.LIMITS)
        assert result.weights["AAPL"] == pytest.approx(0.25)
        assert result.weights["MSFT"] == pytest.approx(0.2)
        assert len(result.clamps) == 1
        clamp = result.clamps[0]
        assert clamp.limit == "max_position_pct"
        assert clamp.ticker == "AAPL"
        assert clamp.before == pytest.approx(0.6)
        assert clamp.after == pytest.approx(0.25)

    def test_shorts_clamped_by_abs_value_and_cash_not_redistributed(self):
        result = apply_limits({"LITE": -0.6, "MSFT": 0.05}, self.LIMITS)
        assert result.weights["LITE"] == pytest.approx(-0.25)
        assert result.weights["MSFT"] == pytest.approx(0.05)

    def test_gross_exposure_scaling_records_portfolio_event(self):
        limits = RiskLimits(max_position_pct=1.0, max_gross_exposure=1.0)
        result = apply_limits({"AAPL": 0.8, "MSFT": 0.8}, limits)
        assert result.weights["AAPL"] == pytest.approx(0.5)
        assert result.weights["MSFT"] == pytest.approx(0.5)
        assert len(result.clamps) == 1
        assert result.clamps[0].limit == "max_gross_exposure"
        assert result.clamps[0].ticker is None
        assert result.clamps[0].before == pytest.approx(1.6)
        assert result.clamps[0].after == pytest.approx(1.0)

    def test_position_then_gross_never_reviolates(self):
        weights = dict.fromkeys(["A", "B", "C", "D", "E", "F"], 0.5)
        result = apply_limits(weights, self.LIMITS)
        for w in result.weights.values():
            assert abs(w) <= self.LIMITS.max_position_pct + 1e-12
        assert sum(abs(w) for w in result.weights.values()) == pytest.approx(1.0)
        kinds = [c.limit for c in result.clamps]
        assert kinds.count("max_position_pct") == 6
        assert kinds.count("max_gross_exposure") == 1

    def test_within_limits_passes_untouched(self):
        weights = {"AAPL": 0.2, "MSFT": -0.1}
        result = apply_limits(weights, self.LIMITS)
        assert result.weights == weights
        assert result.clamps == []

    def test_proportional_scaling_preserves_neutrality(self):
        limits = RiskLimits(max_position_pct=0.25, max_gross_exposure=0.3)
        result = apply_limits(
            {"A": 0.5, "B": -0.25, "C": -0.25},
            limits,
            preserve_proportions=True,
        )
        assert result.weights == pytest.approx({"A": 0.15, "B": -0.075, "C": -0.075})
        assert result.scale_factor == pytest.approx(0.3)
        assert [c.limit for c in result.clamps] == ["max_position_pct", "max_gross_exposure"]

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_nonfinite_weight_raises(self, value: float):
        with pytest.raises(ValueError, match="A.*finite"):
            apply_limits({"A": value}, self.LIMITS)


# ---------------------------------------------------------------------------
# 5. Portfolio Blending
# ---------------------------------------------------------------------------


class TestBlendSignals:
    def test_long_short_weighted_mean_and_normalization(self):
        signals = [
            _sig("a", "NVDA", 0.8),
            _sig("b", "NVDA", 0.4),
            _sig("a", "LITE", -0.6),
            _sig("b", "LITE", -0.6),
        ]
        result = blend_signals(
            signals,
            {"a": 3.0, "b": 1.0},
            gross_target=1.0,
            mode="long_short",
            investment_approaches={"a": "long_short", "b": "long_short"},
        )
        assert result.convictions["NVDA"] == pytest.approx(0.7)
        assert result.convictions["LITE"] == pytest.approx(-0.6)
        assert sum(abs(w) for w in result.weights.values()) == pytest.approx(1.0)
        assert result.weights["NVDA"] == pytest.approx(0.7 / 1.3)
        assert result.weights["LITE"] == pytest.approx(-0.6 / 1.3)

    def test_abstain_excluded_vs_zero_vote_dilutes(self):
        abstained = blend_signals(
            [_sig("a", "NVDA", 1.0), _sig("b", "NVDA", 0.0, abstained=True)],
            {"a": 1.0, "b": 1.0},
            gross_target=1.0,
            mode="long_short",
            investment_approaches={"a": "long_short", "b": "long_short"},
        )
        assert abstained.convictions["NVDA"] == pytest.approx(1.0)

        neutral = blend_signals(
            [_sig("a", "NVDA", 1.0), _sig("b", "NVDA", 0.0)],
            {"a": 1.0, "b": 1.0},
            gross_target=1.0,
            mode="long_short",
            investment_approaches={"a": "long_short", "b": "long_short"},
        )
        assert neutral.convictions["NVDA"] == pytest.approx(0.5)

    def test_all_abstain_and_all_zero_yield_flat_book(self):
        abstain_res = blend_signals(
            [_sig("a", "NVDA", 0.0, abstained=True), _sig("b", "NVDA", 0.0, abstained=True)],
            {"a": 1.0, "b": 1.0},
            gross_target=1.0,
            mode="long_short",
            investment_approaches={"a": "long_short", "b": "long_short"},
        )
        assert abstain_res.convictions == {"NVDA": 0.0}
        assert abstain_res.weights == {"NVDA": 0.0}
        assert abstain_res.flat_reason == "no_eligible_positions"

        zero_res = blend_signals(
            [_sig("a", "NVDA", 0.0), _sig("b", "NVDA", 0.0)],
            {"a": 1.0, "b": 1.0},
            gross_target=1.0,
            mode="long_short",
            investment_approaches={"a": "long_short", "b": "long_short"},
        )
        assert zero_res.weights == {"NVDA": 0.0}
        assert zero_res.flat_reason == "no_eligible_positions"

    def test_invalid_inputs_rejected(self):
        with pytest.raises(ValueError, match="mode"):
            blend_signals(
                [],
                {"a": 1.0},
                1.0,
                mode="invalid",  # type: ignore[arg-type]
                investment_approaches={"a": "long_short"},
            )
        with pytest.raises(ValueError, match="finite"):
            blend_signals(
                [_sig("a", "NVDA", 1.5)],
                {"a": 1.0},
                1.0,
                mode="long_short",
                investment_approaches={"a": "long_short"},
            )


# ---------------------------------------------------------------------------
# 6. Mandate Spec Loading
# ---------------------------------------------------------------------------


class TestMandateSpec:
    def test_default_mandate_validates_cleanly(self):
        spec = load_spec(default_mandate_path())
        assert spec.name == "arf-hedge-fund"
        assert spec.capital == 100_000
        assert spec.rebalance == "weekly"
        assert spec.benchmark == "SPY"
        assert spec.risk.max_position_pct == pytest.approx(0.20)
        assert spec.risk.max_gross_exposure == pytest.approx(1.0)
        assert len(spec.strategies) == 1

        strategy = spec.strategies[0]
        assert strategy.name == "arf-thematic"
        assert strategy.blend.mode == "long_short"
        assert strategy.weight == pytest.approx(1.0)
        assert [(m.name, m.weight) for m in strategy.models] == [
            ("arf", 0.5),
            ("arf_forecast", 0.5),
        ]


# ---------------------------------------------------------------------------
# 7. End-to-End Replay + Cockpit + Scorecard
# ---------------------------------------------------------------------------


def _build_price_frame(ticker: str, days: list[str], closes: list[float]) -> pd.DataFrame:
    return pd.DataFrame({
        "ticker": [ticker] * len(days),
        "date": [date.fromisoformat(d) for d in days],
        "open": closes,
        "high": [c * 1.01 for c in closes],
        "low": [c * 0.99 for c in closes],
        "close": closes,
        "volume": [1_000_000] * len(days),
    })


class TestEndToEndReplay:
    # Three full trading weeks (Mon-Fri): 2026-06-01 .. 2026-06-19
    DAYS = [
        "2026-06-01", "2026-06-02", "2026-06-03", "2026-06-04", "2026-06-05",
        "2026-06-08", "2026-06-09", "2026-06-10", "2026-06-11", "2026-06-12",
        "2026-06-15", "2026-06-16", "2026-06-17", "2026-06-18", "2026-06-19",
    ]
    MONDAYS = ["2026-06-01", "2026-06-08", "2026-06-15"]
    TUESDAYS = ["2026-06-02", "2026-06-09", "2026-06-16"]

    def _prices(self) -> dict[str, pd.DataFrame]:
        n = len(self.DAYS)
        return {
            "SPY": _build_price_frame("SPY", self.DAYS, [500.0 + i for i in range(n)]),
            "NVDA": _build_price_frame("NVDA", self.DAYS, [120.0 + 1.5 * i for i in range(n)]),
            "MSFT": _build_price_frame("MSFT", self.DAYS, [420.0 + 0.8 * i for i in range(n)]),
            "LITE": _build_price_frame("LITE", self.DAYS, [90.0 - 0.9 * i for i in range(n)]),
            "INTC": _build_price_frame("INTC", self.DAYS, [28.0 - 0.3 * i for i in range(n)]),
        }

    def test_run_replay_build_cockpit_and_scorecard(
        self,
        sample_snapshots_df: pd.DataFrame,
        sample_forecasts_df: pd.DataFrame,
    ):
        universe = ["NVDA", "MSFT", "LITE", "INTC"]
        mandate = default_mandate_path()
        result = run_replay(
            snapshots_df=sample_snapshots_df,
            forecasts_df=sample_forecasts_df,
            prices=self._prices(),
            mandate_path=mandate,
            universe=universe,
            start=self.DAYS[0],
            end=self.DAYS[-1],
        )

        # Replay structure & hash-chain integrity
        assert result.dates == self.DAYS
        assert len(result.nav) == len(self.DAYS)
        assert len(result.benchmark_nav) == len(self.DAYS)
        assert [r.session for r in result.records if r.rebalance] == self.MONDAYS
        assert [r.session for r in result.records if r.executed is not None] == self.TUESDAYS
        assert result.metrics.n_cycles == 3
        assert result.metrics.n_orders > 0
        assert result.nav[-1] > result.capital  # longs rose, shorts fell

        # Positions & single-name 20% cap clamps
        first_cycle = result.cycles[0]
        assert first_cycle.positions["NVDA"] > 0
        assert first_cycle.positions["MSFT"] > 0
        assert first_cycle.positions["LITE"] < 0
        assert first_cycle.positions["INTC"] < 0
        assert any(c.limit == "max_position_pct" for c in first_cycle.clamps)
        for weight in first_cycle.final_weights.values():
            assert abs(weight) <= 0.20 + 1e-12

        # Deterministic JSON round-trip
        assert FundBacktestResult.model_validate_json(result.model_dump_json()) == result

        # Scorecard
        card = score(result.records)
        assert isinstance(card, Scorecard)
        assert card.first_session == self.DAYS[0]
        assert card.last_session == self.DAYS[-1]
        assert card.horizon == "weekly"
        assert {a.name for a in card.analysts} == {"arf", "arf_forecast"}
        assert [s.name for s in card.strategies] == ["arf-thematic"]
        assert card.unattributed == pytest.approx(
            card.fund_pnl - sum(s.pnl for s in card.strategies)
        )

        # Cockpit
        cockpit = build_cockpit(
            result,
            snapshot_df=sample_snapshots_df,
            spec_path=mandate,
            lang="en",
        )
        assert cockpit.last_session == self.DAYS[-1]
        assert cockpit.kpis["n_cycles"] == 3
        assert cockpit.kpis["nav"] == pytest.approx(result.nav[-1])
        assert set(cockpit.positions["Ticker"]) == set(universe)
        assert len(cockpit.nav_curve) == len(self.DAYS)
        assert not cockpit.staged_orders.empty
        assert not cockpit.clamps.empty
        assert list(cockpit.pod_weights["Pod"]) == ["arf-thematic"]
        assert cockpit.scorecard is not None
