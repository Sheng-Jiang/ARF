"""Parity and end-to-end tests for the carved-out `arf.fund` engine."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from pydantic import ValidationError

from arf.cio import build_cockpit, default_mandate_path, run_replay
from arf.db import init_db, upsert_forecasts
from arf.fund import (
    ALPHA_MODEL_REGISTRY,
    AlphaModel,
    ARFForecastModel,
    ARFModel,
    Fund,
    FundBacktestResult,
    FundSpec,
    Price,
    PriceSnapshot,
    QuantModel,
    RiskLimits,
    Scorecard,
    SessionRecord,
    Signal,
    apply_limits,
    blend_signals,
    load_spec,
    score,
)
from arf.fund.backtest import replay_grid
from arf.fund.clock import BarClock, DailyClock, LiveClock
from arf.fund.models import Order
from arf.fund.pipeline import assess_fund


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

    def test_fund_data_models_reject_unknown_fields(self):
        representative_models = (Signal, Order, SessionRecord, Scorecard)
        for model in representative_models:
            with pytest.raises(ValidationError):
                model.model_validate({"unexpected_field": "boom"})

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

    def test_intraday_excludes_same_day_snapshot_and_future_revisions(self):
        frame = pd.DataFrame([
            {
                "ticker": "NVDA",
                "as_of_date": "2026-05-31",
                "revision": 1,
                "fetched_at": "2026-06-01 13:00:00",  # 09:00 EDT (naive UTC)
                "leg": "US",
                "arf": 55.0,
                "decile": 5,
                "froth_flag": False,
                "e_score": 80.0,
                "v_score": 30.0,
                "implied_growth_gap": -0.2,
                "roe": 0.9,
                "ps_ratio": 15.0,
            },
            {
                "ticker": "NVDA",
                "as_of_date": "2026-05-31",
                "revision": 2,
                "fetched_at": "2026-06-01 16:00:00",  # 12:00 EDT (naive UTC)
                "leg": "US",
                "arf": 55.0,
                "decile": 5,
                "froth_flag": False,
                "e_score": 20.0,
                "v_score": 80.0,
                "implied_growth_gap": 0.5,
                "roe": 0.1,
                "ps_ratio": 30.0,
            },
            {
                "ticker": "NVDA",
                "as_of_date": "2026-06-01",
                "revision": 1,
                "fetched_at": "2026-06-01 12:00:00",  # 08:00 EDT (naive UTC), same-day EOD
                "leg": "US",
                "arf": 55.0,
                "decile": 5,
                "froth_flag": False,
                "e_score": 99.0,
                "v_score": 10.0,
                "implied_growth_gap": -0.9,
                "roe": 1.2,
                "ps_ratio": 10.0,
            },
        ])
        model = ARFModel(snapshots_df=frame)
        # 09:30 EDT = 13:30 UTC: rev 1 (13:00 UTC) IS visible; rev 2 (16:00 UTC) and same-day EOD are not.
        early = model.predict("NVDA", "2026-06-01T09:30:00", _DummyPriceClient())
        assert early.metadata["snapshot_date"] == "2026-05-31"
        assert early.components["e_score"] == 80.0

        # 12:30 EDT = 16:30 UTC: rev 2 (16:00 UTC) is visible, still not 2026-06-01 EOD.
        later = model.predict("NVDA", "2026-06-01T12:30:00", _DummyPriceClient())
        assert later.metadata["snapshot_date"] == "2026-05-31"
        assert later.components["e_score"] == 20.0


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

    def test_latest_visible_revision_wins_same_forecast_key(self):
        frame = pd.DataFrame([
            {
                "ticker": "NVDA",
                "as_of_date": "2026-06-01",
                "horizon_days": 90,
                "predicted_rev_growth": 0.30,
                "expected_beat_pct": 0.05,
                "eps_surprise_prob": 0.60,
                "revision_velocity_14d": 0.01,
                "fair_value_p50": 130.0,
                "expected_return_p50": 0.10,
                "regime_breakout_prob": 0.50,
                "model_version": "v1.0",
                "created_at": "2026-06-01 20:00:00",
                "revision": 1,
            },
            {
                "ticker": "NVDA",
                "as_of_date": "2026-06-01",
                "horizon_days": 90,
                "predicted_rev_growth": 0.50,
                "expected_beat_pct": 0.20,
                "eps_surprise_prob": 0.80,
                "revision_velocity_14d": 0.05,
                "fair_value_p50": 175.0,
                "expected_return_p50": 0.30,
                "regime_breakout_prob": 0.75,
                "model_version": "v1.0",
                "created_at": "2026-06-01 20:00:00",
                "revision": 2,
            },
        ])

        signal = ARFForecastModel(forecasts_df=frame).predict(
            "NVDA",
            "2026-06-15",
            _DummyPriceClient(),
        )

        assert signal.components["fair_value_p50"] == 175.0
        assert signal.components["expected_beat_pct"] == 0.20

    def test_db_loader_reads_append_only_forecast_history(self, tmp_path: Path):
        db_path = tmp_path / "forecast_history.db"
        conn = init_db(db_path)
        key = {
            "ticker": "NVDA",
            "as_of_date": date(2026, 6, 1),
            "horizon_days": 90,
            "model_version": "v1.0",
            "created_at": "2026-06-01 20:00:00",
        }
        upsert_forecasts(conn, [{**key, "predicted_rev_growth": 0.30}])
        upsert_forecasts(conn, [{**key, "predicted_rev_growth": 0.50}])
        conn.close()

        history = ARFForecastModel._load_from_db(db_path)

        assert history["revision"].tolist() == [1, 2]
        assert history["predicted_rev_growth"].tolist() == [0.30, 0.50]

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

    def test_filters_by_target_horizon_days_and_model_version(self):
        frame = pd.DataFrame([
            {
                "ticker": "NVDA",
                "as_of_date": "2026-06-01",
                "horizon_days": 30,
                "predicted_rev_growth": 0.12,
                "expected_beat_pct": 0.02,
                "eps_surprise_prob": 0.55,
                "revision_velocity_14d": 0.01,
                "fair_value_p50": 130.0,
                "expected_return_p50": 0.05,
                "regime_breakout_prob": 0.50,
                "model_version": "v1.0",
                "created_at": "2026-06-01 20:00:00",
            },
            {
                "ticker": "NVDA",
                "as_of_date": "2026-06-01",
                "horizon_days": 90,
                "predicted_rev_growth": 0.40,
                "expected_beat_pct": 0.15,
                "eps_surprise_prob": 0.80,
                "revision_velocity_14d": 0.05,
                "fair_value_p50": 150.0,
                "expected_return_p50": 0.20,
                "regime_breakout_prob": 0.75,
                "model_version": "v1.0",
                "created_at": "2026-06-01 20:00:00",
            },
            {
                "ticker": "NVDA",
                "as_of_date": "2026-06-01",
                "horizon_days": 90,
                "predicted_rev_growth": 0.50,
                "expected_beat_pct": 0.25,
                "eps_surprise_prob": 0.90,
                "revision_velocity_14d": 0.08,
                "fair_value_p50": 175.0,
                "expected_return_p50": 0.30,
                "regime_breakout_prob": 0.85,
                "model_version": "v2.0",
                "created_at": "2026-06-01 21:00:00",
            },
        ])
        client = _DummyPriceClient()
        # Default horizon=90 ignores the leading 30d row and breaks ties by latest created_at/version.
        latest_90 = ARFForecastModel(forecasts_df=frame).predict("NVDA", "2026-06-15", client)
        assert latest_90.metadata["horizon_days"] == 90
        assert latest_90.metadata["model_version"] == "v2.0"
        assert latest_90.components["fair_value_p50"] == 175.0

        # Explicit model_version selects v1.0 for horizon 90.
        v1_90 = ARFForecastModel(
            forecasts_df=frame, target_horizon_days=90, model_version="v1.0"
        ).predict("NVDA", "2026-06-15", client)
        assert v1_90.metadata["horizon_days"] == 90
        assert v1_90.metadata["model_version"] == "v1.0"
        assert v1_90.components["fair_value_p50"] == 150.0

        # Explicit target_horizon_days=30 selects the 30d row.
        h30 = ARFForecastModel(forecasts_df=frame, target_horizon_days=30).predict(
            "NVDA", "2026-06-15", client
        )
        assert h30.metadata["horizon_days"] == 30
        assert h30.components["fair_value_p50"] == 130.0

    def test_nan_expected_beat_and_p50_omit_zero_strings_in_rationale(self):
        frame = pd.DataFrame([{
            "ticker": "NVDA",
            "as_of_date": "2026-06-01",
            "horizon_days": 90,
            "predicted_rev_growth": 0.42,
            "consensus_rev_growth": float("nan"),
            "expected_beat_pct": float("nan"),
            "eps_surprise_prob": 0.60,
            "revision_velocity_14d": float("nan"),
            "fair_value_p10": float("nan"),
            "fair_value_p50": float("nan"),
            "fair_value_p90": float("nan"),
            "expected_return_p50": float("nan"),
            "regime_breakout_prob": 0.50,
            "chip_concentration_ratio": float("nan"),
            "model_version": "v1.0",
        }])
        sig = ARFForecastModel(forecasts_df=frame).predict("NVDA", "2026-06-15", _DummyPriceClient())
        assert "Expected Rev Beat" not in sig.reasoning
        assert "P50 Target Upside" not in sig.reasoning
        assert "Pred Growth 42.0%" in sig.reasoning
        assert "fair_value_p50" not in sig.components
        assert "fair_value_p10" not in sig.components
        assert "fair_value_p90" not in sig.components
        assert "chip_concentration_ratio" not in sig.components

    def test_model_version_sorts_numerically(self):
        frame = pd.DataFrame([
            {
                "ticker": "NVDA",
                "as_of_date": "2026-06-01",
                "horizon_days": 90,
                "predicted_rev_growth": 0.40,
                "expected_beat_pct": 0.15,
                "eps_surprise_prob": 0.80,
                "revision_velocity_14d": 0.05,
                "fair_value_p50": 150.0,
                "expected_return_p50": 0.20,
                "regime_breakout_prob": 0.75,
                "model_version": "v2.0",
                "created_at": "2026-06-01 20:00:00",
            },
            {
                "ticker": "NVDA",
                "as_of_date": "2026-06-01",
                "horizon_days": 90,
                "predicted_rev_growth": 0.50,
                "expected_beat_pct": 0.25,
                "eps_surprise_prob": 0.90,
                "revision_velocity_14d": 0.08,
                "fair_value_p50": 180.0,
                "expected_return_p50": 0.30,
                "regime_breakout_prob": 0.85,
                "model_version": "v10.0",
                "created_at": "2026-06-01 20:00:00",
            },
        ])
        sig = ARFForecastModel(forecasts_df=frame).predict(
            "NVDA", "2026-06-15", _DummyPriceClient()
        )
        assert sig.metadata["model_version"] == "v10.0"
        assert sig.components["fair_value_p50"] == 180.0

    def test_intraday_excludes_same_day_forecast(self):
        frame = pd.DataFrame([
            {
                "ticker": "NVDA",
                "as_of_date": "2026-05-31",
                "horizon_days": 90,
                "predicted_rev_growth": 0.30,
                "expected_beat_pct": 0.10,
                "eps_surprise_prob": 0.70,
                "revision_velocity_14d": 0.03,
                "fair_value_p50": 140.0,
                "expected_return_p50": 0.15,
                "regime_breakout_prob": 0.65,
                "model_version": "v1.0",
                "created_at": "2026-06-01 13:00:00",  # 09:00 EDT (naive UTC)
            },
            {
                "ticker": "NVDA",
                "as_of_date": "2026-06-01",
                "horizon_days": 90,
                "predicted_rev_growth": 0.60,
                "expected_beat_pct": 0.30,
                "eps_surprise_prob": 0.95,
                "revision_velocity_14d": 0.10,
                "fair_value_p50": 200.0,
                "expected_return_p50": 0.40,
                "regime_breakout_prob": 0.90,
                "model_version": "v1.0",
                "created_at": "2026-06-01 12:00:00",  # 08:00 EDT (naive UTC), same-day
            },
        ])
        sig = ARFForecastModel(forecasts_df=frame).predict(
            "NVDA", "2026-06-01T09:30:00", _DummyPriceClient()
        )
        assert sig.metadata["forecast_date"] == "2026-05-31"
        assert sig.components["fair_value_p50"] == 140.0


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


# ---------------------------------------------------------------------------
# 8. Pipeline & Replay Grid Correctness
# ---------------------------------------------------------------------------


class _IntradayStubClient:
    """Returns distinct daily-close vs minute-bar prices to catch lookahead."""

    def get_prices(
        self,
        ticker: str,
        start_date: str,
        end_date: str,
        interval: str = "day",
        interval_multiplier: int = 1,
        **kwargs: object,
    ) -> list[Price]:
        if ticker == "MISSING":
            return []
        if interval == "minute":
            return [
                Price(
                    open=100.0,
                    high=101.0,
                    low=99.0,
                    close=100.0,
                    volume=1000,
                    time="2026-06-01T09:30:00-04:00",
                )
            ]
        return [
            Price(
                open=990.0,
                high=1000.0,
                low=985.0,
                close=999.0,
                volume=100000,
                time="2026-06-01T20:00:00Z",
            )
        ]

    def get_snapshot(self, ticker: str) -> PriceSnapshot | None:
        return None


def _minimal_fund(
    snapshots_df: pd.DataFrame,
    *,
    rebalance: str = "daily",
    interval: float | None = None,
) -> Fund:
    spec_data: dict[str, object] = {
        "schema_version": 2,
        "name": "test-fund",
        "rebalance": rebalance,
        "risk": {"max_position_pct": 0.5, "max_gross_exposure": 1.0},
        "strategies": [
            {
                "name": "s1",
                "weight": 1.0,
                "blend": {"mode": "long_short", "gross_target": 1.0},
                "models": [{"name": "arf", "weight": 1.0}],
            }
        ],
    }
    if interval is not None:
        spec_data["interval"] = interval
    spec = FundSpec.model_validate(spec_data)
    model = ARFModel(snapshots_df=snapshots_df)
    return Fund(spec=spec, models={"s1": [model]})


class TestPipelineAndReplayGrid:
    def test_assess_fund_incomplete_session_error_wording(
        self, sample_snapshots_df: pd.DataFrame
    ):
        client = _DummyPriceClient()
        fund = _minimal_fund(sample_snapshots_df)
        with pytest.raises(ValueError, match="requires complete data"):
            assess_fund(fund, "2099-01-01", client, ["NVDA"], clock=DailyClock(client))

    def test_assess_fund_intraday_uses_minute_bar_marks_not_daily_close(
        self, sample_snapshots_df: pd.DataFrame
    ):
        client = _IntradayStubClient()
        fund = _minimal_fund(sample_snapshots_df, rebalance="minute", interval=5.0)
        clock = BarClock(client, 300, fund.spec.window)
        decision = assess_fund(
            fund, "2026-06-01T09:30:00", client, ["NVDA", "MISSING"], clock=clock
        )
        assert decision.marks == {"NVDA": 100.0}
        assert [s.ticker for s in decision.skipped] == ["MISSING"]

    @pytest.mark.parametrize(
        ("interval_min", "expected_label_part", "expect_mismatch"),
        [
            (0.5, "every 1m", True),
            (1.5, "every 1m", True),
            (2.5, "every 2m", True),
            (5.0, "every 5m", False),
        ],
    )
    def test_replay_grid_floors_fractional_minutes_and_matches_cadence_label(
        self,
        sample_snapshots_df: pd.DataFrame,
        interval_min: float,
        expected_label_part: str,
        expect_mismatch: bool,
    ):
        fund = _minimal_fund(sample_snapshots_df, rebalance="minute", interval=interval_min)
        _sessions, _clock, cadence, _ppy = replay_grid(
            fund.spec, ["2026-06-01"], _IntradayStubClient()
        )
        assert cadence.startswith(expected_label_part)
        if expect_mismatch:
            effective = expected_label_part.removeprefix("every ")
            assert f"backtested on {effective} bars" in cadence
        else:
            assert "backtested on" not in cadence

    def test_assess_fund_intraday_batches_live_clock_and_skips_missing(
        self, sample_snapshots_df: pd.DataFrame
    ):
        class _CountingLiveClient:
            def __init__(self) -> None:
                self.snapshot_calls: dict[str, int] = {}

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
                self.snapshot_calls[ticker] = self.snapshot_calls.get(ticker, 0) + 1
                if ticker == "MISSING":
                    return None
                return PriceSnapshot(
                    ticker=ticker,
                    price=120.0 if ticker == "NVDA" else 420.0,
                    time="2026-06-01T13:30:00Z",
                )

        client = _CountingLiveClient()
        fund = _minimal_fund(sample_snapshots_df, rebalance="minute", interval=5.0)
        clock = LiveClock(client, 300, fund.spec.window)
        decision = assess_fund(
            fund, "2026-06-01T09:30:00", client, ["NVDA", "MSFT", "MISSING"], clock=clock
        )
        assert decision.marks == {"NVDA": 120.0, "MSFT": 420.0}
        assert [s.ticker for s in decision.skipped] == ["MISSING"]
        # Valid tickers were cached during the initial batch observe() call and never re-fetched.
        assert client.snapshot_calls["NVDA"] == 1
        assert client.snapshot_calls["MSFT"] == 1

    def test_assess_fund_intraday_raises_on_nonpositive_price(
        self, sample_snapshots_df: pd.DataFrame
    ):
        class _ZeroPriceClient(_IntradayStubClient):
            def get_prices(
                self,
                ticker: str,
                start_date: str,
                end_date: str,
                interval: str = "day",
                interval_multiplier: int = 1,
                **kwargs: object,
            ) -> list[Price]:
                if interval == "minute":
                    return [
                        Price(
                            open=0.0,
                            high=0.0,
                            low=0.0,
                            close=0.0,
                            volume=100,
                            time="2026-06-01T09:30:00-04:00",
                        )
                    ]
                return []

        client = _ZeroPriceClient()
        fund = _minimal_fund(sample_snapshots_df, rebalance="minute", interval=5.0)
        clock = BarClock(client, 300, fund.spec.window)
        with pytest.raises(ValueError, match="finite and positive"):
            assess_fund(fund, "2026-06-01T09:30:00", client, ["NVDA"], clock=clock)
