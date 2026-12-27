"""Tests for the AI CIO replay engine's pure pieces."""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from arf.cio import (
    PreloadedDataClient,
    build_cockpit,
    default_mandate_path,
    replay_window,
)
from arf.fund import (
    ClampEvent,
    DecisionRecord,
    FundBacktestMetrics,
    FundBacktestResult,
    SessionRecord,
    load_spec,
)


def _frames() -> dict[str, pd.DataFrame]:
    return {
        "NVDA": pd.DataFrame({
            "ticker": ["NVDA", "NVDA"],
            "date": [date(2026, 10, 1), date(2026, 10, 2)],
            "open": [100.0, 101.0],
            "high": [102.0, 103.0],
            "low": [99.0, 100.0],
            "close": [101.0, 102.0],
            "volume": [1000, 1100],
        }),
    }


class TestPreloadedDataClient:
    def test_slices_bars_by_date(self):
        client = PreloadedDataClient(_frames())
        bars = client.get_prices("nvda", "2026-10-01", "2026-10-01")
        assert [bar.close for bar in bars] == [101.0]
        assert bars[0].time == "2026-10-01T20:00:00Z"

    def test_rejects_intraday(self):
        client = PreloadedDataClient(_frames())
        assert client.get_prices("NVDA", "2026-10-01", "2026-10-02", interval="minute") == []

    def test_snapshot_is_the_last_bar(self):
        snapshot = PreloadedDataClient(_frames()).get_snapshot("NVDA")
        assert snapshot is not None
        assert snapshot.price == 102.0


def _synthetic_result() -> FundBacktestResult:
    spec = load_spec(default_mandate_path())
    decision = DecisionRecord(
        fund=spec.name,
        as_of="2026-10-17",
        spec=spec,
        universe=["NVDA", "MSFT"],
        marks={"NVDA": 100.0, "MSFT": 200.0},
        skipped=[],
        strategies=[],
        target_weights={"NVDA": 0.2, "MSFT": -0.2},
        clamps=[ClampEvent(limit="max_position_pct", ticker="MSFT", before=0.25, after=0.20)],
        final_weights={"NVDA": 0.2, "MSFT": -0.2},
    )
    record = SessionRecord(
        fund=spec.name,
        session="2026-10-18",
        universe=["NVDA", "MSFT"],
        nav=100_000.0,
        cash=70_000.0,
        positions={"NVDA": 100, "MSFT": -50},
        marks={"NVDA": 100.0, "MSFT": 200.0},
        benchmark="SPY",
        benchmark_close=500.0,
        rebalance=True,
        decision=decision,
        code_version="test",
        mandate_hash="test",
    )
    metrics = FundBacktestMetrics(
        total_return_pct=0.05,
        annualized_return_pct=0.10,
        sharpe_ratio=1.2,
        max_drawdown_pct=0.03,
        benchmark_return_pct=0.02,
        excess_return_pct=0.03,
        n_cycles=1,
        n_orders=2,
    )
    return FundBacktestResult(
        fund=spec.name,
        start="2026-10-01",
        end="2026-10-18",
        rebalance="weekly",
        benchmark="SPY",
        universe=["NVDA", "MSFT"],
        capital=100_000.0,
        dates=["2026-10-18"],
        nav=[100_000.0],
        benchmark_nav=[100_000.0],
        metrics=metrics,
        records=[record],
    )


class TestBuildCockpit:
    @pytest.fixture
    def snapshot_df(self):
        return pd.DataFrame([
            {"ticker": "NVDA", "name": "NVIDIA", "layer": "L2"},
            {"ticker": "MSFT", "name": "Microsoft", "layer": "L4"},
        ])

    def test_book_orders_and_clamps_come_from_the_record(self, snapshot_df):
        cockpit = build_cockpit(
            _synthetic_result(), snapshot_df=snapshot_df, spec_path=default_mandate_path()
        )
        assert cockpit.last_session == "2026-10-18"
        assert cockpit.kpis["nav"] == 100_000.0
        assert cockpit.kpis["net_exposure"] == pytest.approx(0.0)
        assert cockpit.kpis["gross_exposure"] == pytest.approx(0.2)

        book = cockpit.positions.set_index("代码")
        assert book.loc["NVDA", "方向"] == "LONG"
        assert book.loc["MSFT", "方向"] == "SHORT"
        assert book.loc["NVDA", "层级"] == "L2"

        orders = cockpit.staged_orders.set_index("代码")
        # Target 20% of 100k at 100 = 200 shares; 100 already held.
        assert orders.loc["NVDA", "操作"] == "BUY"
        assert orders.loc["NVDA", "数量"] == 100
        # Target -20% at 200 = -100 shares; -50 already held.
        assert orders.loc["MSFT", "操作"] == "SELL"
        assert orders.loc["MSFT", "数量"] == 50

        assert len(cockpit.clamps) == 1
        assert cockpit.clamps.iloc[0]["Ticker"] == "MSFT"

        layers = cockpit.layer_exposure.set_index("Layer")
        assert layers.loc["L2 芯片与硬件系统", "Exposure"] == 10_000.0
        assert layers.loc["L4 云计算与基础模型", "Exposure"] == -10_000.0

    def test_english_cockpit_has_no_cjk_labels(self, snapshot_df):
        cockpit = build_cockpit(
            _synthetic_result(),
            snapshot_df=snapshot_df,
            spec_path=default_mandate_path(),
            lang="en",
        )
        book = cockpit.positions.set_index("Ticker")
        assert book.loc["NVDA", "Side"] == "LONG"
        assert book.loc["MSFT", "Side"] == "SHORT"
        assert book.loc["NVDA", "Layer"] == "L2"

        orders = cockpit.staged_orders.set_index("Ticker")
        assert orders.loc["NVDA", "Side"] == "BUY"
        assert orders.loc["NVDA", "Quantity"] == 100

        layers = cockpit.layer_exposure.set_index("Layer")
        assert layers.loc["L2 Compute Chips & Hardware", "Exposure"] == 10_000.0
        assert layers.loc["L4 Cloud & Foundation Models", "Exposure"] == -10_000.0
        assert cockpit.order_note.startswith("Pending decision")

    def test_pending_orders_truncate_toward_zero_like_build_orders(self, snapshot_df):
        spec = load_spec(default_mandate_path())
        decision = DecisionRecord(
            fund=spec.name,
            as_of="2026-10-17",
            spec=spec,
            universe=["NVDA", "MSFT"],
            marks={"NVDA": 300.0, "MSFT": 300.0},
            skipped=[],
            strategies=[],
            target_weights={"NVDA": 0.2, "MSFT": -0.2},
            clamps=[],
            final_weights={"NVDA": 0.2, "MSFT": -0.2},
        )
        record = SessionRecord(
            fund=spec.name,
            session="2026-10-18",
            universe=["NVDA", "MSFT"],
            nav=100_000.0,
            cash=100_000.0,
            positions={},
            marks={"NVDA": 300.0, "MSFT": 300.0},
            benchmark="SPY",
            benchmark_close=500.0,
            rebalance=True,
            decision=decision,
            code_version="test",
            mandate_hash="test",
        )
        metrics = FundBacktestMetrics(
            total_return_pct=0.0,
            annualized_return_pct=0.0,
            sharpe_ratio=0.0,
            max_drawdown_pct=0.0,
            benchmark_return_pct=0.0,
            excess_return_pct=0.0,
            n_cycles=0,
            n_orders=0,
        )
        result = FundBacktestResult(
            fund=spec.name,
            start="2026-10-18",
            end="2026-10-18",
            rebalance="weekly",
            benchmark="SPY",
            universe=["NVDA", "MSFT"],
            capital=100_000.0,
            dates=["2026-10-18"],
            nav=[100_000.0],
            benchmark_nav=[100_000.0],
            metrics=metrics,
            records=[record],
        )
        cockpit = build_cockpit(
            result, snapshot_df=snapshot_df, spec_path=default_mandate_path(), lang="en"
        )
        orders = cockpit.staged_orders.set_index("Ticker")
        # 0.2 * 100_000 / 300 = 66.666... -> truncated toward zero = 66 (not 67).
        assert orders.loc["NVDA", "Side"] == "BUY"
        assert orders.loc["NVDA", "Quantity"] == 66
        assert orders.loc["MSFT", "Side"] == "SELL"
        assert orders.loc["MSFT", "Quantity"] == 66

    def test_replay_window_ends_on_as_of(self):
        start, end = replay_window(date(2026, 10, 18), days=30)
        assert end == "2026-10-18"
        assert start == "2026-09-18"

    def test_mandate_ships_with_the_package(self):
        from arf.cio import cn_hk_mandate_path, us_mandate_path

        assert default_mandate_path().exists()
        assert cn_hk_mandate_path().exists()
        assert us_mandate_path().exists()
        cn_spec = load_spec(cn_hk_mandate_path())
        us_spec = load_spec(us_mandate_path())
        assert cn_spec.capital == 100_000
        assert cn_spec.benchmark == "510300.SH"
        assert us_spec.capital == 10_000
        assert us_spec.benchmark == "SPY"


class TestDualTrackNormalizationAndReplay:
    def test_normalize_prices_to_cny_and_forward_fill_holidays(self):
        from arf.cio import normalize_prices_to_currency

        raw = {
            "0700.HK": pd.DataFrame({
                "ticker": ["0700.HK", "0700.HK"],
                "date": [date(2026, 12, 23), date(2026, 12, 24)],
                "open": [350.0, 355.0],
                "high": [356.0, 360.0],
                "low": [348.0, 352.0],
                "close": [354.0, 358.0],
                "volume": [1000, 1200],
            }),
            "300308.SZ": pd.DataFrame({
                "ticker": ["300308.SZ", "300308.SZ", "300308.SZ"],
                "date": [date(2026, 12, 23), date(2026, 12, 24), date(2026, 12, 25)],
                "open": [370.0, 365.0, 360.0],
                "high": [375.0, 368.0, 365.0],
                "low": [368.0, 360.0, 358.0],
                "close": [372.0, 364.0, 362.0],
                "volume": [500, 600, 700],
            }),
        }
        align = [date(2026, 12, 23), date(2026, 12, 24), date(2026, 12, 25)]
        out = normalize_prices_to_currency(
            raw,
            target_currency="CNY",
            fx_rates={"USD": 1.0, "CNY": 6.70, "HKD": 7.80},
            align_dates=align,
        )
        hk = out["0700.HK"]
        assert list(hk["date"]) == align
        expected_dec24 = 358.0 * (6.70 / 7.80)
        assert hk.loc[1, "close"] == pytest.approx(expected_dec24)
        # Dec 25 holiday forward-filled strictly from Dec 24 close
        assert hk.loc[2, "close"] == pytest.approx(expected_dec24)
        assert hk.loc[2, "volume"] == 0
        # CNY ticker unchanged
        assert out["300308.SZ"].loc[2, "close"] == pytest.approx(362.0)

    def test_normalize_prices_bounds_forward_fill_for_suspended_names(self):
        from arf.cio import normalize_prices_to_currency

        raw = {
            "000001.SZ": pd.DataFrame({
                "ticker": ["000001.SZ"],
                "date": [date(2026, 12, 18)],
                "open": [10.0], "high": [10.5], "low": [9.8], "close": [10.2], "volume": [1000],
            }),
        }
        align = [
            date(2026, 12, 18),
            date(2026, 12, 21),
            date(2026, 12, 22),
            date(2026, 12, 23),
            date(2026, 12, 24),
        ]
        out = normalize_prices_to_currency(
            raw, target_currency="CNY", align_dates=align, max_ffill_days=2
        )
        # Day 0 real + days 1–2 forward-filled; days 3–4 dropped as missing!
        assert list(out["000001.SZ"]["date"]) == [
            date(2026, 12, 18),
            date(2026, 12, 21),
            date(2026, 12, 22),
        ]
        assert list(out["000001.SZ"]["close"]) == pytest.approx([10.2, 10.2, 10.2])

    def test_dual_mandates_replay_end_to_end(self):
        from arf.cio import cn_hk_mandate_path, run_replay, us_mandate_path

        dates = [date(2026, 12, 18), date(2026, 12, 21), date(2026, 12, 22)]
        snap = pd.DataFrame([
            {
                "ticker": "300308.SZ", "as_of_date": date(2026, 12, 20), "leg": "China",
                "cohort": "core", "layer": "L3", "name": "InnoLight", "e_score": 80.0,
                "v_score": 40.0, "arf": 60.0, "decile": 4, "roe": 0.35, "ps_ratio": 6.0,
                "froth_flag": False, "implied_growth": 0.08, "implied_growth_gap": -0.05,
            },
            {
                "ticker": "NVDA", "as_of_date": date(2026, 12, 20), "leg": "US",
                "cohort": "core", "layer": "L2", "name": "NVIDIA", "e_score": 95.0,
                "v_score": 25.0, "arf": 55.0, "decile": 5, "roe": 1.1, "ps_ratio": 9.0,
                "froth_flag": False, "implied_growth": 0.07, "implied_growth_gap": -0.04,
            },
        ])
        def _bar_df(tk, closes):
            return pd.DataFrame({
                "ticker": [tk] * len(dates), "date": dates,
                "open": closes, "high": closes, "low": closes, "close": closes,
                "volume": [1000] * len(dates),
            })

        cn_res = run_replay(
            snapshots_df=snap,
            prices={"300308.SZ": _bar_df("300308.SZ", [450.0, 445.0, 430.0]), "510300.SH": _bar_df("510300.SH", [4.0, 4.01, 4.02])},
            mandate_path=cn_hk_mandate_path(),
            universe=["300308.SZ"],
            start="2026-12-18",
            end="2026-12-22",
        )
        assert cn_res.capital == 100_000.0
        assert len(cn_res.dates) == 3

        us_res = run_replay(
            snapshots_df=snap,
            prices={"NVDA": _bar_df("NVDA", [141.0, 141.4, 142.0]), "SPY": _bar_df("SPY", [735.0, 738.0, 740.0])},
            mandate_path=us_mandate_path(),
            universe=["NVDA"],
            start="2026-12-18",
            end="2026-12-22",
        )
        assert us_res.capital == 10_000.0
        assert len(us_res.dates) == 3

    def test_filter_complete_replay_universe_and_suspended_name_replay(self):
        from arf.cio import (
            cn_hk_mandate_path,
            filter_complete_replay_universe,
            normalize_prices_to_currency,
            run_replay,
        )

        # 9 trading sessions; 000001.SZ halts after day 1 (gap > max_ffill_days=3),
        # 0700.HK misses 1 holiday session (bridged by ffill), 300308.SZ trades all days.
        align = [
            date(2026, 12, 14),
            date(2026, 12, 15),
            date(2026, 12, 16),
            date(2026, 12, 17),
            date(2026, 12, 18),
            date(2026, 12, 21),
            date(2026, 12, 22),
            date(2026, 12, 23),
            date(2026, 12, 24),
        ]

        def _df(tk, ds, closes):
            return pd.DataFrame({
                "ticker": [tk] * len(ds),
                "date": ds,
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "volume": [1000] * len(ds),
            })

        raw = {
            "300308.SZ": _df("300308.SZ", align, [450.0 + i for i in range(len(align))]),
            "0700.HK": _df(
                "0700.HK",
                [d for d in align if d != date(2026, 12, 24)],
                [350.0 + i for i in range(len(align) - 1)],
            ),
            # Stops on Dec 18 -> 4 missing sessions (Dec 21–24); max_ffill_days=3 leaves Dec 24 missing,
            # while Dec 18 is still within _mark_prices' 7-day lookback of Dec 24.
            "000001.SZ": _df("000001.SZ", align[:5], [12.0] * 5),
        }
        norm = normalize_prices_to_currency(
            raw,
            target_currency="CNY",
            fx_rates={"USD": 1.0, "CNY": 6.70, "HKD": 7.80},
            align_dates=align,
            max_ffill_days=3,
        )
        kept, dropped = filter_complete_replay_universe(
            ["300308.SZ", "0700.HK", "000001.SZ", "MISSING.SZ"],
            norm,
            align,
        )
        assert kept == ["300308.SZ", "0700.HK"]
        assert dropped == ["000001.SZ", "MISSING.SZ"]

        norm["510300.SH"] = _df("510300.SH", align, [4.0] * len(align))
        snap = pd.DataFrame([
            {
                "ticker": "300308.SZ", "as_of_date": date(2026, 12, 13), "leg": "China",
                "cohort": "core", "layer": "L3", "name": "InnoLight", "e_score": 80.0,
                "v_score": 40.0, "arf": 60.0, "decile": 4, "roe": 0.35, "ps_ratio": 6.0,
                "froth_flag": False, "implied_growth": 0.08, "implied_growth_gap": -0.05,
            },
            {
                "ticker": "000001.SZ", "as_of_date": date(2026, 12, 13), "leg": "China",
                "cohort": "core", "layer": "L5", "name": "SuspendedCo", "e_score": 99.0,
                "v_score": 10.0, "arf": 50.0, "decile": 5, "roe": 0.30, "ps_ratio": 3.0,
                "froth_flag": False, "implied_growth": 0.05, "implied_growth_gap": -0.10,
            },
        ])
        res = run_replay(
            snapshots_df=snap,
            prices=norm,
            mandate_path=cn_hk_mandate_path(),
            universe=["300308.SZ", "0700.HK", "000001.SZ"],
            start=align[0].isoformat(),
            end=align[-1].isoformat(),
        )
        assert res.universe == ["300308.SZ", "0700.HK"]
        assert all("000001.SZ" not in rec.positions for rec in res.records)
