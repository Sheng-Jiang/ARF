"""泡沫温度计 — 跨快照的泡沫数量与D1个股历史趋势。"""
import math

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

from webapp.data import load_snapshot, load_thermometer_series
from webapp.mobile import inject_mobile_css, show_plotly
from webapp.ui import render_research_synthesis, render_sidebar, tr


def _is_true(val: object) -> bool:
    """Safely coerce a nullable Pandas/DuckDB boolean (tolerating pd.NA/None)."""
    try:
        return bool(val) if pd.notna(val) else False
    except (TypeError, ValueError):
        return False


def _fmt_int(val: object) -> str:
    if val is None or pd.isna(val):
        return "—"
    return str(int(val))


def _fmt_pct(val: object, decimals: int = 1, *, scale: float = 1.0) -> str:
    if val is None or pd.isna(val):
        return "—"
    return f"{float(val) * scale:.{decimals}f}%"


def _fmt_multiple(val: object, decimals: int = 1) -> str:
    if val is None or pd.isna(val):
        return "—"
    num = float(val)
    if math.isinf(num):
        return "-∞" if num < 0 else "∞"
    if math.isnan(num):
        return "—"
    return f"{num:.{decimals}f}×"


def _fmt_text(val: object) -> str:
    if val is None or pd.isna(val):
        return "—"
    text = str(val).strip()
    return text if text else "—"

st.set_page_config(
    page_title=tr("ARF — 宏观政体与温度计", "ARF — Regime & Thermometer"),
    layout="wide",
)

inject_mobile_css()

# Legend below the plot so its wrapped rows never collide with the title/toolbar.
_LEGEND_BELOW = dict(orientation="h", yanchor="top", y=-0.25, xanchor="left", x=0, font=dict(size=11))

st.title(tr("宏观政体与温度计", "Regime & Thermometer"))
st.caption(
    tr(
        "AI估值泡沫的周度演变。多次运行数据管道后，趋势线将逐渐清晰。",
        "Weekly evolution of the AI valuation bubble. Trend lines will sharpen as the pipeline runs repeatedly.",
    )
)
st.caption(
    tr(
        "⚠️ 口径说明：2026-06-26 之前的快照为旧版小池（32只），之后为 73 只完整池——"
        "早期绝对泡沫计数与当前口径不可直接比较，趋势图跨过该日期时应谨慎解读。",
        "⚠️ Scope note: snapshots before 2026-06-26 use the old small pool (32 tickers); later snapshots "
        "use the full 73-ticker pool — early absolute froth counts are not directly comparable, so interpret "
        "trends across that date with caution.",
    )
)

as_of = render_sidebar()

thermo = load_thermometer_series()
us_thermo = thermo[thermo["leg"] == "US"].sort_values("as_of_date")
cn_thermo = thermo[thermo["leg"] == "China"].sort_values("as_of_date")

if thermo.empty:
    st.warning(
        tr(
            "暂无历史数据。请先至少运行一次数据管道。",
            "No historical data yet. Please run the data pipeline at least once.",
        )
    )
    st.stop()

# ── Chart 1: Froth Count Trend ────────────────────────────────────────────────
has_sflag = "count_solvency_stress" in thermo.columns
fig = go.Figure()

if not us_thermo.empty:
    # Absolute froth (no D1 restriction)
    fig.add_trace(go.Scatter(
        x=us_thermo["as_of_date"], y=us_thermo["count_absolute_froth"],
        name=tr("美股·绝对★", "US Leg · Absolute ★"), mode="lines+markers",
        line=dict(color="#d62728", width=3),
        marker=dict(size=8),
    ))
    # Relative froth (D1 restricted)
    fig.add_trace(go.Scatter(
        x=us_thermo["as_of_date"], y=us_thermo["count_froth"],
        name=tr("美股·相对(D1)", "US Leg · Relative (D1)"), mode="lines+markers",
        line=dict(color="#d62728", width=1.5, dash="dash"),
        marker=dict(size=6),
    ))
    # ARF >= 90 (D1 reference)
    fig.add_trace(go.Scatter(
        x=us_thermo["as_of_date"], y=us_thermo["count_arf_gte_90"],
        name=tr("美股·ARF≥90", "US Leg · ARF≥90"), mode="lines+markers",
        line=dict(color="#d62728", width=1, dash="dot"),
        marker=dict(size=4),
    ))
    if has_sflag:
        fig.add_trace(go.Scatter(
            x=us_thermo["as_of_date"], y=us_thermo["count_solvency_stress"],
            name=tr("美股·⚠ S-Flag", "US Leg · ⚠ S-Flag"), mode="lines+markers",
            line=dict(color="#7c3aed", width=2.5),
            marker=dict(size=7, symbol="diamond"),
        ))

if not cn_thermo.empty:
    # Absolute froth (no D1 restriction)
    fig.add_trace(go.Scatter(
        x=cn_thermo["as_of_date"], y=cn_thermo["count_absolute_froth"],
        name=tr("中股·绝对★", "China Leg · Absolute ★"), mode="lines+markers",
        line=dict(color="#e6a817", width=3),
        marker=dict(size=8),
    ))
    # Relative froth (D1 restricted)
    fig.add_trace(go.Scatter(
        x=cn_thermo["as_of_date"], y=cn_thermo["count_froth"],
        name=tr("中股·相对(D1)", "China Leg · Relative (D1)"), mode="lines+markers",
        line=dict(color="#e6a817", width=1.5, dash="dash"),
        marker=dict(size=6),
    ))
    # ARF >= 90 (D1 reference)
    fig.add_trace(go.Scatter(
        x=cn_thermo["as_of_date"], y=cn_thermo["count_arf_gte_90"],
        name=tr("中股·ARF≥90", "China Leg · ARF≥90"), mode="lines+markers",
        line=dict(color="#e6a817", width=1, dash="dot"),
        marker=dict(size=4),
    ))
    if has_sflag:
        fig.add_trace(go.Scatter(
            x=cn_thermo["as_of_date"], y=cn_thermo["count_solvency_stress"],
            name=tr("中股·⚠ S-Flag", "China Leg · ⚠ S-Flag"), mode="lines+markers",
            line=dict(color="#0ea5e9", width=2.5),
            marker=dict(size=7, symbol="diamond"),
        ))

fig.update_layout(
    xaxis_title=tr("日期", "Date"),
    yaxis=dict(
        title=tr("股票数量", "Number of Stocks"),
        rangemode="tozero",
        dtick=1,
        tickformat="d",
    ),
    hovermode="x unified",
    height=440,
    margin=dict(t=10, r=10, b=110, l=10),
    legend=_LEGEND_BELOW,
)
st.subheader(tr("ARF 绝对与相对泡沫个股数量趋势", "Trend in Absolute and Relative Froth Counts"))
show_plotly(fig)

st.markdown(tr("""
**温度计图解读（估值泡沫 vs 偿付压力双轨对照）：**

| 维度 | ★ Froth（估值拉伸） | ⚠ S-Flag（2/3 Eco-Mesh 偿付压力） |
| :--- | :--- | :--- |
| **风险来源** | 估值倍数的叙事透支，盈利尚未匹配价格 | 资产负债表与现金流脆弱性（与估值高低无关） |
| **触发规则** | `ROE < WACC`（美股 10% / 中股 12%）且 `P/S > 25`（相对版再加 `D1` / `ARF ≥ 90`） | 满足任意 **2/3**：`净债务/EBITDA > 4.5×`、`营业利润/利息支出 < 2.0×`、`FCF < 0` 且总债务 `> $5B`（或重大表外 SPV/RVG 压力） |
| **图中线型** | 红/黄实线（绝对★）、虚线（相对 D1） | 紫（美股）/ 天蓝（中股）实线 + 菱形标记 |
| **组合含义** | 仅有 ★ 多为股权融资驱动的高估值炒作 | 仅有 ⚠ 为低估值高杠杆承压；**★ + ⚠ 同时触发**为最高脆弱度 |

- **绝对泡沫数（红/黄实线）**：不受样本数量限制，真实反映全板块估值炒作的累积与出清程度。
- **相对泡沫数（红/黄虚线）**：受十分位定义限制（D1 占板块 10%），作为相对拉伸参考。
- **ARF ≥ 90（红/黄点线）**：每天固定为板块前 10% 的基准参考线。
""", """
**Reading the thermometer (valuation stretch vs solvency stress side by side):**

| Dimension | ★ Froth (Valuation Stretch) | ⚠ S-Flag (2-of-3 Eco-Mesh Solvency Stress) |
| :--- | :--- | :--- |
| **Risk source** | Multiple expansion running ahead of current profitability | Balance-sheet and funding fragility (independent of valuation) |
| **Trigger rule** | `ROE < WACC` (10% US / 12% China) AND `P/S > 25` (relative adds `D1` / `ARF ≥ 90`) | Any **2 of 3**: `Net Debt/EBITDA > 4.5×`, `Operating Income/Interest Expense < 2.0×`, or `FCF < 0` with debt `> $5B` (or material off-balance-sheet SPV/RVG stress) |
| **Plot style** | Red/gold solid (absolute ★) and dashed (relative D1) | Purple (US) / sky-blue (China) solid line with diamond markers |
| **Combined signal** | ★ only signals equity-funded narrative stretch | ⚠ only signals cheap-but-leveraged stress; **★ + ⚠ together** marks peak fragility |

- **Absolute froth count (red/gold solid line)**: unconstrained by sample size, capturing true build-up and clearing of valuation excess across each leg.
- **Relative froth count (red/gold dashed line)**: capped by the D1 decile definition (top 10% of the leg), serving as a relative stretch reference.
- **ARF ≥ 90 (red/gold dotted line)**: baseline reference line equal to the top 10% of each leg.
"""))

st.divider()

# ── Chart 2: Valuation Stretch & Growth Gap ──────────────────────────────────
fig2 = make_subplots(specs=[[{"secondary_y": True}]])

for leg_code, leg_df, color in [("US", us_thermo, "#d62728"), ("China", cn_thermo, "#e6a817")]:
    if not leg_df.empty:
        leg_label = tr("美股", "US Leg") if leg_code == "US" else tr("中股", "China Leg")
        # EV/Sales 5yr percentile (primary y-axis)
        fig2.add_trace(go.Scatter(
            x=leg_df["as_of_date"], y=leg_df["median_ev_sales_pct"],
            name=tr(f"{leg_label}·EV/S分位", f"{leg_label}·EV/S Percentile"), mode="lines+markers",
            line=dict(color=color, width=2),
            marker=dict(size=6),
        ), secondary_y=False)

        # Implied growth gap (secondary y-axis)
        fig2.add_trace(go.Scatter(
            x=leg_df["as_of_date"], y=leg_df["median_growth_gap_pct"],
            name=tr(f"{leg_label}·增长差值", f"{leg_label}·Growth Gap"), mode="lines+markers",
            line=dict(color=color, width=1.5, dash="dash"),
            marker=dict(size=5, symbol="square"),
        ), secondary_y=True)

# Add baseline line for primary y-axis (50% percentile)
fig2.add_hline(y=50, line_dash="dot", line_color="gray", opacity=0.5,
               annotation_text=tr("估值历史中线 (50%)", "Valuation Historical Median (50%)"))

fig2.update_layout(
    xaxis_title=tr("日期", "Date"),
    hovermode="x unified",
    height=440,
    margin=dict(t=10, r=10, b=110, l=10),
    legend=_LEGEND_BELOW,
)

fig2.update_yaxes(
    title_text=tr("EV/S 5年分位 (%)", "EV/S 5Y Percentile (%)"),
    range=[0, 100],
    secondary_y=False,
)
fig2.update_yaxes(
    title_text=tr("增长差值 (%)", "Growth Gap (%)"),
    secondary_y=True,
)

st.subheader(tr("各板块估值热度与隐含增长差值走势", "Valuation Heat and Implied Growth Gap by Leg"))
show_plotly(fig2)

st.markdown(tr("""
**估值与增长差值解读：**
- **EV/Sales 5年历史分位数中位数（实线，左轴）**：反映整个板块相对于自身历史估值的“平均温度”。持续高于 50% 说明板块估值整体偏贵；快速逼近 100% 说明估值已处于 5 年来的极端高位。该指标替代了原先因百分位排序而恒等于 53 的 flat 线。
- **隐含增长率与共识差值中位数（虚线，右轴）**：反映市场交易价格中隐含的永续增长率（$g^*$）比分析师 3 年 consensus 预期高出多少。差值越高，说明市场定价越是“定价完美”（Priced for Perfection），对未来业绩增长的透支越严重，系统性回调风险上升。
""", """
**Reading valuation vs growth gap:**
- **Median 5-year EV/Sales percentile (solid line, left axis)**: the "average temperature" of the whole leg relative to its own historical valuation. Sustained readings above 50% mean the leg is broadly expensive; a rapid approach to 100% means valuations are at a 5-year extreme. This metric replaces the old flat line that was pinned at 53 by percentile ranking.
- **Median implied growth minus consensus (dashed line, right axis)**: how much the perpetual growth rate ($g^*$) embedded in market prices exceeds the 3-year analyst consensus. A higher gap means the market is more "priced for perfection", borrowing more heavily from future earnings growth and raising systemic correction risk.
"""))

st.divider()

# ── Week-over-Week Delta Table ───────────────────────────────────────────────
dates = sorted(thermo["as_of_date"].unique())
if len(dates) >= 2:
    latest_dt, prior_dt = dates[-1], dates[-2]
    latest = thermo[thermo["as_of_date"] == latest_dt]
    prior = thermo[thermo["as_of_date"] == prior_dt]

    st.subheader(tr(f"周度变化：{prior_dt} → {latest_dt}", f"Week-over-Week Change: {prior_dt} → {latest_dt}"))
    
    def _delta_int(cur: pd.Series, prv: pd.Series | None, col: str) -> str:
        if (
            prv is None
            or col not in cur
            or col not in prv
            or cur[col] is None
            or prv[col] is None
            or pd.isna(cur[col])
            or pd.isna(prv[col])
        ):
            return "—"
        diff = int(cur[col]) - int(prv[col])
        return f"+{diff}" if diff > 0 else str(diff)

    def _delta_float(cur: pd.Series, prv: pd.Series | None, col: str) -> str:
        if (
            prv is None
            or col not in cur
            or col not in prv
            or cur[col] is None
            or prv[col] is None
            or pd.isna(cur[col])
            or pd.isna(prv[col])
        ):
            return "—"
        diff = float(cur[col]) - float(prv[col])
        return f"+{diff:.2f}%" if diff > 0 else f"{diff:.2f}%"

    delta_cols = {
        "leg": tr("板块", "Leg"),
        "absolute": tr("绝对泡沫数", "Absolute Froth"),
        "absolute_delta": tr("绝对泡沫变化", "Absolute Froth Δ"),
        "relative": tr("相对泡沫数 (D1)", "Relative Froth (D1)"),
        "relative_delta": tr("相对泡沫变化", "Relative Froth Δ"),
        "sflag": tr("⚠ S-Flag", "⚠ S-Flag"),
        "sflag_delta": tr("⚠ S-Flag Δ", "⚠ S-Flag Δ"),
        "ev_pct": tr("EV/Sales历史分位数中位数", "Median EV/Sales Percentile"),
        "ev_delta": tr("分位数变化", "Percentile Δ"),
        "gap": tr("隐含增长差值中位数", "Median Implied Growth Gap"),
        "gap_delta": tr("增长差值变化", "Growth Gap Δ"),
        "coverage": tr("覆盖股票数", "Covered Tickers"),
    }
    leg_labels = {
        "US": tr("🇺🇸 美股", "🇺🇸 US Leg"),
        "China": tr("🇨🇳 中股", "🇨🇳 China Leg"),
    }

    delta_rows = []
    for leg, leg_label in leg_labels.items():
        l_row = latest[latest["leg"] == leg]
        p_row = prior[prior["leg"] == leg]
        if l_row.empty:
            continue
        cur = l_row.iloc[0]
        prv = p_row.iloc[0] if not p_row.empty else None

        row_dict = {
            delta_cols["leg"]: leg_label,
            delta_cols["absolute"]: _fmt_int(cur.get("count_absolute_froth")),
            delta_cols["absolute_delta"]: _delta_int(cur, prv, "count_absolute_froth"),
            delta_cols["relative"]: _fmt_int(cur.get("count_froth")),
            delta_cols["relative_delta"]: _delta_int(cur, prv, "count_froth"),
        }
        if has_sflag:
            row_dict[delta_cols["sflag"]] = _fmt_int(cur.get("count_solvency_stress"))
            row_dict[delta_cols["sflag_delta"]] = _delta_int(cur, prv, "count_solvency_stress")
        row_dict.update({
            delta_cols["ev_pct"]: _fmt_pct(cur.get("median_ev_sales_pct"), 1),
            delta_cols["ev_delta"]: _delta_float(cur, prv, "median_ev_sales_pct"),
            delta_cols["gap"]: _fmt_pct(cur.get("median_growth_gap_pct"), 2),
            delta_cols["gap_delta"]: _delta_float(cur, prv, "median_growth_gap_pct"),
            delta_cols["coverage"]: _fmt_int(cur.get("total")),
        })
        delta_rows.append(row_dict)

    if delta_rows:
        st.dataframe(pd.DataFrame(delta_rows), hide_index=True, use_container_width=True)
else:
    st.info(
        tr(
            "在第二个日期运行数据管道后，即可查看周度对比数据。",
            "Run the pipeline for a second date to view week-over-week comparisons.",
        )
    )

st.divider()

if as_of is not None:
    snapshot_df = load_snapshot(as_of)
    scored = (
        snapshot_df[
            snapshot_df["leg"].isin(["US", "China"])
            & (
                snapshot_df["cohort"].fillna("core").isin(["core", "newcomer"])
                if "cohort" in snapshot_df.columns
                else True
            )
        ].copy()
        if not snapshot_df.empty and "leg" in snapshot_df.columns
        else pd.DataFrame()
    )

    # ── Active Flag Spotlight ─────────────────────────────────────────────────
    st.subheader(tr("★ Froth 与 ⚠ S-Flag 当前触发聚焦", "★ Froth & ⚠ S-Flag Active Spotlight"))
    st.caption(
        tr(
            "口径说明：本表同时列出**核心池与新晋池（Core + Newcomer）**已评分个股；"
            "上方图 1 趋势线仅追踪**核心池（Core only）**，以保持历史可比性。",
            "Scope: this spotlight lists both **Core + Newcomer** scored names; "
            "Chart 1 trends track **Core only** for historical comparability.",
        )
    )
    if scored.empty:
        flagged = pd.DataFrame()
    else:
        froth_mask = (
            scored["froth_flag"].map(_is_true)
            if "froth_flag" in scored.columns
            else pd.Series(False, index=scored.index, dtype=bool)
        )
        sflag_mask = (
            scored["solvency_stress_flag"].map(_is_true)
            if "solvency_stress_flag" in scored.columns
            else pd.Series(False, index=scored.index, dtype=bool)
        )
        flagged = scored[froth_mask | sflag_mask].copy()

    if flagged.empty:
        st.info(
            tr(
                f"{as_of} 无美股/中股个股触发 ★ Froth 或 ⚠ S-Flag。",
                f"No US or China names are flagged with ★ Froth or ⚠ S-Flag on {as_of}.",
            )
        )
    else:
        flagged["_is_froth"] = (
            flagged["froth_flag"].map(_is_true)
            if "froth_flag" in flagged.columns
            else False
        )
        flagged["_is_sflag"] = (
            flagged["solvency_stress_flag"].map(_is_true)
            if "solvency_stress_flag" in flagged.columns
            else False
        )
        flagged["_priority"] = [
            0 if (f and s) else (1 if s else 2)
            for f, s in zip(flagged["_is_froth"], flagged["_is_sflag"], strict=True)
        ]
        sort_cols = ["_priority", "leg"]
        if "decile" in flagged.columns:
            sort_cols.append("decile")
        if "ticker" in flagged.columns:
            sort_cols.append("ticker")
        flagged = flagged.sort_values(sort_cols, na_position="last")

        spotlight_rows = []
        for _, r in flagged.iterrows():
            flag_parts = []
            if _is_true(r.get("_is_froth")):
                flag_parts.append(tr("★ 泡沫", "★ Froth"))
            if _is_true(r.get("_is_sflag")):
                flag_parts.append("⚠ S-Flag")
            dec_val = r.get("decile")
            dec_str = f"D{int(dec_val)}" if dec_val is not None and pd.notna(dec_val) else "—"
            cohort_text = _fmt_text(r.get("cohort"))
            cohort_str = "core" if cohort_text == "—" else cohort_text
            spotlight_rows.append({
                tr("代码", "Ticker"): _fmt_text(r.get("ticker")),
                tr("名称", "Name"): _fmt_text(r.get("name")),
                tr("板块", "Leg"): _fmt_text(r.get("leg")),
                tr("分组", "Cohort"): cohort_str,
                tr("层级", "Layer"): _fmt_text(r.get("layer")),
                tr("十分位", "Decile"): dec_str,
                tr("标识", "Flags"): " · ".join(flag_parts),
                "ROE": _fmt_pct(r.get("roe"), 1, scale=100.0),
                "P/S": _fmt_multiple(r.get("ps_ratio"), 1),
                tr("净债务/EBITDA", "Net Debt/EBITDA"): _fmt_multiple(r.get("net_debt_to_ebitda"), 2),
                tr("利息覆盖", "Interest Coverage"): _fmt_multiple(r.get("interest_coverage"), 2),
            })
        st.dataframe(pd.DataFrame(spotlight_rows), hide_index=True, use_container_width=True)

    st.divider()
    render_research_synthesis(scored, as_of)

