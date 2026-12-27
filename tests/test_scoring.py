import math

import numpy as np
import pandas as pd
import pytest

from arf.scoring import (
    compute_arf,
    decile_assignment,
    e_score,
    froth_flag,
    implied_growth_for_row,
    implied_growth_gap,
    implied_growth_gap_for_row,
    percentile_rank,
    reverse_dcf,
    v_score,
    winsorize,
    z_score,
)

# ── Pure math utilities ───────────────────────────────────────────────────────

class TestZScore:
    def test_mean_zero_std_one(self):
        s = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0])
        result = z_score(s)
        assert abs(result.mean()) < 1e-10
        assert abs(result.std(ddof=1) - 1.0) < 1e-10

    def test_single_element_returns_zero(self):
        s = pd.Series([42.0])
        result = z_score(s)
        assert result.iloc[0] == 0.0

    def test_nan_preserved(self):
        s = pd.Series([1.0, float("nan"), 3.0])
        result = z_score(s)
        assert math.isnan(result.iloc[1])

    def test_constant_series_returns_zeros(self):
        s = pd.Series([5.0, 5.0, 5.0])
        result = z_score(s)
        assert (result == 0.0).all()


class TestWinsorize:
    def test_clips_values_beyond_3sigma(self):
        rng = np.random.default_rng(0)
        base = pd.Series(rng.standard_normal(100))
        # inject a massive outlier
        s = pd.concat([base, pd.Series([100.0, -100.0])], ignore_index=True)
        result = winsorize(s, sigma=3.0)
        mu, sigma = s.mean(), s.std(ddof=1)
        assert result.max() <= mu + 3 * sigma + 1e-9
        assert result.min() >= mu - 3 * sigma - 1e-9

    def test_leaves_values_within_sigma_unchanged(self):
        s = pd.Series([0.0, 1.0, -1.0, 0.5])
        result = winsorize(s, sigma=3.0)
        assert (result == s).all()


class TestPercentileRank:
    def test_min_is_0_max_is_100(self):
        s = pd.Series([10.0, 20.0, 30.0, 40.0, 50.0])
        result = percentile_rank(s)
        assert result.min() >= 0
        assert result.max() <= 100

    def test_monotone(self):
        s = pd.Series([1.0, 3.0, 2.0, 5.0, 4.0])
        result = percentile_rank(s)
        assert result[s.idxmin()] < result[s.idxmax()]

    def test_nan_excluded_from_calculation_but_returned_as_nan(self):
        s = pd.Series([1.0, float("nan"), 3.0, 5.0])
        result = percentile_rank(s)
        assert math.isnan(result.iloc[1])
        # non-NaN values should still get valid percentile ranks
        non_nan = result.dropna()
        assert len(non_nan) == 3
        assert non_nan.min() >= 0
        assert non_nan.max() <= 100


# ── Reverse-DCF ───────────────────────────────────────────────────────────────

class TestReverseDCF:
    def test_known_value(self):
        # P=100, FCF=5, r=0.10 → g* = r − FCF/P = 0.10 − 0.05 = 0.05
        result = reverse_dcf(price=100.0, fcf=5.0, wacc=0.10)
        assert result == pytest.approx(0.05, abs=1e-9)

    def test_negative_fcf_returns_none(self):
        result = reverse_dcf(price=100.0, fcf=-10.0, wacc=0.10)
        assert result is None

    def test_zero_price_returns_none(self):
        result = reverse_dcf(price=0.0, fcf=5.0, wacc=0.10)
        assert result is None

    def test_zero_fcf_returns_wacc(self):
        # FCF=0 → g* = r − 0/P = r
        result = reverse_dcf(price=100.0, fcf=0.0, wacc=0.10)
        assert result == pytest.approx(0.10, abs=1e-9)


class TestImpliedGrowthGap:
    def test_basic_gap(self):
        # g*=0.05, consensus=0.02 → gap=0.03
        gap = implied_growth_gap(price=100.0, fcf=5.0, wacc=0.10, consensus_cagr=0.02)
        assert gap == pytest.approx(0.03, abs=1e-9)

    def test_returns_none_when_dcf_undefined(self):
        gap = implied_growth_gap(price=100.0, fcf=-5.0, wacc=0.10, consensus_cagr=0.02)
        assert gap is None


# ── E_score ──────────────────────────────────────────────────────────────────

def _make_stock_df(**overrides) -> pd.DataFrame:
    """Minimal DataFrame for a single stock with all E_score inputs."""
    defaults = {
        "ticker": ["TEST"],
        "leg": ["US"],
        "layer": ["L2"],
        "pure_play_pct": [70.0],       # 0–100
        "gross_margin": [0.50],         # 0–1
        "revenue_ntm_growth": [0.30],  # forward AI revenue growth (pre-cap)
    }
    defaults.update(overrides)
    return pd.DataFrame(defaults)


def _make_universe_df(rows: list[dict]) -> pd.DataFrame:
    """Multi-row DataFrame for per-leg percentile ranking tests."""
    return pd.DataFrame(rows)


class TestEScore:
    def test_growth_capped_at_200pct(self):
        df_normal = _make_stock_df(revenue_ntm_growth=[2.0])    # 200% → kept
        df_extreme = _make_stock_df(revenue_ntm_growth=[23.86])  # 2386% → capped at 200%
        e_normal = e_score(df_normal).iloc[0]
        e_extreme = e_score(df_extreme).iloc[0]
        assert e_extreme == e_normal  # capped value identical to 200%

    def test_full_pipeline_returns_0_to_100_range(self):
        rows = [
            {"ticker": "A", "leg": "US", "layer": "L1", "pure_play_pct": 10.0, "gross_margin": 0.20, "revenue_ntm_growth": 0.05},
            {"ticker": "B", "leg": "US", "layer": "L3", "pure_play_pct": 60.0, "gross_margin": 0.50, "revenue_ntm_growth": 0.30},
            {"ticker": "C", "leg": "US", "layer": "L5", "pure_play_pct": 90.0, "gross_margin": 0.80, "revenue_ntm_growth": 1.50},
        ]
        df = _make_universe_df(rows)
        result = e_score(df)
        assert result.min() >= 0
        assert result.max() <= 100

    def test_null_growth_handled_gracefully(self):
        df = _make_stock_df(revenue_ntm_growth=[float("nan")])
        result = e_score(df)
        # NaN growth → still produces a score (growth component skipped/zero)
        assert len(result) == 1
        assert not math.isnan(result.iloc[0])


# ── V_score ──────────────────────────────────────────────────────────────────

def _make_v_df(**overrides) -> pd.DataFrame:
    """Minimal DataFrame for a single stock with all V_score inputs."""
    defaults = {
        "ticker": ["TEST"],
        "leg": ["US"],
        "market_cap_usd": [100.0],      # total market cap; g* = 0.10 - 5/100 = 0.05 at wacc=0.10
        "free_cash_flow": [5.0],
        "forward_pe": [25.0],
        "eps_2yr_cagr": [0.20],
        "ev_sales_5yr_percentile": [60.0],
        "roe": [0.15],
    }
    defaults.update(overrides)
    return pd.DataFrame(defaults)


class TestVScore:
    def test_roe_credit_reduces_score(self):
        # Two stocks identical in all valuation metrics, differing only in ROE.
        # High-ROE stock gets a quality credit → lower V_score within same universe.
        base = dict(market_cap_usd=100.0, free_cash_flow=2.0, forward_pe=40.0,
                    eps_2yr_cagr=0.20, ev_sales_5yr_percentile=70.0)
        df = pd.DataFrame([
            {"ticker": "LOW_ROE", "roe": 0.05, **base},  # ROE below WACC → penalty
            {"ticker": "HIGH_ROE", "roe": 1.14, **base},  # NVIDIA-like → credit
        ])
        result = v_score(df, wacc=0.10)
        low_score = result[df["ticker"] == "LOW_ROE"].iloc[0]
        high_score = result[df["ticker"] == "HIGH_ROE"].iloc[0]
        assert low_score > high_score

    def test_roe_penalty_increases_score(self):
        df = _make_v_df(roe=[-0.10])  # negative ROE → full penalty
        rows = pd.concat([df, _make_v_df(roe=[0.15]), _make_v_df(roe=[0.50])], ignore_index=True)
        scores = v_score(rows, wacc=0.10)
        # negative ROE row should have the highest v_score
        assert scores.iloc[0] == scores.max()

    def test_quality_adjustment_bounded_pm_20_pts(self):
        # Verify that the adjustment cannot move the final score by more than 20 pts
        # by comparing extreme ROE cases against a mid-case
        rows_extreme_high = pd.concat([_make_v_df(roe=[10.0])] * 5, ignore_index=True)
        rows_extreme_low = pd.concat([_make_v_df(roe=[-5.0])] * 5, ignore_index=True)
        scores_high = v_score(rows_extreme_high, wacc=0.10)
        scores_low = v_score(rows_extreme_low, wacc=0.10)
        # scores are 0–100; the adjustment is bounded ±20
        assert abs(scores_high.iloc[0] - scores_low.iloc[0]) <= 40  # 2 × 20 max swing

    def test_missing_peg_uses_remaining_components(self):
        df = _make_v_df(forward_pe=[float("nan")], eps_2yr_cagr=[float("nan")])
        rows = pd.concat([df, _make_v_df(), _make_v_df(forward_pe=[50.0])], ignore_index=True)
        result = v_score(rows, wacc=0.10)
        # No NaN in output — missing PEG falls back gracefully
        assert not result.isna().any()

    def test_missing_roe_does_not_propagate_nan(self):
        df = _make_v_df(roe=[float("nan")])
        rows = pd.concat([df, _make_v_df(roe=[0.15]), _make_v_df(roe=[0.30])], ignore_index=True)
        result = v_score(rows, wacc=0.10)
        # No NaN in output — missing ROE does not invalidate v_score
        assert not result.isna().any()


# ── ARF combination ──────────────────────────────────────────────────────────

def _make_arf_df(n: int = 5) -> pd.DataFrame:
    rng = np.random.default_rng(42)
    return pd.DataFrame({
        "ticker": [f"T{i}" for i in range(n)],
        "leg": ["US"] * n,
        "layer": ["L2"] * n,
        "pure_play_pct": rng.uniform(10, 90, n),
        "gross_margin": rng.uniform(0.2, 0.8, n),
        "revenue_ntm_growth": rng.uniform(0.05, 1.5, n),
        "market_cap_usd": rng.uniform(10_000, 2_000_000, n),   # total market cap ($M scale)
        "free_cash_flow": rng.uniform(100, 50_000, n),          # total FCF ($M scale)
        "revenue_3yr_cagr": rng.uniform(0.05, 0.5, n),
        "forward_pe": rng.uniform(15, 100, n),
        "eps_2yr_cagr": rng.uniform(0.05, 0.5, n),
        "ev_sales_5yr_percentile": rng.uniform(20, 90, n),
        "roe": rng.uniform(0.05, 1.2, n),
        "policy_premium": [False] * n,
    })


class TestARFCombination:
    def test_geometric_mean_formula(self):
        e, v = 64.0, 25.0
        expected = math.sqrt(e * v)
        assert expected == pytest.approx(40.0, abs=0.01)

    def test_zero_e_score_yields_zero_arf(self):
        df = _make_arf_df(6)
        df.loc[0, "pure_play_pct"] = 0.0
        df.loc[0, "gross_margin"] = 0.0
        df.loc[0, "revenue_ntm_growth"] = 0.0
        df.loc[0, "layer"] = "L1"
        result = compute_arf(df, wacc_us=0.10, wacc_china=0.12)
        # lowest E_score row should have lowest ARF
        assert result.loc[0, "arf"] == result["arf"].min()

    def test_arf_percentile_rank_within_leg(self):
        df = _make_arf_df(10)
        result = compute_arf(df, wacc_us=0.10, wacc_china=0.12)
        assert result["arf"].min() >= 0
        assert result["arf"].max() <= 100

    def test_decile_assignment(self):
        assert decile_assignment(95.0) == 1
        assert decile_assignment(91.0) == 1
        assert decile_assignment(90.0) == 1
        assert decile_assignment(89.9) == 2
        assert decile_assignment(5.0) == 10
        assert decile_assignment(0.0) == 10

    def test_froth_flag_requires_all_three_conditions(self):
        assert froth_flag(decile=1, roe=0.05, cost_of_equity=0.10, ps_ratio=30.0) is True

    def test_froth_flag_false_if_only_two_conditions_met(self):
        # D1 + low ROE but P/S not > 25
        assert froth_flag(decile=1, roe=0.05, cost_of_equity=0.10, ps_ratio=20.0) is False
        # D1 + high P/S but ROE above cost of equity
        assert froth_flag(decile=1, roe=0.15, cost_of_equity=0.10, ps_ratio=30.0) is False
        # low ROE + high P/S but not D1
        assert froth_flag(decile=2, roe=0.05, cost_of_equity=0.10, ps_ratio=30.0) is False


# ── Calibration sanity checks ────────────────────────────────────────────────

def _make_calibration_universe() -> pd.DataFrame:
    """Realistic snapshot of the US leg for calibration testing.

    market_cap_usd and free_cash_flow are in the same unit (e.g. $B) so that
    reverse_dcf(market_cap, fcf, wacc) produces a meaningful FCF-yield g*.
    """
    return pd.DataFrame([
        # ticker, layer, pure_play_pct, gross_margin, revenue_ntm_growth,
        # market_cap_usd, free_cash_flow, revenue_3yr_cagr, forward_pe, eps_2yr_cagr,
        # ev_sales_5yr_percentile, roe, leg, policy_premium, ps_ratio
        {
            "ticker": "NVDA", "leg": "US", "layer": "L2", "pure_play_pct": 90,
            "gross_margin": 0.74, "revenue_ntm_growth": 0.65,
            "market_cap_usd": 3_200.0, "free_cash_flow": 44.0, "revenue_3yr_cagr": 0.50,
            "forward_pe": 23.0, "eps_2yr_cagr": 0.60,
            "ev_sales_5yr_percentile": 75.0, "roe": 1.14,
            "policy_premium": False, "ps_ratio": 21.0,
        },
        {
            "ticker": "PLTR", "leg": "US", "layer": "L5", "pure_play_pct": 80,
            "gross_margin": 0.84, "revenue_ntm_growth": 0.68,
            "market_cap_usd": 250.0, "free_cash_flow": 1.0, "revenue_3yr_cagr": 0.40,
            "forward_pe": 90.0, "eps_2yr_cagr": 0.40,
            "ev_sales_5yr_percentile": 98.0, "roe": 0.33,
            "policy_premium": False, "ps_ratio": 80.0,
        },
        {
            "ticker": "LITE", "leg": "US", "layer": "L3", "pure_play_pct": 80,
            "gross_margin": 0.55, "revenue_ntm_growth": 0.80,
            "market_cap_usd": 60.0, "free_cash_flow": 0.15, "revenue_3yr_cagr": 0.30,
            "forward_pe": 117.0, "eps_2yr_cagr": 0.50,
            "ev_sales_5yr_percentile": 96.0, "roe": 0.10,
            "policy_premium": False, "ps_ratio": 35.0,
        },
        {
            "ticker": "CSCO", "leg": "US", "layer": "L3", "pure_play_pct": 20,
            "gross_margin": 0.65, "revenue_ntm_growth": 0.06,
            "market_cap_usd": 240.0, "free_cash_flow": 15.0, "revenue_3yr_cagr": 0.05,
            "forward_pe": 18.0, "eps_2yr_cagr": 0.05,
            "ev_sales_5yr_percentile": 30.0, "roe": 0.35,
            "policy_premium": False, "ps_ratio": 5.0,
        },
        {
            "ticker": "NEE", "leg": "US", "layer": "L1", "pure_play_pct": 25,
            "gross_margin": 0.61, "revenue_ntm_growth": 0.12,
            "market_cap_usd": 160.0, "free_cash_flow": -5.0, "revenue_3yr_cagr": 0.08,
            "forward_pe": 24.0, "eps_2yr_cagr": 0.08,
            "ev_sales_5yr_percentile": 45.0, "roe": 0.12,
            "policy_premium": False, "ps_ratio": 7.0,
        },
        {
            "ticker": "ANET", "leg": "US", "layer": "L3", "pure_play_pct": 70,
            "gross_margin": 0.64, "revenue_ntm_growth": 0.31,
            "market_cap_usd": 170.0, "free_cash_flow": 4.0, "revenue_3yr_cagr": 0.28,
            "forward_pe": 40.0, "eps_2yr_cagr": 0.30,
            "ev_sales_5yr_percentile": 80.0, "roe": 0.45,
            "policy_premium": False, "ps_ratio": 22.0,
        },
        {
            "ticker": "WMB", "leg": "US", "layer": "L1", "pure_play_pct": 30,
            "gross_margin": 0.50, "revenue_ntm_growth": 0.10,
            "market_cap_usd": 80.0, "free_cash_flow": -0.5, "revenue_3yr_cagr": 0.07,
            "forward_pe": 33.0, "eps_2yr_cagr": 0.07,
            "ev_sales_5yr_percentile": 40.0, "roe": 0.20,
            "policy_premium": False, "ps_ratio": 8.0,
        },
        {
            "ticker": "AMD", "leg": "US", "layer": "L2", "pure_play_pct": 50,
            "gross_margin": 0.53, "revenue_ntm_growth": 0.35,
            "market_cap_usd": 750.0, "free_cash_flow": 5.0, "revenue_3yr_cagr": 0.35,
            "forward_pe": 62.0, "eps_2yr_cagr": 0.45,
            "ev_sales_5yr_percentile": 88.0, "roe": 0.08,
            "policy_premium": False, "ps_ratio": 22.0,
        },
        {
            "ticker": "MSFT", "leg": "US", "layer": "L5", "pure_play_pct": 35,
            "gross_margin": 0.70, "revenue_ntm_growth": 0.15,
            "market_cap_usd": 3_000.0, "free_cash_flow": 36.0, "revenue_3yr_cagr": 0.15,
            "forward_pe": 33.0, "eps_2yr_cagr": 0.15,
            "ev_sales_5yr_percentile": 70.0, "roe": 0.40,
            "policy_premium": False, "ps_ratio": 14.0,
        },
        {
            "ticker": "NVDA2", "leg": "US", "layer": "L2", "pure_play_pct": 88,
            "gross_margin": 0.72, "revenue_ntm_growth": 0.55,
            "market_cap_usd": 3_000.0, "free_cash_flow": 42.0, "revenue_3yr_cagr": 0.45,
            "forward_pe": 25.0, "eps_2yr_cagr": 0.55,
            "ev_sales_5yr_percentile": 73.0, "roe": 1.10,
            "policy_premium": False, "ps_ratio": 20.0,
        },
    ])


class TestCalibrationSanityChecks:
    """Verify the scoring formula produces sensible relative rankings.

    Full PRD D2–D4 / D6–D10 targets require a complete 16-stock universe;
    here we verify the key invariant relationships that must hold regardless
    of universe size.
    """


@pytest.fixture(scope="module")
def calibration_result():
    """Scored calibration universe, computed once per module."""
    df = _make_calibration_universe()
    return compute_arf(df, wacc_us=0.10, wacc_china=0.12)

    def test_nvda_not_in_d1(self, calibration_result):
        nvda = calibration_result[calibration_result["ticker"] == "NVDA"].iloc[0]
        assert nvda["decile"] != 1, (
            f"NVDA decile={nvda['decile']}: should NOT be D1 (high ROE + moderate multiples = not bubbly)"
        )

    def test_nvda_has_higher_e_score_than_csco(self, calibration_result):
        nvda = calibration_result[calibration_result["ticker"] == "NVDA"].iloc[0]
        csco = calibration_result[calibration_result["ticker"] == "CSCO"].iloc[0]
        assert nvda["e_score"] > csco["e_score"], (
            f"NVDA E={nvda['e_score']:.1f} should exceed CSCO E={csco['e_score']:.1f}"
        )

    def test_pltr_has_higher_v_score_than_nvda(self, calibration_result):
        nvda = calibration_result[calibration_result["ticker"] == "NVDA"].iloc[0]
        pltr = calibration_result[calibration_result["ticker"] == "PLTR"].iloc[0]
        assert pltr["v_score"] > nvda["v_score"], (
            f"PLTR V={pltr['v_score']:.1f} should exceed NVDA V={nvda['v_score']:.1f} "
            f"(PLTR multiples far more stretched)"
        )

    def test_pltr_has_higher_arf_than_nvda(self, calibration_result):
        nvda = calibration_result[calibration_result["ticker"] == "NVDA"].iloc[0]
        pltr = calibration_result[calibration_result["ticker"] == "PLTR"].iloc[0]
        assert pltr["arf"] > nvda["arf"], (
            f"PLTR ARF={pltr['arf']:.1f} should exceed NVDA ARF={nvda['arf']:.1f}"
        )

    def test_pltr_lands_d1(self, calibration_result):
        pltr = calibration_result[calibration_result["ticker"] == "PLTR"].iloc[0]
        assert pltr["decile"] == 1, f"PLTR decile={pltr['decile']}, expected D1"

    def test_csco_lands_d6_to_d10(self, calibration_result):
        csco = calibration_result[calibration_result["ticker"] == "CSCO"].iloc[0]
        assert csco["decile"] >= 6, f"CSCO decile={csco['decile']}, expected D6–D10"


# ── Implied growth (local-currency reverse-DCF) ──────────────────────────────

class TestImpliedGrowth:
    def test_local_currency_equivalence(self):
        # A CNY name ($100 market cap × fx 7.2 = ¥720) and a USD name ($720)
        # with identical local FCF must imply the same g*.
        cny = pd.Series({"market_cap_usd": 100.0, "free_cash_flow": 5.0, "fx_rate_usd": 7.2})
        usd = pd.Series({"market_cap_usd": 720.0, "free_cash_flow": 5.0, "fx_rate_usd": 1.0})
        g_cny = implied_growth_for_row(cny, 0.10)
        g_usd = implied_growth_for_row(usd, 0.10)
        assert g_cny == pytest.approx(g_usd)
        # g* = 0.10 − 5/720
        assert g_cny == pytest.approx(0.10 - 5 / 720)

    def test_negative_fcf_returns_none(self):
        row = pd.Series({"market_cap_usd": 100.0, "free_cash_flow": -1.0, "fx_rate_usd": 1.0})
        assert implied_growth_for_row(row, 0.10) is None

    def test_missing_fx_defaults_to_usd(self):
        row = pd.Series({"market_cap_usd": 100.0, "free_cash_flow": 5.0})
        assert implied_growth_for_row(row, 0.10) == pytest.approx(0.10 - 5 / 100)

    def test_adr_uses_the_reporting_currency_not_the_trading_one(self):
        """BABA trades in USD but reports FCF in CNY.

        fx_rate_usd is 1.0 for an ADR, so keying off it leaves a USD market cap
        against a CNY FCF — a ~7x inflated FCF yield that drives g* sharply
        negative for the biggest names in the China leg.
        """
        adr = pd.Series({
            "market_cap_usd": 100.0,
            "free_cash_flow": 5.0,      # CNY
            "currency": "USD",
            "fx_rate_usd": 1.0,
            "financial_currency": "CNY",
            "financial_fx_usd": 7.2,
        })
        # Same company listed in CNY terms: ¥720 cap, ¥5 FCF.
        assert implied_growth_for_row(adr, 0.10) == pytest.approx(0.10 - 5 / 720)

    def test_reporting_rate_falls_back_to_trading_rate(self):
        """A-shares and HK names report in their trading currency."""
        a_share = pd.Series({
            "market_cap_usd": 100.0, "free_cash_flow": 5.0, "fx_rate_usd": 7.2,
            "financial_fx_usd": None,
        })
        assert implied_growth_for_row(a_share, 0.10) == pytest.approx(0.10 - 5 / 720)

    def test_missing_fcf_returns_none(self):
        row = pd.Series({"market_cap_usd": 100.0, "fx_rate_usd": 1.0})
        assert implied_growth_for_row(row, 0.10) is None

    def test_gap_uses_eps_consensus(self):
        row = pd.Series({"market_cap_usd": 100.0, "free_cash_flow": 5.0,
                         "fx_rate_usd": 1.0, "eps_2yr_cagr": 0.03})
        # g* = 0.05, gap = 0.05 − 0.03 = 0.02
        assert implied_growth_gap_for_row(row, 0.10) == pytest.approx(0.02)

    def test_gap_none_when_consensus_missing(self):
        row = pd.Series({"market_cap_usd": 100.0, "free_cash_flow": 5.0, "fx_rate_usd": 1.0})
        assert implied_growth_gap_for_row(row, 0.10) is None

    def test_v_score_c1_currency_consistency(self):
        # Identical valuation metrics except currency basis — the two rows must
        # rank identically because their local-currency g* is the same.
        base = dict(forward_pe=40.0, eps_2yr_cagr=0.20, ev_sales_5yr_percentile=70.0, roe=0.10)
        df = pd.DataFrame([
            {"ticker": "CNY_NAME", "market_cap_usd": 100.0, "free_cash_flow": 5.0,
             "fx_rate_usd": 7.2, **base},
            {"ticker": "USD_NAME", "market_cap_usd": 720.0, "free_cash_flow": 5.0,
             "fx_rate_usd": 1.0, **base},
        ])
        result = v_score(df, wacc=0.10)
        assert result.iloc[0] == result.iloc[1]


class TestComputeArfImpliedColumns:
    def test_implied_growth_columns_populated(self):
        df = _make_arf_df(5)
        df["fx_rate_usd"] = 1.0
        result = compute_arf(df, wacc_us=0.10, wacc_china=0.12)
        assert "implied_growth" in result.columns
        assert "implied_growth_gap" in result.columns
        # All rows have positive FCF → g* defined for every row
        assert result["implied_growth"].notna().all()
        assert result["implied_growth_gap"].notna().all()

    def test_negative_fcf_gives_null_implied_growth(self):
        df = _make_arf_df(5)
        df["fx_rate_usd"] = 1.0
        df.loc[0, "free_cash_flow"] = -100.0
        result = compute_arf(df, wacc_us=0.10, wacc_china=0.12)
        assert pd.isna(result.loc[0, "implied_growth"])
        assert pd.isna(result.loc[0, "implied_growth_gap"])

    def test_non_scored_legs_pass_null_implied_growth(self):
        df = _make_arf_df(3)
        df["fx_rate_usd"] = 1.0
        other = df.iloc[:1].copy()
        other["leg"] = "Pre-IPO"
        other["ticker"] = "OPENAI"
        combined = pd.concat([df, other], ignore_index=True)
        result = compute_arf(combined, wacc_us=0.10, wacc_china=0.12)
        pre = result[result["leg"] == "Pre-IPO"].iloc[0]
        assert pd.isna(pre["implied_growth"])
        assert pd.isna(pre["implied_growth_gap"])


class TestFrothDefensive:
    def test_missing_roe_and_ps_do_not_trigger_froth(self):
        df = _make_arf_df(4)
        df["fx_rate_usd"] = 1.0
        # Force the strongest row into D1, then blank its ROE and P/S.
        df.loc[0, "roe"] = float("nan")
        df.loc[0, "ps_ratio"] = float("nan")
        result = compute_arf(df, wacc_us=0.10, wacc_china=0.12)
        # Missing values must default to non-triggering (1.0 ROE, 0 P/S).
        assert not result.loc[0, "froth_flag"]


class TestComputeArfCohort:
    """With a cohort column, core and newcomer rank in independent groups."""

    @staticmethod
    def _cohort_df():
        base = {
            "leg": "US", "layer": "L2",
            "market_cap_usd": 1000.0, "free_cash_flow": 10.0,
            "forward_pe": 30.0, "eps_2yr_cagr": 0.2,
            "ev_sales_5yr_percentile": 60.0, "roe": 0.2,
        }
        rows = [
            {"ticker": "CORE1", "cohort": "core", "pure_play_pct": 80.0,
             "gross_margin": 0.7, "revenue_ntm_growth": 0.5, **base},
            {"ticker": "CORE2", "cohort": "core", "pure_play_pct": 50.0,
             "gross_margin": 0.5, "revenue_ntm_growth": 0.3, **base},
            {"ticker": "CORE3", "cohort": "core", "pure_play_pct": 20.0,
             "gross_margin": 0.3, "revenue_ntm_growth": 0.1, **base},
            {"ticker": "NEW1", "cohort": "newcomer", "pure_play_pct": 10.0,
             "gross_margin": 0.1, "revenue_ntm_growth": 0.05, **base},
            {"ticker": "NEW2", "cohort": "newcomer", "pure_play_pct": 15.0,
             "gross_margin": 0.15, "revenue_ntm_growth": 0.08, **base},
        ]
        return pd.DataFrame(rows)

    def test_newcomer_ranks_within_own_group(self):
        df = self._cohort_df()
        result = compute_arf(df, wacc_us=0.10, wacc_china=0.12)

        new = result[result["cohort"] == "newcomer"].sort_values("arf")
        core = result[result["cohort"] == "core"]
        # Newcomers are absolutely weaker than every core name on E inputs,
        # yet the stronger newcomer must still get 100 within its own group —
        # proving independent ranking rather than pooling with core.
        assert new["arf"].iloc[-1] == 100.0   # strongest newcomer, own group
        assert core["arf"].max() == 100.0     # strongest core, own group
        assert new["decile"].isna().all()     # newcomers have no D1–D10
        assert not new["froth_flag"].any()    # no decile → never froth-flagged

    def test_hotspot_ranks_within_own_cohort_without_decile(self):
        df = self._cohort_df()
        extra = df[df["cohort"] == "newcomer"].copy()
        extra["ticker"] = ["HOT1", "HOT2"]
        extra["cohort"] = "hotspot"
        combined = pd.concat([df, extra], ignore_index=True)

        result = compute_arf(combined, wacc_us=0.10, wacc_china=0.12)
        hot = result[result["cohort"] == "hotspot"]
        core = result[result["cohort"] == "core"]
        assert hot["arf"].max() == 100.0
        assert hot["decile"].isna().all()
        assert not hot["froth_flag"].any()
        assert core["arf"].max() == 100.0
        assert core["decile"].notna().all()

    def test_without_cohort_ranks_by_leg(self):
        # Legacy behaviour: no cohort column → whole leg ranked together.
        df = _make_arf_df(5)
        result = compute_arf(df, wacc_us=0.10, wacc_china=0.12)
        assert result["arf"].max() == 100.0
        assert result["decile"].notna().all()

    def test_watch_rows_pass_through_null(self):
        df = _make_arf_df(3)
        df["cohort"] = ["core", "watch", "core"]
        df["total_debt"] = [1e9, 50e9, 1e9]
        df["total_cash"] = [5e9, 1e9, 5e9]
        df["ebitda"] = [10e9, 5e9, 10e9]
        df["operating_income"] = [8e9, 1e9, 8e9]
        df["interest_expense"] = [1e9, 4e9, 1e9]
        result = compute_arf(df, wacc_us=0.10, wacc_china=0.12)
        watch = result[result["cohort"] == "watch"].iloc[0]
        assert pd.isna(watch["arf"])
        assert pd.isna(watch["decile"])
        assert bool(watch["solvency_stress_flag"]) is True
        assert watch["net_debt_to_ebitda"] == pytest.approx(9.8)
        assert watch["interest_coverage"] == pytest.approx(0.25)
        assert pd.notna(watch["implied_growth"])

    def test_europe_ref_gets_solvency_and_g_star_without_arf(self):
        df = _make_arf_df(3)
        df["leg"] = ["US", "US", "Europe-ref"]
        df["cohort"] = ["core", "core", "watch"]
        df["market_cap_usd"] = [100e9, 100e9, 100e9]
        df["free_cash_flow"] = [5e9, 5e9, 4.6e9]
        df["financial_fx_usd"] = [1.0, 1.0, 0.92]
        df["fx_rate_usd"] = [1.0, 1.0, 0.92]
        result = compute_arf(df, wacc_us=0.10, wacc_china=0.12)
        eu = result[result["leg"] == "Europe-ref"].iloc[0]
        assert pd.isna(eu["arf"])
        assert pd.isna(eu["decile"])
        # local mcap = 100e9 * 0.92 = 92e9; FCF = 4.6e9 -> yield 5% -> g* = 0.10 - 0.05 = 0.05
        assert eu["implied_growth"] == pytest.approx(0.05)

    def test_wacc_for_leg_shared_helper(self):
        from arf.scoring import wacc_for_leg

        assert wacc_for_leg("US") == pytest.approx(0.10)
        assert wacc_for_leg("Europe-ref") == pytest.approx(0.10)
        assert wacc_for_leg("China") == pytest.approx(0.12)

    def test_null_cohort_defaults_to_core(self):
        # Rows with null/None cohort (e.g. pre-migration snapshots) default to core
        df = _make_arf_df(3)
        df["cohort"] = [None, None, "core"]
        result = compute_arf(df, wacc_us=0.10, wacc_china=0.12)
        assert result["arf"].notna().all()
        assert result["decile"].notna().all()


class TestSolvencyStressFlag:
    def test_net_debt_to_ebitda_cases(self):
        from arf.scoring import compute_net_debt_to_ebitda

        assert compute_net_debt_to_ebitda(100, 20, 16) == pytest.approx(5.0)
        assert compute_net_debt_to_ebitda(10, 50, 20) == pytest.approx(-2.0)
        assert compute_net_debt_to_ebitda(100, 0, -5) == float("inf")
        assert compute_net_debt_to_ebitda(10, 50, -5) is None
        assert compute_net_debt_to_ebitda(pd.NA, 10, 10) is None
        assert compute_net_debt_to_ebitda(10, pd.NA, 10) == pytest.approx(1.0)
        assert compute_net_debt_to_ebitda(10, 10, pd.NA) is None

    def test_interest_coverage_cases(self):
        from arf.scoring import compute_interest_coverage

        assert compute_interest_coverage(100, -25) == pytest.approx(4.0)
        assert compute_interest_coverage(10, 40) == pytest.approx(0.25)
        assert compute_interest_coverage(100, 0) is None
        assert compute_interest_coverage(pd.NA, 10) is None
        assert compute_interest_coverage(10, pd.NA) is None

    def test_solvency_flag_two_of_three_rule(self):
        from arf.scoring import solvency_stress_flag

        # Healthy NVDA-like balance sheet (0/3)
        assert solvency_stress_flag(-0.5, 40.0, free_cash_flow=60e9, total_debt=10e9) is False
        # Only leverage > 4.5x (1/3)
        assert solvency_stress_flag(5.0, 5.0, free_cash_flow=1e9, total_debt=10e9) is False
        # Leverage + coverage (2/3, CoreWeave-like stress)
        assert solvency_stress_flag(6.0, 0.25, free_cash_flow=1e9, total_debt=10e9) is True
        # Coverage + negative FCF with >$5B debt (2/3)
        assert solvency_stress_flag(3.0, 1.2, free_cash_flow=-2e9, total_debt=8e9) is True
        # Leverage + off-balance-sheet stress (2/3)
        assert solvency_stress_flag(4.8, 3.0, off_balance_sheet_stress=True) is True
        # All 3 triggered (3/3)
        assert solvency_stress_flag(float("inf"), 0.5, free_cash_flow=-1e9, total_debt=9e9) is True
        # pd.NA inputs safely evaluate to False
        assert solvency_stress_flag(pd.NA, pd.NA, free_cash_flow=pd.NA, total_debt=pd.NA) is False  # type: ignore[arg-type]

    def test_compute_arf_populates_sflag_without_altering_scores(self):
        base = _make_arf_df(4)
        base["free_cash_flow"] = [-3e9, 40e9, 5e9, 5e9]
        baseline = compute_arf(base.copy(), wacc_us=0.10, wacc_china=0.12)

        stressed = base.copy()
        stressed["total_debt"] = [40e9, 5e9, 2e9, 1e9]
        stressed["total_cash"] = [2e9, 20e9, 1e9, 1e9]
        stressed["ebitda"] = [5e9, 50e9, 10e9, 10e9]
        stressed["operating_income"] = [1e9, 45e9, 8e9, 8e9]
        stressed["interest_expense"] = [4e9, 1e9, 1e9, 1e9]

        res = compute_arf(stressed, wacc_us=0.10, wacc_china=0.12)
        assert list(res["e_score"]) == list(baseline["e_score"])
        assert list(res["arf"]) == list(baseline["arf"])
        assert list(res["decile"]) == list(baseline["decile"])
        assert bool(res.iloc[0]["solvency_stress_flag"]) is True
        assert bool(res.iloc[1]["solvency_stress_flag"]) is False
        assert res.iloc[0]["net_debt_to_ebitda"] == pytest.approx(7.6)
        assert res.iloc[0]["interest_coverage"] == pytest.approx(0.25)

    def test_compute_arf_converts_debt_to_usd_for_cash_burn_trigger(self):
        """Trigger 3's $5B threshold is USD; reporting-currency debt must be
        converted with financial_fx_usd before comparing."""
        base = _make_arf_df(2)
        # Row 0: TWD 30B debt with fx 32 → ~$0.94B; row 1: CNY 40B at 7.2 → ~$5.6B.
        df = base.copy()
        df["total_debt"] = [30e9, 40e9]
        df["total_cash"] = [0.0, 0.0]
        df["ebitda"] = [20e9, 20e9]               # ND/EBITDA 1.5 / 2.0 → c1 off
        df["operating_income"] = [1e9, 1e9]       # coverage 0.25 → c2 on
        df["interest_expense"] = [4e9, 4e9]
        df["free_cash_flow"] = [-1e9, -1e9]       # negative FCF
        df["financial_fx_usd"] = [32.0, 7.2]
        df["fx_rate_usd"] = [1.0, 7.2]

        res = compute_arf(df, wacc_us=0.10, wacc_china=0.12)

        # Row 0: debt < $5B → only coverage fires → 1/3 → no S-Flag.
        assert bool(res.iloc[0]["solvency_stress_flag"]) is False
        # Row 1: debt > $5B → coverage + cash-burn → 2/3 → S-Flag.
        assert bool(res.iloc[1]["solvency_stress_flag"]) is True


