"""ARF 仪表盘 — 首页：所选快照日期的核心指标概览。"""
import logging
from datetime import date

import duckdb
import pandas as pd
import streamlit as st

from arf.agent.cio_loop import evaluate_thesis_watchdog
from arf.agent.schemas import WatchdogAlert
from arf.alerts import WeeklyDelta, compute_weekly_delta
from arf.cio_book import (
    CIOBook,
    book_custom_kills,
    book_held_tickers,
    book_watch_tickers,
    load_cio_book,
)
from arf.db import query_latest_forecasts, query_supply_chain_links
from arf.health import calibration_check, coverage_report
from webapp import data
from webapp.auth import can_view_protected
from webapp.book_views import evaluate_operational_book_mtms
from webapp.data import load_news_signals, load_snapshot, load_universe_dynamic
from webapp.mobile import inject_mobile_css, is_mobile
from webapp.ui import (
    badge_computed,
    get_current_lang,
    render_ask_gemini,
    render_context_bar,
    render_sidebar,
    top5_display_df,
    tr,
)

inject_mobile_css()

log = logging.getLogger(__name__)
is_en = get_current_lang() == "en"


@st.cache_data(ttl=300, show_spinner=False)
def _cached_morning_brief_watchdog(
    book_json: str,
    as_of: date,
    snapshot_df: pd.DataFrame,
    db_version: str,
) -> list[WatchdogAlert]:
    """Load stored watchdog inputs and cache results by book, date, and DB version."""
    book = CIOBook.model_validate_json(book_json)
    cursor = data.get_cursor()
    try:
        forecasts = query_latest_forecasts(cursor, horizon_days=90, as_of_date=as_of)
        links = query_supply_chain_links(cursor)
        snapshot_tickers = (
            set(snapshot_df["ticker"].dropna().astype(str).str.strip().str.upper())
            if "ticker" in snapshot_df.columns
            else set()
        )
        watch_tickers = [
            ticker
            for ticker in book_watch_tickers(book)
            if ticker in snapshot_tickers
        ]
        return evaluate_thesis_watchdog(
            cursor,
            as_of,
            held_tickers=book_held_tickers(book),
            snap_df=snapshot_df,
            fc_df=forecasts,
            links_df=links,
            custom_kills=book_custom_kills(book),
            watch_tickers=watch_tickers,
        )
    finally:
        cursor.close()


@st.cache_data(ttl=300, show_spinner=False)
def _cached_morning_brief_weekly_delta(as_of: date, db_version: str) -> WeeklyDelta:
    """Cache weekly deltas by selected date and active database version."""
    cursor = data.get_cursor()
    try:
        return compute_weekly_delta(cursor, as_of=as_of)
    finally:
        cursor.close()


def _format_arf(value: float | None) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):.1f}"

st.title("Morning Brief" if is_en else "晨会简报")
st.caption(
    tr(
        "衡量AI叙事对股票估值的扭曲程度。D1 = 估值拉伸最大，D10 = 相对于AI敞口最为低估。",
        "Quantifying the degree to which equity valuations are stretched by the AI narrative. D1 = Peak Valuation Stretch, D10 = Most Undervalued Relative to AI Exposure.",
    )
)

with st.expander(tr("📖 如何解读ARF分数", "📖 How to Interpret ARF Factor Scores"), expanded=False):
    if is_en:
        st.markdown("""
**ARF (AI Relevance Factor)** quantifies the AI narrative bubble intensity per stock on a 0–100 scale, synthesized from two fundamental dimensions:

| Dimension | Description | Underlying Logic |
| :--- | :--- | :--- |
| **E-Score (AI Exposure)** | Stack layer position, pure-play AI revenue %, gross margin quality, forward AI revenue CAGR | Higher = Core direct beneficiary of AI CapEx |
| **V-Score (Valuation Stretch)** | Reverse-DCF implied perpetual growth hurdle ($g^*$), PEG ratio, EV/Sales 5-year percentile, adjusted for ROE | Higher = Valuation more decoupled from fundamentals |

**Formula:** $\\text{ARF} = \\sqrt{E\\text{-score} \\times V\\text{-score}}$, percentile-ranked within leg into 10 deciles (D1–D10).

**Decile Interpretation:**
- 🔴 **D1 (Highest 10%)**: Peak AI narrative froth — high exposure + extreme valuation stretch (Highest downside risk)
- 🟠 **D2–D3**: Substantial valuation premium with strong fundamental backing
- ⚪ **D4–D7**: Balanced neutral zone, valuation aligned with AI revenue realization
- 🟢 **D8–D10**: Attractive value relative to AI exposure

**★ Froth Circuit Breaker Warning**: Triggered when a stock simultaneously lands in **D1 + ROE < Cost of Equity + P/S > 25**.

**⚠ Solvency Stress Flag (S-Flag)**: Triggered when **any 2 of 3** debt/liquidity stress conditions fire: `(Net Debt / EBITDA > 4.5×)`, `(Operating Income / Interest Expense < 2.0×)`, or `(negative FCF with >$5B debt / off-balance-sheet SPV/RVG stress)`.

> **Note**: ARF is a *relative* ranking metric — it measures valuation stretch within the leg, not absolute overvaluation. A D1 stock will not necessarily fall; it means its price embeds the largest AI-narrative premium.
""")
    else:
        st.markdown("""
**ARF（AI Relevance Factor，AI相关性因子）** 将每只股票的AI叙事泡沫程度量化为0–100分，由两个维度合成：

| 维度 | 含义 | 权重逻辑 |
|------|------|----------|
| **E分（AI曝光度）** | 公司在AI产业链中的位置、纯AI业务占比、毛利率水平、AI营收增速 | 越高 = AI核心受益标的 |
| **V分（估值拉伸）** | DCF反推隐含增长溢价、PEG类比、EV/Sales五年百分位，扣除ROE质量加成 | 越高 = 估值偏离基本面越严重 |

**合成公式：ARF = √(E分 × V分)**，在同一板块内做百分位排名，再分为10个十分位（D1–D10）。

**分数解读：**
- 🔴 **D1（最高分）**：AI叙事泡沫最集中 — 高AI曝光 + 高估值拉伸，风险最高
- 🟠 **D2–D3**：估值明显偏高，但尚有一定基本面支撑
- ⚪ **D4–D7**：中性区间，AI参与度与估值基本匹配
- 🟢 **D8–D10**：相对于AI敞口，估值处于合理或低估区间

**★ 泡沫预警**：同时满足 D1 + ROE < WACC + P/S > 25 三重条件，为极端高估的强烈信号。

**⚠ 偿付压力标识（S-Flag）**：同时满足以下三项中的任意两项即触发：`净债务 / EBITDA > 4.5×`、`营业利润 / 利息支出 < 2.0×`、`自由现金流为负且总债务 > 50 亿美元（或存在重大表外 SPV / RVG 担保敞口）`。

> **注意**：ARF 是相对排名指标，衡量的是板块内部的相对估值拉伸，而非绝对高估。D1 股票不代表必然下跌，但意味着其定价中包含了最高比例的 AI 叙事溢价。
""")

as_of = render_sidebar()
if as_of is None:
    st.stop()

# Re-read language after sidebar render in case toggled
is_en = get_current_lang() == "en"
render_context_bar(as_of)
badge_computed()

df = load_snapshot(as_of)
pool_df = (
    df[df["cohort"].fillna("core").isin(["core", "newcomer"])]
    if "cohort" in df.columns
    else df
)
us = pool_df[pool_df["leg"] == "US"]
china = pool_df[pool_df["leg"] == "China"]
scored_df = pool_df[pool_df["leg"].isin(["US", "China"])]

if can_view_protected():
    with st.container(border=True):
        st.subheader(tr("双账本与行动队列", "Dual-Book & Action Queue"))

        book = None
        mtm_by_id = {}
        try:
            book = load_cio_book()
            mtm_by_id = evaluate_operational_book_mtms(book, df, as_of)
        except Exception as exc:  # noqa: BLE001
            log.exception("Could not load operational books for Morning Brief")
            st.error(tr(f"无法读取运营账本：{exc}", f"Unable to load operational books: {exc}"))

        portfolios = book.portfolios if book is not None else []
        if not portfolios:
            st.info(tr("尚未配置运营账本。", "No operational portfolios are configured."))
        else:
            book_cols = st.columns(len(portfolios))
            for col, portfolio in zip(book_cols, portfolios, strict=True):
                mtm = mtm_by_id.get(portfolio.id)
                label = (portfolio.name_en or portfolio.name) if is_en else portfolio.name
                if mtm is None:
                    col.metric(label, "—")
                    col.caption(tr("当前无法计算净值。", "NAV is currently unavailable."))
                    continue
                summary = mtm["summary"]
                change = (
                    tr("建仓前 · 按成本计", "Pre-inception · at cost")
                    if summary["pre_inception"]
                    else f"{summary['total_return_pct']:+.2%}"
                )
                col.metric(
                    label,
                    f"{summary['currency_symbol']}{summary['nav']:,.2f}",
                    change,
                    help=tr(
                        f"现金 {summary['cash_pct']:.1%} · 截至 {as_of}",
                        f"Cash {summary['cash_pct']:.1%} · As of {as_of}",
                    ),
                )

        queue_watch, queue_delta = st.columns(2)
        with queue_watch:
            st.markdown(f"#### {tr('持仓哨兵', 'Watchdog')}")
            if book is None:
                st.info(tr("账本不可用，无法检查持仓哨兵。", "The CIO book is unavailable; watchdog checks were skipped."))
            else:
                try:
                    alerts = _cached_morning_brief_watchdog(
                        book.model_dump_json(),
                        as_of,
                        df,
                        data.get_db_version(),
                    )
                    if not alerts:
                        st.success(tr("当前没有触发的哨兵告警。", "No watchdog alerts are active."))
                    else:
                        for alert in alerts[:8]:
                            message = (
                                f"**[{alert.severity}] {alert.ticker}** · "
                                f"{alert.triggered_rule} · "
                                f"{tr('建议', 'Action')}: {alert.recommended_action}"
                            )
                            if alert.severity == "CRITICAL":
                                st.error(message)
                            elif alert.severity == "WARNING":
                                st.warning(message)
                            else:
                                st.info(message)
                        if len(alerts) > 8:
                            st.caption(tr(f"另有 {len(alerts) - 8} 项。", f"{len(alerts) - 8} more alerts."))
                except Exception as exc:  # noqa: BLE001
                    log.exception("Could not evaluate the Morning Brief watchdog")
                    st.error(tr(f"哨兵检查失败：{exc}", f"Watchdog check failed: {exc}"))

        with queue_delta:
            st.markdown(f"#### {tr('周度变化', 'Weekly Delta')}")
            try:
                delta = _cached_morning_brief_weekly_delta(as_of, data.get_db_version())
                st.caption(
                    tr(
                        f"{delta.previous_as_of_date} → {delta.as_of_date}",
                        f"{delta.previous_as_of_date} → {delta.as_of_date}",
                    )
                )
                rows = [
                    {
                        tr("类别", "Category"): tr("新增偿付压力", "S-Flag entered"),
                        tr("代码", "Ticker"): item.ticker,
                        tr("变化", "Change"): f"ARF {_format_arf(item.arf_prev)} → {_format_arf(item.arf_curr)}",
                    }
                    for item in delta.solvency_entered
                ]
                rows.extend(
                    {
                        tr("类别", "Category"): tr("新增泡沫预警", "Froth flag entered"),
                        tr("代码", "Ticker"): item.ticker,
                        tr("变化", "Change"): f"ARF {_format_arf(item.arf_prev)} → {_format_arf(item.arf_curr)}",
                    }
                    for item in delta.froth_entered
                )
                rows.extend(
                    {
                        tr("类别", "Category"): tr("ARF 变化", "ARF mover"),
                        tr("代码", "Ticker"): item.ticker,
                        tr("变化", "Change"): (
                            f"{_format_arf(item.arf_prev)} → {_format_arf(item.arf_curr)}"
                            + (
                                f" ({item.arf_delta:+.1f})"
                                if item.arf_delta is not None and pd.notna(item.arf_delta)
                                else ""
                            )
                        ),
                    }
                    for item in delta.movers
                )
                if rows:
                    st.dataframe(pd.DataFrame(rows[:10]), use_container_width=True, hide_index=True)
                    if len(rows) > 10:
                        st.caption(tr(f"另有 {len(rows) - 10} 项未显示。", f"{len(rows) - 10} more changes not shown."))
                else:
                    st.info(tr("没有超过阈值的周度变化。", "No weekly changes exceeded the alert thresholds."))
            except (ValueError, duckdb.Error) as exc:
                st.info(tr(f"周度变化暂不可用：{exc}", f"Weekly delta is unavailable: {exc}"))

    st.divider()

_cov = coverage_report(scored_df, as_of=as_of, lang="en" if is_en else "zh")
_cal = calibration_check(scored_df, as_of=as_of)
if _cov.warnings or _cal.n_fail:
    warn_title = (
        f"⚠️ Data Quality Notice — {len(_cov.warnings)} coverage warnings · Calibration: {_cal.n_fail} fail / {_cal.n_pass} pass"
        if is_en
        else f"⚠️ 数据质量提示 — {len(_cov.warnings)} 条覆盖告警 · 校准 {_cal.n_fail} 失败 / {_cal.n_pass} 通过"
    )
    with st.expander(warn_title, expanded=False):
        for w in _cov.warnings:
            st.warning(w)
        if _cal.n_fail:
            fails = [r for r in _cal.results if r.status == "fail"]
            lines = [
                f"- **{r.ticker}** actual D{r.decile}, expected D{r.expected_lo}–D{r.expected_hi}"
                if is_en
                else f"- **{r.ticker}** 实际 D{r.decile}，期望 D{r.expected_lo}–D{r.expected_hi}"
                for r in fails
            ]
            st.markdown(("Calibration failures:\n" if is_en else "校准未通过：\n") + "\n".join(lines))
        st.caption(tr("完整明细见「系统管理 → 健康检查」。", "Full details: System Administration → Health Check."))

d1_us = int((us["decile"] == 1).sum()) if len(us) else 0
d1_china = int((china["decile"] == 1).sum()) if len(china) else 0
froth_us = int((us["froth_flag"] == True).sum()) if len(us) else 0  # noqa: E712
froth_china = int((china["froth_flag"] == True).sum()) if len(china) else 0  # noqa: E712
sflag_us = (
    int((us["solvency_stress_flag"] == True).sum())  # noqa: E712
    if ("solvency_stress_flag" in us.columns and len(us))
    else 0
)
sflag_china = (
    int((china["solvency_stress_flag"] == True).sum())  # noqa: E712
    if ("solvency_stress_flag" in china.columns and len(china))
    else 0
)
total = len(scored_df)
scored = int(scored_df["arf"].notna().sum())

if is_en:
    _metrics = [
        ("🇺🇸 US D1 Count", d1_us, "Stocks with highest valuation stretch in US leg"),
        ("🇺🇸 US Froth ★", froth_us, "D1 + ROE < WACC + P/S > 25"),
        ("🇨🇳 China D1 Count", d1_china, "Stocks with highest valuation stretch in China leg"),
        ("🇨🇳 China Froth ★", froth_china, "D1 + ROE < WACC + P/S > 25"),
        ("⚠ S-Flag / Scored", f"{sflag_us + sflag_china} · {scored}/{total}",
         f"Solvency Stress Flag: US {sflag_us}, China {sflag_china}"),
    ]
else:
    _metrics = [
        ("🇺🇸 美股 D1 数量", d1_us, "美股中估值拉伸最大的股票数量"),
        ("🇺🇸 美股泡沫预警 ★", froth_us, "D1 + ROE < WACC + P/S > 25"),
        ("🇨🇳 中股 D1 数量", d1_china, "中股中估值拉伸最大的股票数量"),
        ("🇨🇳 中股泡沫预警 ★", froth_china, "D1 + ROE < WACC + P/S > 25"),
        ("⚠ S-Flag / 已评分", f"{sflag_us + sflag_china} · {scored}/{total}",
         f"偿付压力标识：美股 {sflag_us}，中股 {sflag_china}"),
    ]

_per_row = 2 if is_mobile() else 5
for _i in range(0, len(_metrics), _per_row):
    _cols = st.columns(_per_row)
    for _col, (_label, _val, _help) in zip(_cols, _metrics[_i:_i + _per_row], strict=False):
        _col.metric(_label, _val, help=_help)

st.markdown(
    tr(
        f"**快照日期：** {as_of} — 使用左侧边栏切换日期，点击页面导航查看各板块详情。",
        f"**Snapshot Date:** {as_of} — Use the sidebar to toggle dates or language; navigate pages to explore sections.",
    )
)

st.divider()


def _top5(leg_df, title):
    st.subheader(title)
    if len(leg_df):
        st.dataframe(
            top5_display_df(leg_df),
            hide_index=True,
            use_container_width=True,
        )


if is_mobile():
    _top5(us, "US Leg — Top 5 Highest ARF" if is_en else "美股 — ARF前5名")
    _top5(china, "China Leg — Top 5 Highest ARF" if is_en else "中股 — ARF前5名")
else:
    col_us, col_cn = st.columns(2)
    with col_us:
        _top5(us, "US Leg — Top 5 Highest ARF" if is_en else "美股 — ARF前5名")
    with col_cn:
        _top5(china, "China Leg — Top 5 Highest ARF" if is_en else "中股 — ARF前5名")

# ── Market Hotspots & Mega-IPOs (Newcomer + Dynamic Hotspot Lanes) ────────────
_dyn_df = load_universe_dynamic(as_of=as_of)
_hot_df = (
    df[df["cohort"].isin(["newcomer", "hotspot"])].copy()
    if "cohort" in df.columns
    else df.iloc[0:0].copy()
)
if not _hot_df.empty:
    import pandas as _pd

    st.markdown("---")
    st.subheader(
        tr(
            "市场热点与重磅新股 (Mega-IPOs & Auto-Discovered Hotspots)",
            "Market Hotspots & Mega-IPOs (Dynamic Lanes)",
        )
    )
    st.caption(
        tr(
            "涵盖 ANT / SPCX / CBRS / 688825.SH / 688836.SH / 688795.SH / 688802.SH / 688801.SH / 6082.HK 等新股及每周自动发现的三市场热点（不污染核心 D1–D10 十分位与泡沫温度计）。",
            "Tracks fast-tracked mega-IPOs (ANT, SPCX, CBRS, CXMT, Unitree, Moore Threads, MetaX, Enflame, Biren) "
            "plus weekly auto-discovered US / A-share / HKEX hotspots without distorting core D1–D10 deciles.",
        )
    )
    _rationale_map: dict[str, str] = {}
    if not _dyn_df.empty and {"ticker", "rationale"}.issubset(_dyn_df.columns):
        _rationale_map = {
            str(r["ticker"]).upper(): str(r["rationale"] or "")
            for _, r in _dyn_df.iterrows()
        }
    _hot_df = _hot_df.sort_values("market_cap_usd", ascending=False, na_position="last")
    _hot_disp = _pd.DataFrame({
        tr("代码", "Ticker"): _hot_df["ticker"],
        tr("名称", "Name"): _hot_df["name"],
        tr("市场", "Leg"): _hot_df["leg"],
        tr("队列", "Cohort"): _hot_df["cohort"].map(
            lambda c: ("🔥 热点" if c == "hotspot" else "🆕 新股") if not is_en else ("🔥 Hotspot" if c == "hotspot" else "🆕 Mega-IPO")
        ),
        tr("层级", "Layer"): _hot_df["layer"].fillna("—"),
        tr("价格", "Price"): _hot_df["price"].map(lambda v: f"{v:,.2f}" if _pd.notna(v) else "—"),
        tr("市值($B)", "MCap($B)"): _hot_df["market_cap_usd"].map(
            lambda v: f"${v / 1e9:,.1f}B" if _pd.notna(v) else "—"
        ),
        "ARF": _hot_df["arf"].map(lambda v: f"{v:.1f}" if _pd.notna(v) else "—"),
        tr("风控", "Flags"): [
            "⚠" if (_pd.notna(s) and bool(s)) else ""
            for s in (_hot_df["solvency_stress_flag"] if "solvency_stress_flag" in _hot_df.columns else [False] * len(_hot_df))
        ],
        tr("来源说明", "Source / Note"): [
            _rationale_map.get(str(t).upper(), "Seed 2027-01 pool")
            for t in _hot_df["ticker"]
        ],
    })
    st.dataframe(_hot_disp, hide_index=True, use_container_width=True)

# ── Real-Time Financial Press Pulse (WSJ & NYT) ──────────────────────────────
press_news = load_news_signals(days=14, min_relevance=0.25, limit=3)
if not press_news.empty:
    st.markdown("---")
    st.subheader(tr("财经媒体动态", "Financial Press Pulse"))
    cols_news = st.columns(len(press_news))
    for col, (_, art) in zip(cols_news, press_news.iterrows(), strict=False):
        with col, st.container(border=True):
            pub_d = art["published_at"].strftime("%m-%d") if hasattr(art["published_at"], "strftime") else str(art["published_at"])[5:10]
            badge = "🔴 WSJ" if art["source"] == "WSJ" else "⚫ NYT"
            sent_lbl = art["sentiment_label"]
            sent_color = "green" if sent_lbl == "Bullish" else ("red" if sent_lbl == "Bearish" else "gray")
            st.markdown(f"**{badge}** `[{pub_d}]` :{sent_color}[{sent_lbl}]")
            st.markdown(f"**[{art['title']}]({art['url']})**")
            if art.get("summary"):
                st.caption(f"{art['summary'][:110]}...")

st.divider()
render_ask_gemini(
    scored_df,
    as_of,
    section_key="home",
    label_intro=(
        "Based on Top 5 US + Top 5 China names (10 tickers), synthesized by Gemini AI with live web search to connect narrative momentum with factor metrics."
        if is_en
        else "基于本快照中美股+中股各前5名（共10只），由 Gemini 2.5 Pro 联网检索最近两周新闻，解读叙事面与因子读数之间的关系。"
    ),
)
