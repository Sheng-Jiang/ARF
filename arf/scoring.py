import math

import numpy as np
import pandas as pd

# Layer numeric values for E_score (higher = more AI-pure in this cycle)
_LAYER_VALUES: dict[str, float] = {
    "L5": 5.0,  # Apps
    "L4": 5.0,  # Models
    "L2": 4.0,  # Chips
    "L3": 3.0,  # Infra
    "L1": 2.0,  # Energy
}

_GROWTH_CAP = 2.0  # 200% — Cambricon guard


def wacc_for_leg(leg: object, wacc_us: float = 0.10, wacc_china: float = 0.12) -> float:
    """Authoritative cost of capital / WACC per universe leg.

    China uses 12%; US and Europe-ref both use 10%.
    """
    return wacc_china if str(leg or "").strip() == "China" else wacc_us


# NOTE: z_score/winsorize are retained as tested utilities from the PRD's
# original flow ("z-score → winsorize ±3σ → percentile-rank"). They are NOT
# applied inside e_score()/v_score(): percentile_rank() is invariant to
# monotone transforms, so standardising first is a no-op for rankings. Keep
# them for analytical use / future non-percentile score variants.
def z_score(s: pd.Series) -> pd.Series:
    """Compute z-score, treating NaN as missing. Constant series → all zeros."""
    std = s.std(ddof=1)
    if std == 0 or (math.isnan(std) and s.notna().sum() <= 1):
        return s.where(s.isna(), 0.0)
    return (s - s.mean()) / std


def winsorize(s: pd.Series, sigma: float = 3.0) -> pd.Series:
    """Clip values to [mean ± sigma * std]."""
    mu = s.mean()
    std = s.std(ddof=1)
    if std == 0 or math.isnan(std):
        return s.copy()
    return s.clip(lower=mu - sigma * std, upper=mu + sigma * std)


def percentile_rank(s: pd.Series) -> pd.Series:
    """Map values to 0–100 percentile ranks. NaN → NaN, excluded from calculation."""
    result = s.copy().astype(float)
    valid_mask = s.notna()
    if valid_mask.sum() == 0:
        return result
    valid = s[valid_mask]
    ranks = valid.rank(method="average", pct=True) * 100.0
    result[valid_mask] = ranks
    return result


def reverse_dcf(price: float, fcf: float, wacc: float) -> float | None:
    """Solve Gordon Growth for implied perpetual growth rate.

    g* = wacc − FCF / price  (derived from P = FCF / (wacc − g))
    Returns None when inputs make the calculation undefined.
    """
    if price <= 0 or fcf < 0:
        return None
    return wacc - fcf / price


def implied_growth_gap(
    price: float,
    fcf: float,
    wacc: float,
    consensus_cagr: float,
) -> float | None:
    """Return g* − consensus_cagr, or None if reverse_dcf is undefined."""
    g_star = reverse_dcf(price, fcf, wacc)
    if g_star is None:
        return None
    return g_star - consensus_cagr


def _valid_fx(value: object) -> float | None:
    if pd.isna(value):
        return None
    try:
        fx = float(value)
    except (TypeError, ValueError):
        return None
    return fx if fx > 0 else None


def _local_market_cap(row: pd.Series) -> float | None:
    """Market cap in the currency the financial statements are reported in.

    ``market_cap_usd`` comes from yfinance/Baostock converted to USD, while
    ``free_cash_flow`` for A-shares/HK names is in CNY/HKD — mixing the two in
    the Gordon Growth formula (P = FCF / (wacc − g)) biases g* by the FX rate.

    The conversion must use the *reporting* currency, not the trading one.
    ADRs are the case that separates them: BABA/BIDU/PDD/GDS/VNET trade in USD
    (``fx_rate_usd`` = 1.0) but report in CNY, and TSM trades in USD but
    reports in TWD — using the trading rate there leaves the market cap in USD
    against a CNY/TWD FCF, inflating the FCF yield ~7x (~32x for TSM) and
    driving g* sharply negative for the largest names in the China leg.

    Falls back to ``fx_rate_usd`` when the reporting rate is absent (A-shares
    and HK names report in their trading currency), then to 1.0.
    """
    mkt_cap = row.get("market_cap_usd")
    if pd.isna(mkt_cap):
        return None
    fx = (
        _valid_fx(row.get("financial_fx_usd"))
        or _valid_fx(row.get("fx_rate_usd"))
        or 1.0
    )
    return float(mkt_cap) * fx


def implied_growth_for_row(row: pd.Series, wacc: float) -> float | None:
    """Reverse-DCF implied perpetual growth g* for one snapshot row.

    Uses the local-currency market cap so units match local-currency FCF
    (see :func:`_local_market_cap`). Returns None when undefined (negative FCF
    or missing inputs) — the same gate as V_score component C1.
    """
    mkt_cap_local = _local_market_cap(row)
    fcf = row.get("free_cash_flow")
    if mkt_cap_local is None or pd.isna(fcf):
        return None
    return reverse_dcf(mkt_cap_local, float(fcf), wacc)


def implied_growth_gap_for_row(row: pd.Series, wacc: float) -> float | None:
    """g* − consensus growth (``eps_2yr_cagr`` proxy), or None when undefined.

    ``eps_2yr_cagr`` is the only consensus-growth field currently available;
    for US/HK names it is 1yr forward EPS growth, for A-shares net-income YoY.
    """
    g_star = implied_growth_for_row(row, wacc)
    consensus = row.get("eps_2yr_cagr")
    if g_star is None or pd.isna(consensus):
        return None
    return g_star - float(consensus)


# ── E_score ───────────────────────────────────────────────────────────────────

def e_score(df: pd.DataFrame) -> pd.Series:
    """Compute AI Exposure sub-score (0–100) via percentile rank within df.

    Required columns: ticker, layer, pure_play_pct, gross_margin,
                       revenue_ntm_growth
    """
    df = df.copy()

    # Layer component (30%)
    df["_layer_val"] = df["layer"].map(_LAYER_VALUES).fillna(2.0)
    layer_norm = df["_layer_val"] / 5.0 * 100.0  # 0–100

    # Pure-play % component (40%)
    pure_play = df["pure_play_pct"].clip(0, 100)

    # Supply-chain criticality proxy: gross_margin (20%)
    # gross_margin in [0,1] → scale to 0–100
    criticality = (df["gross_margin"].clip(0, 1) * 100.0).fillna(0.0)

    # Forward AI revenue growth component (10%) — cap at 200%
    growth_raw = df["revenue_ntm_growth"].fillna(0.0).clip(0, _GROWTH_CAP)
    growth_norm = (growth_raw / _GROWTH_CAP) * 100.0  # 0–100

    composite = (
        0.30 * layer_norm
        + 0.40 * pure_play
        + 0.20 * criticality
        + 0.10 * growth_norm
    )

    return percentile_rank(composite)


# ── V_score ───────────────────────────────────────────────────────────────────

def _peg_ratio(forward_pe: float | None, eps_2yr_cagr: float | None) -> float | None:
    """Compute PEG; return None if inputs are missing or zero growth."""
    if forward_pe is None or eps_2yr_cagr is None:
        return None
    if math.isnan(forward_pe) or math.isnan(eps_2yr_cagr):
        return None
    if eps_2yr_cagr <= 0:
        return None
    raw = forward_pe / (eps_2yr_cagr * 100.0)  # growth in %, e.g. 20% → 20
    return min(raw, 5.0)  # cap at 5


def v_score(df: pd.DataFrame, wacc: float = 0.10) -> pd.Series:
    """Compute Valuation Stretch sub-score (0–100) via percentile rank within df.

    Required columns: ticker, price, free_cash_flow,
                       forward_pe, eps_2yr_cagr, ev_sales_5yr_percentile, roe

    Component 1 uses the reverse-DCF implied perpetual growth rate (g*).
    Higher g* means market prices near-WACC perpetual growth = more stretched.
    """
    df = df.copy()

    # Component 1: Reverse-DCF implied g* (higher → closer to WACC → more stretched)
    # Uses local-currency market cap with local-currency FCF so units match in
    # the Gordon Growth formula (see _local_market_cap) — A-share/HK FCF is in
    # CNY/HKD while market_cap_usd is USD; mixing them biases g* by the FX rate.
    gaps = pd.Series(index=df.index, dtype=float)
    for i, row in df.iterrows():
        mkt_cap_local = _local_market_cap(row)
        fcf = row.get("free_cash_flow")
        if mkt_cap_local is None or pd.isna(fcf):
            gaps[i] = float("nan")
        else:
            g_star = reverse_dcf(mkt_cap_local, float(fcf), wacc)
            gaps[i] = g_star if g_star is not None else float("nan")

    # Component 2: PEG-like ratio (higher → more stretched)
    pegs = pd.Series(index=df.index, dtype=float)
    for i, row in df.iterrows():
        peg = _peg_ratio(
            row.get("forward_pe") if not _is_nan(row.get("forward_pe")) else None,
            row.get("eps_2yr_cagr") if not _is_nan(row.get("eps_2yr_cagr")) else None,
        )
        pegs[i] = peg if peg is not None else float("nan")

    # Component 3: EV/Sales 5-year percentile (already 0–100, higher → more stretched)
    ev_pct = pd.to_numeric(df["ev_sales_5yr_percentile"], errors="coerce")

    # Rank each component within the group, then average available components
    c1 = percentile_rank(gaps)
    c2 = percentile_rank(pegs)
    c3 = percentile_rank(ev_pct)

    component_stack = pd.concat([c1, c2, c3], axis=1)
    component_stack.columns = ["c1", "c2", "c3"]
    raw_v = component_stack.mean(axis=1, skipna=True)

    # Fallback for pure story stocks with negative FCF, negative PE, and no 5yr history.
    # We rank them by their raw EV/Sales multiple so they still receive a v_score.
    if "ev_sales" in df.columns:
        ev_sales = pd.to_numeric(df["ev_sales"], errors="coerce")
        c_fallback = percentile_rank(ev_sales)
        raw_v = raw_v.fillna(c_fallback)

    # Quality adjustment: subtract (ROE − wacc) normalized to ±20 points
    roe = pd.to_numeric(df["roe"], errors="coerce")
    roe_adj_raw = (roe - wacc) / 1.0  # normalizer: 100% ROE swing = 100 pts
    roe_adj = roe_adj_raw.fillna(0.0).clip(-0.20, 0.20) * 100.0  # ±20 pts
    adjusted = (raw_v - roe_adj).clip(0, 100)

    return percentile_rank(adjusted)


def _is_nan(x: object) -> bool:
    try:
        return math.isnan(float(x))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return True


def _num_or(value: object, default: float) -> float:
    """Coerce ``value`` to float, returning ``default`` when null/NA/non-numeric.

    Unlike ``value or default``, this treats ``0.0`` as a real value and
    tolerates ``pd.NA`` without raising ``TypeError: boolean value of NA``.
    """
    try:
        if pd.isna(value):
            return default
    except (TypeError, ValueError):
        return default
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


# ── ARF combination ───────────────────────────────────────────────────────────

def decile_assignment(arf_value: float) -> int:
    """Map ARF 0–100 to decile 1 (top) – 10 (bottom)."""
    if arf_value >= 90:
        return 1
    return 10 - int(arf_value // 10)


def froth_flag(
    decile: int,
    roe: float,
    cost_of_equity: float,
    ps_ratio: float,
) -> bool:
    """True iff D1 AND ROE < cost_of_equity AND P/S > 25."""
    return decile == 1 and roe < cost_of_equity and ps_ratio > 25


def _opt_float(value: object) -> float | None:
    """Coerce value to finite float, or None when null/NA/non-numeric."""
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        return None
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def compute_net_debt_to_ebitda(
    total_debt: object,
    total_cash: object,
    ebitda: object,
) -> float | None:
    """(Total Debt − Total Cash) / EBITDA; returns +inf for positive net debt on EBITDA ≤ 0."""
    debt = _opt_float(total_debt)
    ebitda_f = _opt_float(ebitda)
    if debt is None or ebitda_f is None:
        return None
    cash = _opt_float(total_cash) or 0.0
    net_debt = debt - cash
    if ebitda_f > 0:
        return net_debt / ebitda_f
    if net_debt > 0:
        return float("inf")
    return None


def compute_interest_coverage(
    operating_income: object,
    interest_expense: object,
) -> float | None:
    """GAAP Operating Income / |Interest Expense|; None when missing or zero interest."""
    op_inc = _opt_float(operating_income)
    int_exp = _opt_float(interest_expense)
    if op_inc is None or int_exp is None or abs(int_exp) <= 0:
        return None
    return op_inc / abs(int_exp)


def _reporting_to_usd(row: pd.Series, value: object) -> float | None:
    """Convert a reporting-currency amount on ``row`` to USD.

    Uses the reporting-currency rate (``financial_fx_usd``) — the same basis
    as ``_local_market_cap`` — then falls back to the trading rate, then 1.0.
    """
    amount = _opt_float(value)
    if amount is None:
        return None
    fx = (
        _valid_fx(row.get("financial_fx_usd"))
        or _valid_fx(row.get("fx_rate_usd"))
        or 1.0
    )
    return amount / fx


def solvency_stress_flag(
    net_debt_to_ebitda: float | None,
    interest_coverage: float | None,
    free_cash_flow: object = None,
    total_debt: object = None,
    off_balance_sheet_stress: bool = False,
) -> bool:
    """True iff at least 2 of 3 Eco-Mesh solvency stress triggers fire:

    1. Net Debt / EBITDA > 4.5×
    2. Operating Income / Interest Expense < 2.0×
    3. Off-balance-sheet SPV/RVG stress (manual flag), OR negative FCF with >$5B debt

    ``total_debt`` must be in USD — the $5B threshold is a USD amount. Callers
    with reporting-currency debt (TWD/CNY/HKD) convert first; see ``compute_arf``.
    """
    c1 = (
        net_debt_to_ebitda is not None
        and not pd.isna(net_debt_to_ebitda)
        and net_debt_to_ebitda > 4.5
    )
    c2 = (
        interest_coverage is not None
        and not pd.isna(interest_coverage)
        and interest_coverage < 2.0
    )
    fcf = _opt_float(free_cash_flow)
    debt = _opt_float(total_debt)
    c3 = bool(off_balance_sheet_stress) or (
        fcf is not None and fcf < 0 and debt is not None and debt > 5e9
    )
    return (int(c1) + int(c2) + int(c3)) >= 2


def _populate_solvency_columns(sub_df: pd.DataFrame) -> None:
    """Populate net_debt_to_ebitda, interest_coverage, and solvency_stress_flag in place.

    Safe on sparse/Pre-IPO rows where balance-sheet columns are missing or NULL
    (ratios remain None and solvency_stress_flag evaluates to False).
    """
    nd_list: list[float | None] = []
    cov_list: list[float | None] = []
    sflag_list: list[bool] = []
    for _, row in sub_df.iterrows():
        nd_raw = compute_net_debt_to_ebitda(
            row.get("total_debt"), row.get("total_cash"), row.get("ebitda")
        )
        cov = compute_interest_coverage(
            row.get("operating_income"), row.get("interest_expense")
        )
        obs = row.get("off_balance_sheet_stress", False)
        sflag = solvency_stress_flag(
            nd_raw,
            cov,
            free_cash_flow=row.get("free_cash_flow"),
            # Trigger 3 compares debt against a USD threshold, while
            # total_debt is stored in the reporting currency.
            total_debt=_reporting_to_usd(row, row.get("total_debt")),
            off_balance_sheet_stress=bool(obs) if pd.notna(obs) else False,
        )
        nd_list.append(nd_raw if (nd_raw is not None and math.isfinite(nd_raw)) else None)
        cov_list.append(cov if (cov is not None and math.isfinite(cov)) else None)
        sflag_list.append(sflag)
    sub_df["net_debt_to_ebitda"] = nd_list
    sub_df["interest_coverage"] = cov_list
    sub_df["solvency_stress_flag"] = sflag_list


def compute_arf(
    df: pd.DataFrame,
    wacc_us: float = 0.10,
    wacc_china: float = 0.12,
) -> pd.DataFrame:
    """Compute E_score, V_score, ARF, decile, and froth_flag per row.

    Legs are scored separately (US and China). When the input carries a
    ``cohort`` column, each (leg, cohort) group is ranked independently —
    core names produce the D1–D10 main board, newcomers rank within their own
    small group and get no decile (they have their own leaderboard). Without
    the column (legacy data / unit tests), the whole leg is ranked as before.
    Pre-IPO, watchlist, and Europe-ref rows pass through with null ARF while
    still receiving deterministic solvency (S-Flag) and reverse-DCF g* metrics.

    Required input columns: all columns needed by e_score() and v_score(),
    plus: leg, roe, ps_ratio (for froth flag).
    """
    df = df.copy()
    result_frames = []

    use_cohort = "cohort" in df.columns
    groups: list[tuple[str, str | None, pd.Series]] = []
    for leg_name in ("US", "China"):
        if use_cohort:
            cohort_series = df["cohort"].fillna("core")
            for cohort in ("core", "newcomer", "hotspot"):
                mask = (df["leg"] == leg_name) & (cohort_series == cohort)
                if mask.sum() == 0:
                    continue
                groups.append((leg_name, cohort, mask))
        else:
            mask = df["leg"] == leg_name
            if mask.sum() == 0:
                continue
            groups.append((leg_name, None, mask))

    for leg_name, cohort, mask in groups:
        leg_df = df[mask].copy()
        wacc = wacc_us if leg_name == "US" else wacc_china

        e = e_score(leg_df)
        v = v_score(leg_df, wacc=wacc)

        # Geometric mean → raw ARF
        arf_raw = np.sqrt(e * v)

        # Final percentile rank within leg
        arf_final = percentile_rank(arf_raw)

        leg_df["e_score"] = e.values
        leg_df["v_score"] = v.values
        leg_df["arf"] = arf_final.values
        if cohort in ("newcomer", "hotspot"):
            # Newcomers & market hotspots rank within their own cohort; no D1–D10 decile
            # so the core main board and Bubble Thermometer stay pure.
            leg_df["decile"] = None
        else:
            leg_df["decile"] = leg_df["arf"].apply(
                lambda x: decile_assignment(x) if pd.notna(x) else None
            )

        # Reverse-DCF implied growth + gap vs consensus (local-currency basis,
        # same g* as V_score C1). Feeds the thermometer's median growth-gap line.
        # Default args bind the per-leg wacc into the lambdas (B023).
        leg_df["implied_growth"] = leg_df.apply(
            lambda r, w=wacc: implied_growth_for_row(r, w), axis=1
        )
        leg_df["implied_growth_gap"] = leg_df.apply(
            lambda r, w=wacc: implied_growth_gap_for_row(r, w), axis=1
        )

        _wacc = wacc_us if leg_name == "US" else wacc_china
        def _froth(row: pd.Series, w: float = _wacc) -> bool:
            d = row.get("decile")
            if pd.isna(d):
                return False
            return froth_flag(
                int(d),
                _num_or(row.get("roe"), 1.0),
                w,
                _num_or(row.get("ps_ratio"), 0.0),
            )

        leg_df["froth_flag"] = leg_df.apply(_froth, axis=1)

        # Deterministic Eco-Mesh Solvency Stress Flag (S-Flag): never alters
        # E_score, V_score, ARF, decile, or froth_flag.
        _populate_solvency_columns(leg_df)
        result_frames.append(leg_df)

    # Non-scored rows pass through (Pre-IPO, watchlist, Europe-ref, unknown cohorts).
    # Core/newcomer rankings stay untouched; solvency & reverse-DCF g* still compute.
    if use_cohort:
        cohort_series = df["cohort"].fillna("core")
        other_mask = ~(
            df["leg"].isin(["US", "China"])
            & cohort_series.isin(["core", "newcomer", "hotspot"])
        )
    else:
        other_mask = ~df["leg"].isin(["US", "China"])
    if other_mask.any():
        other_df = df[other_mask].copy()
        for col in ("e_score", "v_score", "arf", "decile", "froth_flag"):
            other_df[col] = None
        is_public_other = other_df["leg"] != "Pre-IPO"
        other_df["implied_growth"] = other_df.apply(
            lambda r, wu=wacc_us, wc=wacc_china: (
                None
                if r.get("leg") == "Pre-IPO"
                else implied_growth_for_row(r, wacc_for_leg(r.get("leg"), wu, wc))
            ),
            axis=1,
        )
        other_df["implied_growth_gap"] = other_df.apply(
            lambda r, wu=wacc_us, wc=wacc_china: (
                None
                if r.get("leg") == "Pre-IPO"
                else implied_growth_gap_for_row(r, wacc_for_leg(r.get("leg"), wu, wc))
            ),
            axis=1,
        )
        for col in ("net_debt_to_ebitda", "interest_coverage"):
            other_df[col] = None
        other_df["solvency_stress_flag"] = False
        if is_public_other.any():
            pub_df = other_df.loc[is_public_other].copy()
            _populate_solvency_columns(pub_df)
            for col in ("net_debt_to_ebitda", "interest_coverage", "solvency_stress_flag"):
                other_df.loc[is_public_other, col] = pub_df[col].values
        result_frames.append(other_df)

    if not result_frames:
        return df

    return pd.concat(result_frames, ignore_index=True)
