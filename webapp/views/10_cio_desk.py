"""Streamlit Page: AI Chief Investment Officer (CIO) Executive Cockpit.

The cockpit replays the ARF mandate over the US leg with the native
`arf.fund` backtest engine and renders the last session of that replay: the book,
the orders, the risk clamps and the scorecard. Nothing on this page is a
hardcoded sample — if the replay cannot run, the page says so.
"""

from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import plotly.express as px
import streamlit as st

from webapp import data
from webapp.auth import can_operate, render_operator_action_hint, require_role
from webapp.mobile import inject_mobile_css
from webapp.ui import badge_computed, get_current_lang, render_context_bar, render_sidebar, tr

st.set_page_config(
    page_title=tr("ARF — AI CIO 投资总监驾驶舱", "ARF — AI CIO Executive Desk Cockpit"),
    page_icon="💼",
    layout="wide",
)

inject_mobile_css()
require_role("operator", section_title=tr("AI CIO 投资总监驾驶舱", "AI CIO Executive Desk"))

st.markdown(
    """
    <style>
    .cio-header-card {
        background: linear-gradient(135deg, rgba(20, 28, 45, 0.9) 0%, rgba(13, 17, 28, 0.95) 100%);
        border: 1px solid rgba(56, 189, 248, 0.25);
        border-radius: 12px;
        padding: 20px 24px;
        margin-bottom: 20px;
        box-shadow: 0 8px 32px 0 rgba(0, 0, 0, 0.37);
    }
    </style>
    """,
    unsafe_allow_html=True,
)

st.title(
    tr(
        "💼 AI CIO 投资总监驾驶舱 (Autonomous AI CIO Cockpit)",
        "💼 AI CIO Executive Desk (Autonomous AI CIO Cockpit)",
    )
)
st.caption(
    tr(
        "由 AI-CIO Supervisory Brain 驱动的对冲基金管理中心：回放 ARF Thematic 委托，"
        "展示真实持仓、调仓指令、风控熔断与分析师计分卡。",
        "Hedge-fund management center driven by the AI-CIO Supervisory Brain: replays the "
        "ARF Thematic mandate and shows real positions, rebalance orders, risk clamps and "
        "analyst scorecards.",
    )
)

selected_date = render_sidebar()
if selected_date is None:
    st.info(tr("👈 请在左侧边栏选择快照日期。", "👈 Select a snapshot date in the left sidebar."))
    st.stop()

as_of = data.latest_scored_date(selected_date)
if as_of is None:
    st.error(
        tr(
            f"{selected_date} 及之前的快照都没有完成评分（ARF 为空），无法回放。",
            f"No snapshot on or before {selected_date} has completed scoring (ARF is empty); "
            "the replay cannot run.",
        )
    )
    st.stop()
if as_of != selected_date:
    st.warning(
        tr(
            f"快照 **{selected_date}** 尚未完成评分（ARF 为空），"
            f"以下使用最近一个完成评分的快照 **{as_of}**。",
            f"Snapshot **{selected_date}** has not completed scoring (ARF is empty); "
            f"using the latest fully scored snapshot **{as_of}** below.",
        )
    )
render_context_bar(as_of)
badge_computed()

try:
    import yaml
    from pydantic import ValidationError

    from arf.cio import (
        build_cockpit,
        cn_hk_mandate_path,
        default_mandate_path,
        fetch_benchmark,
        filter_complete_replay_universe,
        normalize_prices_to_currency,
        replay_window,
        run_replay,
        us_mandate_path,
    )
    from arf.cio_book import (
        CURRENCY_SYMBOLS as _BOOK_CURRENCY_SYMBOLS,
    )
    from arf.cio_book import (
        evaluate_portfolio_mtm,
        extract_snapshot_fx_rates,
        get_portfolio,
        load_cio_book,
        resolve_cio_book_path,
    )
    from arf.fund import load_spec
except Exception as exc:  # noqa: BLE001 — the page must explain a broken install
    st.error(
        tr(
            "AI CIO 内部模块 `arf.fund` 加载失败。"
            f"请确认本地安装完整（例如 `pip install -e '.[webapp]'`）后重试。\n\n`{exc}`",
            "Unable to import the internal `arf.fund` module for the AI CIO cockpit. "
            f"Verify your installation (e.g. `pip install -e '.[webapp]'`) and retry.\n\n`{exc}`",
        )
    )
    st.stop()

_cio_book_top = None
try:
    _cio_book_top = load_cio_book()
except (ValidationError, ValueError, yaml.YAMLError) as exc:
    st.warning(
        tr(
            f"无法解析 `config/cio_book.yaml`：{exc}",
            f"Could not parse `config/cio_book.yaml`: {exc}",
        )
    )

_REPO_ROOT = Path(__file__).resolve().parents[2]
_is_en_ui = get_current_lang() == "en"
_portfolios_list = _cio_book_top.portfolios if _cio_book_top is not None else []
_MODE_OPTIONS: list[tuple[str, str]] = []
for _p in _portfolios_list:
    _p_title = (_p.name_en or _p.name) if _is_en_ui else _p.name
    _p_flag = "🇨🇳" if _p.leg == "China" else ("🇺🇸" if _p.leg == "US" else "🌐")
    _MODE_OPTIONS.append(
        (
            _p.id,
            tr(
                f"{_p_flag} {_p_title} · 建仓 {_p.inception_date}",
                f"{_p_flag} {_p_title} · Since {_p.inception_date}",
            ),
        )
    )
_MODE_OPTIONS.append(
    (
        "ls_benchmark",
        tr("⚖️ ARF 美股多空基准 ($100K · 120D)", "⚖️ ARF US L/S Benchmark ($100K · 120D)"),
    )
)
_mode_labels = dict(_MODE_OPTIONS)
active_mode = st.radio(
    tr("组合与模拟委托", "Portfolio & Simulation Mandate"),
    options=[k for k, _ in _MODE_OPTIONS],
    index=0,
    horizontal=True,
    format_func=lambda k: _mode_labels[k],
    key="cio_portfolio_mode",
)

active_portfolio = (
    get_portfolio(_cio_book_top, active_mode)
    if active_mode != "ls_benchmark"
    else None
)
if active_portfolio is not None:
    if active_portfolio.mandate_path:
        mandate_path = _REPO_ROOT / active_portfolio.mandate_path
    elif active_portfolio.leg == "China":
        mandate_path = cn_hk_mandate_path()
    else:
        mandate_path = us_mandate_path()
    base_currency = active_portfolio.currency.upper()
    base_symbol = _BOOK_CURRENCY_SYMBOLS.get(base_currency, f"{base_currency} ")
    benchmark_ticker = active_portfolio.benchmark
    active_leg = active_portfolio.leg
else:
    mandate_path = default_mandate_path()
    base_currency = "USD"
    base_symbol = "$"
    benchmark_ticker = "SPY"
    active_leg = "US"

if not mandate_path.exists():
    st.error(tr(f"找不到 ARF 委托文件：{mandate_path}", f"ARF mandate file not found: {mandate_path}"))
    st.stop()

try:
    spec = load_spec(mandate_path)
except Exception as exc:  # noqa: BLE001
    st.error(tr(f"无法加载基金委托 ({mandate_path}): {exc}", f"Unable to load fund mandate ({mandate_path}): {exc}"))
    st.stop()

if (
    active_portfolio is not None
    and active_portfolio.benchmark.strip().upper() != spec.benchmark.strip().upper()
):
    st.warning(
        tr(
            f"组合基准 `{active_portfolio.benchmark}` 与委托文件基准 `{spec.benchmark}` 不一致；"
            f"回放将统一使用委托基准 `{spec.benchmark}`。",
            f"Portfolio benchmark `{active_portfolio.benchmark}` differs from mandate benchmark "
            f"`{spec.benchmark}`; replay uses `{spec.benchmark}` as the single source of truth.",
        )
    )
benchmark_ticker = spec.benchmark


# ---------------------------------------------------------------------------
# Replay (cached; the inputs are the frames the page already loaded)
# ---------------------------------------------------------------------------


@st.cache_data(ttl=3600, show_spinner=False)
def _cached_benchmark(ticker: str, start_iso: str, end_iso: str) -> pd.DataFrame:
    return fetch_benchmark(ticker, date.fromisoformat(start_iso), date.fromisoformat(end_iso))


@st.cache_data(ttl=3600, show_spinner=False)
def _cached_replay(
    snapshots_df: pd.DataFrame,
    price_items: tuple[tuple[str, pd.DataFrame], ...],
    mandate: str,
    universe: tuple[str, ...],
    start: str,
    end: str,
    forecasts_df: pd.DataFrame | None = None,
):
    return run_replay(
        snapshots_df=snapshots_df,
        prices=dict(price_items),
        mandate_path=mandate,
        universe=list(universe),
        start=start,
        end=end,
        forecasts_df=forecasts_df,
    )


_CURRENCY_SYMBOLS = {
    "USD": "$",
    "CNY": "¥",
    "HKD": "HK$",
    "EUR": "€",
    "CHF": "CHF ",
    "GBP": "£",
    "DKK": "DKK ",
}


def _price_symbol(ticker: object, currency: object = None) -> str:
    """Currency symbol of the *trading* currency for a forecast row.

    Prefers the snapshot ``currency`` column when provided and falls back to
    exchange-suffix inference for US, A-share, HK, and European listings.
    """
    if currency is not None and pd.notna(currency):
        sym = _CURRENCY_SYMBOLS.get(str(currency).strip().upper())
        if sym:
            return sym
    t = str(ticker).strip().upper()
    if t.endswith((".SZ", ".SH")):
        return "¥"
    if t.endswith(".HK"):
        return "HK$"
    if t.endswith((".DE", ".PA", ".AS")):
        return "€"
    if t.endswith(".SW"):
        return "CHF "
    return "$"


snapshot_df = data.load_snapshot(as_of)
snap_fx_rates = extract_snapshot_fx_rates(snapshot_df)

if active_portfolio is not None and active_leg == "China":
    leg_rows = snapshot_df[snapshot_df["leg"] == "China"] if "leg" in snapshot_df.columns else snapshot_df
    if "cohort" in leg_rows.columns:
        leg_rows = leg_rows[leg_rows["cohort"].fillna("core").isin(["core", "newcomer"])]
    leg_rows = leg_rows[leg_rows["ticker"].astype(str).str.endswith((".SH", ".SZ", ".HK"))]
else:
    leg_rows = snapshot_df[snapshot_df["leg"] == "US"] if "leg" in snapshot_df.columns else snapshot_df
    if "cohort" in leg_rows.columns:
        leg_rows = leg_rows[leg_rows["cohort"].fillna("core").isin(["core", "newcomer"])]

if active_portfolio is not None:
    _warmup_start = active_portfolio.inception_date - timedelta(days=3)
    _rolling_floor = as_of - timedelta(days=365)
    _window_capped_365 = _rolling_floor > _warmup_start
    load_start_dt = max(_warmup_start, _rolling_floor)
    start_iso = load_start_dt.isoformat()
    _is_pre_inception = as_of < active_portfolio.inception_date
else:
    _window_capped_365 = False
    start_iso = replay_window(as_of, days=120)[0]
    load_start_dt = date.fromisoformat(start_iso)
    _is_pre_inception = False

universe = tuple(sorted(leg_rows["ticker"].dropna().unique()))
prices_raw = (
    data.load_price_history(universe, load_start_dt, as_of)
    if (not _is_pre_inception and load_start_dt <= as_of)
    else {}
)

# Build latest MTM price map for operational portfolios from loaded DuckDB bars.
_all_book_tickers: tuple[str, ...] = tuple(
    sorted({h.ticker for p in _portfolios_list for h in p.holdings})
)
_book_min_start = (
    min(p.inception_date for p in _portfolios_list) - timedelta(days=3)
    if _portfolios_list
    else as_of
)
_book_prices = (
    data.load_price_history(_all_book_tickers, _book_min_start, as_of)
    if (_all_book_tickers and _book_min_start <= as_of)
    else {}
)
_latest_price_map: dict[str, tuple[date, float]] = {}
for _tk, _pf in _book_prices.items():
    if _pf is not None and not _pf.empty:
        _last_row = _pf.sort_values("date").iloc[-1]
        _c_val = _last_row.get("close")
        if pd.notna(_c_val) and float(_c_val) > 0:
            _latest_price_map[_tk.upper()] = (pd.Timestamp(_last_row["date"]).date(), float(_c_val))

_mtm_by_id: dict[str, dict] = {}
for _p in _portfolios_list:
    _mtm_by_id[_p.id] = evaluate_portfolio_mtm(
        _p,
        snapshot_df,
        latest_prices=_latest_price_map,
        as_of=as_of,
    )
active_mtm = _mtm_by_id.get(active_mode)

prices: dict[str, pd.DataFrame] = {}
replay_universe: tuple[str, ...] = universe
dropped_replay: list[str] = []
# The ARF price table can lag the snapshot date (a Sunday snapshot, or a run
# whose fetch failed). End the replay on the last date every name has a bar.
coverage_ends = [
    frame["date"].max() for frame in prices_raw.values() if not frame.empty
]
if _is_pre_inception and active_portfolio is not None:
    end_iso = as_of.isoformat()
    st.info(
        tr(
            f"所选快照日期 **{as_of}** 早于组合建仓日 **{active_portfolio.inception_date}**；"
            "以下组合按建仓成本平价展示（浮盈 = 0），回放将在建仓日之后激活。",
            f"Selected snapshot **{as_of}** precedes portfolio inception **{active_portfolio.inception_date}**; "
            "positions are held flat at inception cost (P&L = 0). Replay activates on/after inception.",
        )
    )
elif not coverage_ends:
    end_iso = as_of.isoformat()
    if active_mtm is None:
        st.error(
            tr(
                f"所选区间没有 {benchmark_ticker} 对应的日线数据，回放无法运行。",
                f"No daily bars in the selected window for {benchmark_ticker}; the replay cannot run.",
            )
        )
    else:
        st.info(
            tr(
                "当前数据库暂未同步建仓日以来的全部日线，下方优先展示实时持仓账本（MTM）。",
                "Recent daily bars since inception are not yet synced into DuckDB; showing the live MTM portfolio ledger below.",
            )
        )
else:
    end_iso = pd.Timestamp(min(coverage_ends)).date().isoformat()
    if end_iso < start_iso:
        st.info(
            tr(
                f"本地/云端日线覆盖至 **{end_iso}**（早于模拟起点 {start_iso}）；"
                "周度管道同步后将自动运行 `arf.fund` 回放，下方展示实时持仓账本（MTM）。",
                f"Daily bars cover through **{end_iso}** (before simulation start {start_iso}); "
                "`arf.fund` replay will activate automatically after the weekly sync. Showing live MTM ledger below.",
            )
        )
    else:
        if _window_capped_365 and active_portfolio is not None:
            st.caption(
                tr(
                    f"回放窗口受滚动 365 天上限约束，起点为 **{start_iso}**（组合建仓日 {active_portfolio.inception_date}）。",
                    f"Rolling 365D replay cap active: replay starts at **{start_iso}** "
                    f"(portfolio inception {active_portfolio.inception_date}).",
                )
            )
        if end_iso < as_of.isoformat():
            st.caption(
                tr(
                    f"日线覆盖至 **{end_iso}**（快照日 {as_of}），回放在此截止。",
                    f"Daily bars cover through **{end_iso}** (snapshot date {as_of}); the replay ends there.",
                )
            )
        try:
            benchmark = _cached_benchmark(benchmark_ticker, start_iso, end_iso)
            if benchmark is None or benchmark.empty:
                raise RuntimeError(tr(f"{benchmark_ticker} 没有返回任何交易日", f"{benchmark_ticker} returned no trading days"))
            align_dates = [pd.Timestamp(d).date() for d in benchmark["date"].tolist()]
            prices = normalize_prices_to_currency(
                prices_raw,
                target_currency=base_currency,
                fx_rates=snap_fx_rates,
                align_dates=align_dates,
            )
            prices[benchmark_ticker] = benchmark
            _req_dates = [
                d for d in align_dates if date.fromisoformat(start_iso) <= d <= date.fromisoformat(end_iso)
            ]
            _kept_replay, dropped_replay = filter_complete_replay_universe(
                universe, prices, _req_dates
            )
            replay_universe = tuple(_kept_replay)
            if dropped_replay:
                st.caption(
                    tr(
                        f"已从回放池跳过 {len(dropped_replay)} 只日线不完整/停牌超 3 日标的：{', '.join(dropped_replay)}",
                        f"Skipped {len(dropped_replay)} incomplete/suspended (>3D gap) ticker(s) from replay: {', '.join(dropped_replay)}",
                    )
                )
        except Exception as exc:  # noqa: BLE001 — a missing benchmark blocks the replay
            st.error(tr(f"无法获取 {benchmark_ticker} 基准数据，回放暂停：{exc}", f"Unable to fetch {benchmark_ticker} benchmark data; replay paused: {exc}"))

replay = None
cockpit = None
if benchmark_ticker in prices and replay_universe and end_iso >= start_iso:
    try:
        with st.spinner(tr(f"正在回放 {spec.name} 委托…", f"Replaying the {spec.name} mandate…")):
            replay = _cached_replay(
                data.load_snapshot_history(),
                tuple(sorted(prices.items())),
                str(mandate_path),
                replay_universe,
                start_iso,
                end_iso,
                forecasts_df=data.load_forecast_history(as_of),
            )
            cockpit = build_cockpit(
                replay,
                snapshot_df=snapshot_df,
                spec_path=mandate_path,
                lang=get_current_lang(),
                currency=base_currency,
            )
    except Exception as exc:  # noqa: BLE001 — surface the real failure
        st.error(tr(f"回放失败：{exc}", f"Replay failed: {exc}"))


# ---------------------------------------------------------------------------
# KPI cards
# ---------------------------------------------------------------------------

kpis = cockpit.kpis if cockpit is not None else {}
_sym = kpis.get("currency_symbol", base_symbol) if kpis else base_symbol
_mtm_sum = active_mtm["summary"] if active_mtm is not None else None

col1, col2, col3, col4, col5, col6 = st.columns(6)
with col1:
    if _mtm_sum is not None:
        st.metric(
            tr("💰 实盘组合净值 (NAV)", "💰 Operational NAV"),
            f"{_mtm_sum['currency_symbol']}{_mtm_sum['nav']:,.2f}",
            f"{_mtm_sum['total_return_pct']:+.2%}",
            help=tr(
                f"建仓日 {_mtm_sum['inception_date']} · 初始本金 {_mtm_sum['currency_symbol']}{_mtm_sum['initial_capital']:,.0f}",
                f"Inception {_mtm_sum['inception_date']} · Initial {_mtm_sum['currency_symbol']}{_mtm_sum['initial_capital']:,.0f}",
            ),
        )
    else:
        st.metric(
            tr("💰 基金总净值 (NAV)", "💰 Fund NAV"),
            f"{_sym}{kpis['nav']:,.0f}" if kpis else "—",
            f"{kpis['total_return']:+.2%}" if kpis else None,
            help=tr("回放窗口期末清算资产总值", "Total liquidation value at the end of the replay window"),
        )
with col2:
    if _mtm_sum is not None:
        st.metric(
            tr("💵 现金储备", "💵 Cash Reserve"),
            f"{_mtm_sum['currency_symbol']}{_mtm_sum['cash_reserve']:,.2f}",
            f"{_mtm_sum['cash_pct']:.1%}",
            help=tr("未投入现金 / 组合总净值", "Cash reserve / Operational NAV"),
        )
    else:
        st.metric(
            tr("💵 现金储备", "💵 Cash Reserve"),
            f"{_sym}{kpis['cash']:,.0f}" if kpis else "—",
            f"{kpis['cash_pct']:.1%}" if kpis and kpis.get("cash_pct") is not None else None,
            help=tr("现金 / NAV", "Cash / NAV"),
        )
with col3:
    if _mtm_sum is not None:
        st.metric(
            tr("⚖️ 仓位占比", "⚖️ Invested Ratio"),
            f"{_mtm_sum['invested_pct']:.1%}",
            f"{_mtm_sum['currency_symbol']}{_mtm_sum['market_value']:,.0f}",
            help=tr("持仓市值 / 组合总净值", "Market value / Operational NAV"),
        )
    else:
        st.metric(
            tr("⚖️ 净敞口", "⚖️ Net Exposure"),
            f"{kpis['net_exposure']:+.1%}" if kpis and kpis.get("net_exposure") is not None else "—",
            f"Gross {kpis['gross_exposure']:.1%}" if kpis and kpis.get("gross_exposure") is not None else None,
            help=tr("多头市值减空头市值；括号内为总敞口", "Long market value minus short market value; gross exposure shown as delta"),
        )
with col4:
    st.metric(
        tr("🎯 超额收益 (Alpha)", "🎯 Excess Return (Alpha)"),
        f"{kpis['excess_return']:+.2%}" if kpis else "—",
        f"vs {benchmark_ticker} {kpis['benchmark_return']:+.2%}" if kpis else None,
        help=tr("量化回放总收益减去基准收益", "Quant replay total return minus benchmark total return"),
    )
with col5:
    st.metric(
        tr("📊 夏普比率", "📊 Sharpe Ratio"),
        f"{kpis['sharpe']:.2f}" if kpis else "—",
        tr("年化", "Annualized"),
        help=tr("年化超额回报 / 波动率 (Sharpe ratio)", "Annualized excess return / volatility (Sharpe ratio)"),
    )
with col6:
    st.metric(
        tr("🛡️ 最大回撤", "🛡️ Max Drawdown"),
        f"{kpis['max_drawdown']:.2%}" if kpis else "—",
        tr(f"{kpis['n_cycles']} 次调仓", f"{kpis['n_cycles']} rebalances") if kpis else None,
        help=tr("回放窗口内的峰谷回撤", "Peak-to-trough drawdown within the replay window"),
    )

if cockpit is not None:
    st.caption(
        tr(
            f"回放窗口 {start_iso} → {end_iso} · 最后交易日 **{cockpit.last_session}** · "
            f"{kpis.get('n_orders', 0)} 笔成交",
            f"Replay window {start_iso} → {end_iso} · Last session **{cockpit.last_session}** · "
            f"{kpis.get('n_orders', 0)} fills",
        )
    )

st.divider()

tab_regime, tab_barometer, tab_book, tab_rebalance, tab_scorecard, tab_control = st.tabs([
    tr("🌐 宏观政体与 Pod 资本分配", "🌐 Macro Regime & Pod Capital Allocation"),
    tr("🔮 预测晴雨表与前瞻 Alpha", "🔮 Predictive Barometer & Forward Alpha"),
    tr("📚 投资组合底仓与价值链结构", "📚 Portfolio Book & Value Chain Structure"),
    tr("📋 调仓指令与风控熔断", "📋 Rebalance Orders & Risk Clamps"),
    tr("🏆 分析师与策略计分卡", "🏆 Analyst & Strategy Scorecard"),
    tr("🎮 CIO 指挥中心与数据同步", "🎮 CIO Control Center & Data Sync"),
])

# ── TAB 1: 宏观政体与 Pod 资本分配 ───────────────────────────────────────────
with tab_regime:
    st.subheader(tr("🌐 AI 产业宏观估值政体 (Macro AI Valuation Regime)", "🌐 Macro AI Valuation Regime"))

    try:
        regime = data.load_regime_stats(as_of)
    except Exception as exc:  # noqa: BLE001
        regime = None
        st.error(tr(f"无法读取泡沫温度计：{exc}", f"Unable to read the bubble thermometer: {exc}"))

    regime_col1, regime_col2 = st.columns([2, 3])
    with regime_col1:
        st.markdown(tr("#### 🌡️ 泡沫温度计与估值状态", "#### 🌡️ Bubble Thermometer & Valuation Regime"))
        if regime and regime["total_scored"]:
            froth_count = regime["froth_count"]
            median_gap = regime["median_gap"] or 0.0
            is_frothy = froth_count >= 3 or median_gap > 0.05
            if is_frothy:
                st.warning(
                    tr(
                        f"⚠️ **高泡沫警报期 (Elevated Froth Regime)**: 检测到 {froth_count} 只股票触发 "
                        f"Froth Flag，中位数隐含增长差额为 {median_gap:+.1%}。",
                        f"⚠️ **Elevated Froth Regime**: {froth_count} tickers triggered the "
                        f"Froth Flag; the median implied growth gap is {median_gap:+.1%}.",
                    )
                )
                rec_text = tr(
                    "CIO 建议：提高美元中性对冲比例，加大 D1 极度拉伸标的做空权重，严控多头单票上限。",
                    "CIO recommendation: raise the USD-neutral hedge ratio, increase short weight "
                    "on D1 extreme-stretch names, and cap single-name long exposure.",
                )
            else:
                st.success(
                    tr(
                        f"💎 **理性复利增长期 (Compounder Regime)**: 泡沫警报数 {froth_count} 只，"
                        f"估值拉伸中位数 {median_gap:+.1%}，基本面韧性良好。",
                        f"💎 **Compounder Regime**: {froth_count} froth warnings, median "
                        f"valuation stretch {median_gap:+.1%}, with solid fundamental resilience.",
                    )
                )
                rec_text = tr(
                    "CIO 建议：保持 ARF Thematic 多头优质高 ROE 标的分配，对冲低效产能资产。",
                    "CIO recommendation: maintain ARF Thematic long allocations to quality, "
                    "high-ROE names and hedge inefficient-capacity assets.",
                )
            st.info(rec_text)
            avg_arf_val = regime.get("avg_arf")
            avg_arf_str = f"{float(avg_arf_val):.1f}" if avg_arf_val is not None and pd.notna(avg_arf_val) else "—"
            st.markdown(
                tr(
                    f"""
            - **核心组合已覆盖 AI 标的**: {regime['total_scored']} 只
            - **触发 Froth Flag 泡沫警报**: {froth_count} 只
            - **DCF 逆向隐含增长差额 (g* vs 预期)**: {median_gap:+.1%}
            - **核心组合 ARF 平均得分**: {avg_arf_str} / 100
            - **统计快照日**: {regime['snapshot_date']}
            """,
                    f"""
            - **AI names covered in the core portfolio**: {regime['total_scored']}
            - **Froth Flag warnings triggered**: {froth_count}
            - **Reverse-DCF implied growth gap (g* vs consensus)**: {median_gap:+.1%}
            - **Average ARF score of the core portfolio**: {avg_arf_str} / 100
            - **Snapshot date**: {regime['snapshot_date']}
            """,
                )
            )
        else:
            st.info(tr("所选日期没有可用的核心组合评分。", "No core-portfolio scores are available for the selected date."))

    with regime_col2:
        st.markdown(tr("#### 🍰 多策略 Pod 资本分配权重 (Capital Slices)", "#### 🍰 Multi-Strategy Pod Capital Slices"))
        pod_df = pd.DataFrame([
            {
                "Pod": strategy.display_name or strategy.name,
                "Weight": strategy.weight,
                "Style": strategy.blend.mode,
                "Staff": ", ".join(model.name for model in strategy.models),
            }
            for strategy in spec.strategies
        ])
        fig_donut = px.pie(
            pod_df,
            names="Pod",
            values="Weight",
            hole=0.45,
            color_discrete_sequence=["#38bdf8", "#818cf8", "#34d399"],
        )
        fig_donut.update_layout(
            margin=dict(l=10, r=10, t=10, b=10),
            height=260,
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
            font=dict(color="#cbd5e1"),
        )
        st.plotly_chart(fig_donut, use_container_width=True)
        st.dataframe(pod_df, use_container_width=True, hide_index=True)

# ── TAB 2: 预测晴雨表与前瞻 Alpha ──────────────────────────────────────────
with tab_barometer:
    st.subheader(tr("🔮 4 层前瞻预测晴雨表与机会雷达 (Predictive Barometer)", "🔮 4-Layer Predictive Barometer & Opportunity Radar"))
    st.markdown(
        tr(
            """
        > **从滞后温度计到前瞻晴雨表**：传统 ARF 温度计仅测量市场*已经定价了多少*（Trailing FCF 逆向 DCF）；
        > 4 层前瞻晴雨表系统性预测**未来 1–4 个季度的超预期弹性 (Alpha)**，在财报披露前 6 周捕获一致预期修正动能。
        """,
            """
        > **From a lagging thermometer to a forward barometer**: the traditional ARF thermometer only measures
        > *how much the market has already priced* (trailing FCF reverse DCF); the 4-layer forward barometer
        > systematically forecasts **earnings-surprise elasticity (Alpha) over the next 1–4 quarters**, capturing
        > consensus-revision momentum 6 weeks ahead of earnings releases.
        """,
        )
    )

    # Point-in-time: never borrow the newest date's forecasts for a past
    # session. Missing forecasts are generated from this snapshot and written
    # back to GCS.
    fc_df = data.ensure_forecasts(as_of)

    # 1. CapEx 传导与供应链瓶颈敏感性沙盒 (Interactive Sandbox + Eco-Mesh Stress Presets)
    with st.expander(
        tr(
            "🛠️ 下游云厂商 CapEx 传导与物理产能瓶颈压力测试 (Eco-Mesh Stress Simulator)",
            "🛠️ Downstream Hyperscaler CapEx Transmission & Physical Capacity Bottleneck Stress Test "
            "(Eco-Mesh Stress Simulator)",
        ),
        expanded=False,
    ):
        _eco_preset_values = {
            "neutral": (0, 100),
            "credit_squeeze": (-25, 100),
            "bottleneck": (15, 60),
            "supercycle": (35, 90),
        }
        _eco_preset_labels = {
            "neutral": tr("基准中性 (Baseline Neutral)", "Baseline Neutral"),
            "credit_squeeze": tr("L3 信用挤压 / 生态熊市 (Credit Squeeze)", "L3 Credit Squeeze (Eco-Mesh Bear)"),
            "bottleneck": tr("HBM / EUV / CoWoS 物理瓶颈 (Bottleneck)", "HBM / EUV / CoWoS Bottleneck"),
            "supercycle": tr("云巨头 CapEx 超级周期 (Supercycle)", "Hyperscaler CapEx Supercycle"),
        }
        st.session_state.setdefault("eco_mesh_preset", "neutral")
        st.session_state.setdefault("cio_capex_shock", 0)
        st.session_state.setdefault("cio_capacity_cap", 100)

        def _on_eco_preset_change() -> None:
            p_shock, p_cap = _eco_preset_values[st.session_state["eco_mesh_preset"]]
            st.session_state["cio_capex_shock"] = p_shock
            st.session_state["cio_capacity_cap"] = p_cap

        chosen_preset = st.selectbox(
            tr("🎛️ Eco-Mesh 压力情景预设", "🎛️ Eco-Mesh Stress Preset"),
            list(_eco_preset_values),
            format_func=lambda key: _eco_preset_labels[key],
            key="eco_mesh_preset",
            on_change=_on_eco_preset_change,
        )

        sim_col1, sim_col2, sim_col3 = st.columns([2, 2, 2])
        with sim_col1:
            capex_shock = st.slider(
                tr(
                    "☁️ 下游云巨头 (MSFT/GOOGL/META) CapEx 变动冲击",
                    "☁️ Downstream Hyperscaler (MSFT/GOOGL/META) CapEx Shock",
                ),
                min_value=-30,
                max_value=60,
                step=5,
                format="%+d%%",
                key="cio_capex_shock",
                help=tr(
                    "调整下游 Hyperscaler 算力资本开支假设，实时传导至中上游硬件与光模块供应商",
                    "Adjust downstream hyperscaler compute capex assumptions and transmit them in "
                    "real time to midstream/upstream hardware and optical-module suppliers",
                ),
            )
        with sim_col2:
            capacity_cap = st.slider(
                tr(
                    "🏭 晶圆/先进封装 (CoWoS) 物理产能扩张上限",
                    "🏭 Wafer / Advanced Packaging (CoWoS) Physical Capacity Ceiling",
                ),
                min_value=20,
                max_value=120,
                step=10,
                format="%d%%",
                key="cio_capacity_cap",
                help=tr(
                    "Leontief 瓶颈夹钳：物理产能上限硬性截断名义需求拉动，防止虚假高增长（100% = 不截断基准预测）",
                    "Leontief bottleneck clamp: the physical capacity ceiling hard-caps nominal demand "
                    "pull to prevent spurious growth (100% = no clamp on the baseline forecast)",
                ),
            )
        with sim_col3:
            if capex_shock > 0:
                sim_state = tr("正向拉动", "Positive Pull")
            elif capex_shock < 0:
                sim_state = tr("削减承压", "Capex Cut Pressure")
            elif capacity_cap < 100:
                sim_state = tr("产能约束", "Capacity Constrained")
            else:
                sim_state = tr("基准中性", "Baseline Neutral")
            st.metric(
                tr("📡 传导效应状态", "📡 Transmission State"),
                sim_state,
                tr(
                    f"冲击 {capex_shock:+d}% / 产能截断 {capacity_cap}%",
                    f"Shock {capex_shock:+d}% / capacity clamp {capacity_cap}%",
                ),
            )

        from pathlib import Path

        from arf.value_chain import simulate_counterfactual

        _vc_path = Path(__file__).resolve().parents[2] / "config" / "value_chain.yaml"
        if chosen_preset == "bottleneck" or (capex_shock == 0 and capacity_cap < 100):
            graph_source = "EU:L2"
            graph_direction = "downstream"
            graph_magnitude = -(100 - capacity_cap) / 100.0
        else:
            graph_source = "US:L3"
            graph_direction = "upstream"
            graph_magnitude = capex_shock / 100.0
        graph_horizon = 18
        try:
            graph_impacts = simulate_counterfactual(
                graph_source,
                graph_magnitude,
                path=_vc_path,
                horizon_months=graph_horizon,
                direction=graph_direction,
            )
            graph_rows = [
                {"month": month, "node": node, "impact": impact}
                for month, impacts in graph_impacts.items()
                for node, impact in impacts.items()
                if abs(impact) > 1e-6
            ]
        except Exception as exc:  # noqa: BLE001 — keep CIO desk resilient if YAML is missing
            st.warning(tr(f"因果图模拟不可用：{exc}", f"Causal graph simulation unavailable: {exc}"))
            graph_rows = []
        if graph_rows:
            st.caption(
                tr(
                    f"🌐 网络因果图传导（确定性、只读）· 源节点 `{graph_source}` · "
                    f"方向 `{graph_direction}` · 冲击 `{graph_magnitude:+.0%}` · 视野 `{graph_horizon}m`",
                    f"🌐 Network causal transmission (deterministic, read-only) · "
                    f"source `{graph_source}` · direction `{graph_direction}` · "
                    f"shock `{graph_magnitude:+.0%}` · horizon `{graph_horizon}m`",
                )
            )
            st.dataframe(
                pd.DataFrame(graph_rows).sort_values(["month", "impact"]),
                use_container_width=True,
                hide_index=True,
            )

    # ── AI-CIO Autonomous Decision Packet & Thesis Watchdog ───────────────────
    st.markdown(
        tr(
            "#### 📬 AI-CIO 自主决策简报与持仓哨兵 (Autonomous Decision Packet & Thesis Watchdog)",
            "#### 📬 AI-CIO Autonomous Decision Packet & Thesis Watchdog",
        )
    )

    from arf.cio_book import book_held_tickers, resolve_cio_book_path

    # Reuse the book loaded at page top: one GCS generation probe per page load
    # instead of a second full load; parse errors were already warned about there.
    cio_book = _cio_book_top

    book_held = book_held_tickers(cio_book)
    replay_held: list[str] = []
    if cockpit is not None and not cockpit.positions.empty:
        ticker_col = "Ticker" if "Ticker" in cockpit.positions.columns else "代码"
        if ticker_col in cockpit.positions.columns:
            replay_held = cockpit.positions[ticker_col].dropna().astype(str).tolist()

    selected_book_path: str | None = None
    use_default_book = False
    held_list: list[str] | None = replay_held
    if book_held:
        book_mode = st.radio(
            tr("哨兵监控组合", "Watchdog Book Source"),
            options=("cio_book", "replay"),
            index=0,
            horizontal=True,
            format_func=lambda k: (
                tr("我的 CIO 持仓簿 (config/cio_book.yaml)", "My CIO Book (config/cio_book.yaml)")
                if k == "cio_book"
                else tr("模拟美股回放组合", "Simulated US Replay Book")
            ),
            key="cio_watchdog_book_mode",
        )
        if book_mode == "cio_book":
            # Pass book_path with held_tickers=None so custom kill conditions,
            # default shocks, and watchlist canaries all load from the book.
            held_list = None
            selected_book_path = str(resolve_cio_book_path())
            use_default_book = True
            st.caption(
                tr("当前监控持仓：", "Monitoring holdings: ")
                + " · ".join(f"`{t}`" for t in book_held)
            )

    try:
        from datetime import date as _date
        from pathlib import Path as _Path

        from arf.agent.cio_loop import build_cio_decision_packet
        from arf.forecast import _num, capex_to_customer_shocks

        # Convert multiplicative CapEx slider (% change) into additive customer
        # growth deltas.
        cust_shocks = capex_to_customer_shocks(fc_df, capex_shock) or None

        clamp_param = (capacity_cap / 100.0) if capacity_cap < 100 else 0.80

        @st.cache_data(ttl=300, show_spinner=False)
        def _cached_decision_packet(
            as_of_iso: str,
            held_tuple: tuple[str, ...] | None,
            shocks_tuple: tuple[tuple[str, float], ...] | None,
            clamp_val: float,
            lang: str,
            book_path_str: str | None,
            use_default: bool,
        ):
            return build_cio_decision_packet(
                conn=data.get_conn(),
                as_of=_date.fromisoformat(as_of_iso),
                held_tickers=list(held_tuple) if held_tuple is not None else None,
                customer_shocks=dict(shocks_tuple) if shocks_tuple is not None else None,
                max_proposals=8,
                bottleneck_clamp=clamp_val,
                lang=lang,
                book_path=_Path(book_path_str) if book_path_str else None,
                use_default_book=use_default,
            )

        packet = _cached_decision_packet(
            as_of_iso=as_of.isoformat() if hasattr(as_of, "isoformat") else str(as_of)[:10],
            held_tuple=tuple(sorted(held_list)) if held_list is not None else None,
            shocks_tuple=tuple(sorted(cust_shocks.items())) if cust_shocks is not None else None,
            clamp_val=clamp_param,
            lang=get_current_lang(),
            book_path_str=selected_book_path,
            use_default=use_default_book,
        )

        # 1. Display Watchdog Alerts
        if packet.watchdog_alerts:
            st.markdown(
                tr(
                    f"**⚠️ 哨兵触发告警 ({len(packet.watchdog_alerts)} 项)**",
                    f"**⚠️ Watchdog Alerts Triggered ({len(packet.watchdog_alerts)})**",
                )
            )
            for alert in packet.watchdog_alerts:
                alert_text = tr(
                    f"**[{alert.severity}] {alert.ticker} ({alert.name})** — `{alert.alert_type}`: "
                    f"{alert.triggered_rule} (当前值: `{alert.current_value}`) ➔ **建议: {alert.recommended_action}**",
                    f"**[{alert.severity}] {alert.ticker} ({alert.name})** — `{alert.alert_type}`: "
                    f"{alert.triggered_rule} (current: `{alert.current_value}`) ➔ **Rec: {alert.recommended_action}**",
                )
                if alert.severity == "CRITICAL":
                    st.error(alert_text)
                elif alert.severity == "WARNING":
                    st.warning(alert_text)
                else:
                    st.info(alert_text)
        else:
            st.success(
                tr(
                    "✅ 持仓哨兵监测中：未触发定量证伪规则 (Kill Conditions) 或估值泡沫熔断。",
                    "✅ Position watchdog active: no quantitative falsification rules (Kill Conditions) "
                    "or valuation froth circuit breakers triggered.",
                )
            )

        # 2. Display Proposals Table
        if packet.proposals:
            st.markdown(
                tr(
                    f"**🎯 自主交易决策建议 ({len(packet.proposals)} 项提案)**",
                    f"**🎯 Autonomous Trade Proposals ({len(packet.proposals)})**",
                )
            )
            prop_rows = []
            for p in packet.proposals:
                kills_str = "; ".join(f"{kc.metric} {kc.operator} {kc.threshold}" for kc in p.kill_conditions[:2])
                b_val = _num(p.expected_beat_pct)
                r_val = _num(p.expected_return_p50)
                prop_rows.append({
                    tr("标的代码", "Ticker"): p.ticker,
                    tr("公司", "Company"): p.name,
                    tr("区域/层级", "Leg / Layer"): f"{p.leg} / {p.layer}",
                    tr("执行动作", "Action"): p.action,
                    tr("置信度", "Conviction"): f"{p.conviction:+.2f}",
                    tr("预期超额差 (Beat)", "Expected Beat"): f"{b_val:+.1%}" if b_val is not None else "—",
                    tr("12M P50 空间", "12M P50 Upside"): f"{r_val:+.1%}" if r_val is not None else "—",
                    tr("G1–G4 门禁裁决", "G1–G4 Gate Verdict"): p.gate_verdict,
                    tr("证伪条件 (Kill Conditions)", "Kill Conditions"): kills_str,
                    tr("决策论证", "Rationale"): p.rationale,
                })
            st.dataframe(pd.DataFrame(prop_rows), use_container_width=True, hide_index=True)

        # 3. Full Markdown Brief Expander
        with st.expander(
            tr(
                "📄 查看 / 导出完整 AI-CIO 机构简报 (Markdown Decision Packet)",
                "📄 View / Export Full AI-CIO Institutional Brief (Markdown Decision Packet)",
            ),
            expanded=False,
        ):
            st.markdown(packet.markdown_brief)
            st.download_button(
                label=tr("📥 下载 Markdown 决策简报", "📥 Download Markdown Decision Brief"),
                data=packet.markdown_brief,
                file_name=f"{packet.packet_id}.md",
                mime="text/markdown",
            )
    except Exception as exc:
        st.warning(tr(f"自主 CIO 决策简报引擎运行提示: {exc}", f"Autonomous CIO decision-brief engine notice: {exc}"))

    if not fc_df.empty:
        display_df = fc_df.copy()
        if capex_shock != 0 or capacity_cap < 100:
            from arf.forecast import calibrate_eps_surprise_probability

            clamp_val = capacity_cap / 100.0
            shock_factor = 1.0 + (capex_shock / 100.0)
            # The capacity ceiling is a physical constraint on mapped
            # suppliers, not on every AI name's revenue line.
            links_df = data.load_supply_chain_links()
            suppliers = (
                set(links_df["supplier_ticker"].astype(str).str.upper())
                if not links_df.empty
                else set()
            )
            sim_preds = []
            sim_beats = []
            sim_probs = []
            for _, r in display_df.iterrows():
                base_p = r.get("predicted_rev_growth")
                base_p = float(base_p) if pd.notna(base_p) else 0.15
                cons_g = r.get("consensus_rev_growth")
                cons_g = float(cons_g) if pd.notna(cons_g) else 0.15
                sim_p = base_p * shock_factor
                if str(r.get("ticker", "")).strip().upper() in suppliers:
                    sim_p = min(sim_p, clamp_val)
                sim_b = sim_p - cons_g
                v14 = r.get("revision_velocity_14d")
                prob = calibrate_eps_surprise_probability(
                    sim_b, float(v14) if pd.notna(v14) else None
                )
                sim_preds.append(round(sim_p, 4))
                sim_beats.append(round(sim_b, 4))
                sim_probs.append(round(prob, 4))
            display_df["predicted_rev_growth"] = sim_preds
            display_df["expected_beat_pct"] = sim_beats
            display_df["eps_surprise_prob"] = sim_probs

        # 2. 前瞻晴雨表雷达散点图
        snap_df = data.load_snapshot(as_of)
        if snap_df.empty:
            snap_df = data.load_snapshot_history()

        merged_radar = display_df.copy()
        if not snap_df.empty:
            merged_radar = pd.merge(
                display_df,
                snap_df[["ticker", "name", "v_score", "arf", "market_cap_usd"]].drop_duplicates("ticker"),
                on="ticker",
                how="left",
            )
            merged_radar["v_score"] = pd.to_numeric(merged_radar["v_score"], errors="coerce").fillna(50.0)
            merged_radar["expected_beat_pct"] = pd.to_numeric(merged_radar["expected_beat_pct"], errors="coerce").fillna(0.0)
            merged_radar["eps_surprise_prob"] = pd.to_numeric(merged_radar["eps_surprise_prob"], errors="coerce").fillna(0.5)

            st.markdown(
                tr(
                    "#### 🎯 前瞻业绩超越预期 vs 滞后估值倍数 (Alpha Opportunity Radar)",
                    "#### 🎯 Forward Earnings Beat vs Lagging Valuation Multiple (Alpha Opportunity Radar)",
                )
            )
            fig_radar = px.scatter(
                merged_radar,
                x="v_score",
                y="expected_beat_pct",
                size=merged_radar["market_cap_usd"].map(lambda v: max(1e9, float(v)) if pd.notna(v) else 1e9),
                color="eps_surprise_prob",
                hover_name="ticker",
                hover_data=["predicted_rev_growth", "fair_value_p50", "expected_return_p50"],
                color_continuous_scale=["#f87171", "#fbbf24", "#34d399"],
                labels={
                    "ticker": tr("标的代码", "Ticker"),
                    "v_score": tr("滞后估值拉伸 (V-score 0-100)", "Lagging Valuation Stretch (V-score 0-100)"),
                    "expected_beat_pct": tr(
                        "前瞻超越一致预期幅度 (ĝ_ARF - Consensus)",
                        "Forward Beat vs Consensus (ĝ_ARF - Consensus)",
                    ),
                    "eps_surprise_prob": tr("超预期胜率", "Surprise Hit Rate"),
                    "predicted_rev_growth": tr("L1 预测营收增速 (ĝ)", "L1 Forecast Revenue Growth (ĝ)"),
                    "fair_value_p50": tr("基准估值 (P50)", "Base Fair Value (P50)"),
                    "expected_return_p50": tr("12月空间 (P50)", "12M Upside (P50)"),
                },
            )
            fig_radar.add_hline(y=0.0, line_dash="dash", line_color="rgba(148, 163, 184, 0.4)")
            fig_radar.add_vline(x=50.0, line_dash="dash", line_color="rgba(148, 163, 184, 0.4)")
            fig_radar.update_layout(
                height=380,
                margin=dict(l=20, r=20, t=20, b=20),
                paper_bgcolor="rgba(0,0,0,0)",
                plot_bgcolor="rgba(0,0,0,0)",
                font=dict(color="#cbd5e1"),
            )
            st.plotly_chart(fig_radar, use_container_width=True)

        # 3. 4-Layer Multi-Horizon Metrics Table
        st.markdown(
            tr(
                "#### 📑 4 层全景预测明细表 (Multi-Horizon Forecast Fan)",
                "#### 📑 4-Layer Multi-Horizon Forecast Fan",
            )
        )
        table_cols = [
            "ticker", "predicted_rev_growth", "consensus_rev_growth",
            "expected_beat_pct", "eps_surprise_prob", "revision_velocity_14d",
            "fair_value_p10", "fair_value_p50", "fair_value_p90",
            "expected_return_p50", "regime_breakout_prob",
        ]
        available_cols = [c for c in table_cols if c in display_df.columns]
        view_df = display_df[available_cols].copy()

        for col in ["predicted_rev_growth", "consensus_rev_growth", "expected_beat_pct", "expected_return_p50", "revision_velocity_14d"]:
            if col in view_df.columns:
                view_df[col] = view_df[col].map(lambda v: f"{v:+.1%}" if pd.notna(v) else "—")
        for col in ["eps_surprise_prob", "regime_breakout_prob"]:
            if col in view_df.columns:
                view_df[col] = view_df[col].map(lambda v: f"{v:.0%}" if pd.notna(v) else "—")
        ccy_map = (
            {
                str(r["ticker"]).strip().upper(): r.get("currency")
                for _, r in snapshot_df.iterrows()
            }
            if not snapshot_df.empty and "currency" in snapshot_df.columns
            else {}
        )
        symbols = (
            [
                _price_symbol(t, ccy_map.get(str(t).strip().upper()))
                for t in view_df["ticker"]
            ]
            if "ticker" in view_df.columns
            else ["$"] * len(view_df)
        )
        for col in ["fair_value_p10", "fair_value_p50", "fair_value_p90"]:
            if col in view_df.columns:
                view_df[col] = [
                    f"{sym}{v:,.2f}" if pd.notna(v) else "—"
                    for sym, v in zip(symbols, view_df[col], strict=True)
                ]

        rename_dict = {
            "ticker": tr("标的代码", "Ticker"),
            "predicted_rev_growth": tr("L1 预测营收增速 (ĝ)", "L1 Forecast Revenue Growth (ĝ)"),
            "consensus_rev_growth": tr("卖方一致增速", "Consensus Revenue Growth"),
            "expected_beat_pct": tr("预期超额差 (Beat)", "Expected Beat"),
            "eps_surprise_prob": tr("L2 超预期胜率", "L2 Surprise Hit Rate"),
            "revision_velocity_14d": tr("14天修正动能", "14D Revision Velocity"),
            "fair_value_p10": tr("L3 悲观估值 (P10)", "L3 Bear Fair Value (P10)"),
            "fair_value_p50": tr("基准估值 (P50)", "Base Fair Value (P50)"),
            "fair_value_p90": tr("乐观估值 (P90)", "L3 Bull Fair Value (P90)"),
            "expected_return_p50": tr("12月空间 (P50)", "12M Upside (P50)"),
            "regime_breakout_prob": tr("L4 筹码突破率", "L4 Regime Breakout Rate"),
        }
        view_df = view_df.rename(columns=rename_dict)
        st.caption(
            tr(
                "估值列以各标的的**交易本币**计价（A 股 ¥ / 港股 HK$ / 欧洲 €·CHF / 美股 $）。",
                "Valuation columns are quoted in each ticker's **trading currency** "
                "(A-shares ¥ / HK stocks HK$ / Europe €·CHF / US stocks $).",
            )
        )
        st.dataframe(view_df, use_container_width=True, hide_index=True)
    else:
        st.info(
            tr(
                "当前快照日暂无前瞻预测晴雨表数据，请在【CIO 指挥中心】运行预测管线。",
                "No predictive barometer data for this snapshot date. Run the forecast pipeline "
                "from the [CIO Control Center] tab.",
            )
        )

# ── TAB 3: 投资组合持仓与价值链结构 ───────────────────────────────────────────
with tab_book:
    if _mtm_by_id:
        st.subheader(
            tr(
                "💼 双轨实盘模拟组合账本 (Live MTM Ledgers)",
                "💼 Operational Portfolio Ledgers (Live MTM)",
            )
        )
        def _fmt_signed_money(amount: float, symbol: str) -> str:
            return f"+{symbol}{amount:,.2f}" if amount >= 0 else f"-{symbol}{abs(amount):,.2f}"

        def _fmt_shares(shares: float) -> str:
            if abs(shares - round(shares)) < 1e-6:
                return f"{shares:,.0f}"
            return f"{shares:,.4f}".rstrip("0").rstrip(".")

        _sum_cols = st.columns(len(_mtm_by_id))
        for _scol, (_pid, _mdata) in zip(_sum_cols, _mtm_by_id.items(), strict=False):
            _ms = _mdata["summary"]
            _label = _ms["name_en"] if _is_en_ui else _ms["name"]
            _as_of_lbl = (
                tr("尚未建仓（按成本计）", "Pre-inception (at cost)")
                if _ms.get("pre_inception")
                else f"{_ms['as_of_date']}"
            )
            _realized = float(_ms.get("realized_pnl", 0.0) or 0.0)
            _realized_zh = (
                f" · 已实现 {_fmt_signed_money(_realized, _ms['currency_symbol'])}"
                if abs(_realized) > 0.005
                else ""
            )
            _realized_en = (
                f" · Realized {_fmt_signed_money(_realized, _ms['currency_symbol'])}"
                if abs(_realized) > 0.005
                else ""
            )
            _total_pnl = float(_ms.get("total_pnl", _ms["unrealized_pnl"]))
            _scol.metric(
                _label,
                f"{_ms['currency_symbol']}{_ms['nav']:,.2f}",
                f"{_fmt_signed_money(_total_pnl, _ms['currency_symbol'])} ({_ms['total_return_pct']:+.2%})",
                help=tr(
                    f"初始 {_ms['currency_symbol']}{_ms['initial_capital']:,.0f} · 现金 {_ms['currency_symbol']}{_ms['cash_reserve']:,.2f}{_realized_zh} · 估值日 {_as_of_lbl}",
                    f"Initial {_ms['currency_symbol']}{_ms['initial_capital']:,.0f} · Cash {_ms['currency_symbol']}{_ms['cash_reserve']:,.2f}{_realized_en} · As of {_as_of_lbl}",
                ),
            )
        if active_mtm is not None:
            _ms = active_mtm["summary"]
            _pos = active_mtm["positions"].copy()
            if not _pos.empty:
                _active_label = _ms["name_en"] if _is_en_ui else _ms["name"]
                st.markdown(
                    tr(
                        f"##### 📑 当前选中组合明细 · **{_active_label}**（建仓日 {_ms['inception_date']}）",
                        f"##### 📑 Selected Operational Ledger · **{_active_label}** (Inception {_ms['inception_date']})",
                    )
                )
                _disp = pd.DataFrame({
                    tr("代码", "Ticker"): _pos["ticker"],
                    tr("公司", "Company"): _pos["name"],
                    tr("层级", "Layer"): _pos["layer"],
                    tr("币种", "Ccy"): _pos["currency"],
                    tr("持股数", "Shares"): _pos["shares"].map(_fmt_shares),
                    tr("建仓均价", "Cost Basis"): _pos["cost_basis"].map(lambda v: f"{v:,.2f}"),
                    tr("最新价", "Live Price"): _pos["live_price"].map(lambda v: f"{v:,.2f}"),
                    tr(f"市值 ({_ms['currency']})", f"Value ({_ms['currency']})"): _pos["market_value_base"].map(lambda v: f"{v:,.2f}"),
                    tr(f"浮盈 ({_ms['currency']})", f"P&L ({_ms['currency']})"): _pos["pnl_base"].map(lambda v: _fmt_signed_money(float(v), _ms["currency_symbol"])),
                    tr("收益率", "Return"): _pos["return_pct"].map(lambda v: f"{v:+.2%}"),
                    tr("权重", "Weight"): _pos["weight_pct"].map(lambda v: f"{v:.1%}"),
                    "ARF": _pos["arf"].map(lambda v: f"{v:.1f}" if pd.notna(v) else "—"),
                    "D": _pos["decile"].map(lambda v: f"D{int(v)}" if pd.notna(v) else "—"),
                    tr("风控", "Flags"): [
                        ("★" if f else "") + ("⚠" if s else "")
                        for f, s in zip(_pos["froth_flag"], _pos["solvency_stress_flag"], strict=True)
                    ],
                })
                st.dataframe(_disp, use_container_width=True, hide_index=True)

            _visible_trades = active_mtm.get("trade_log", [])
            if _visible_trades:
                with st.expander(
                    tr("🧾 调仓成交日志 (Trade Log)", "🧾 Rebalance Trade Log"),
                    expanded=False,
                ):
                    _tl_rows = [
                        {
                            tr("日期", "Date"): t.trade_date.isoformat(),
                            tr("方向", "Action"): t.action,
                            tr("代码", "Ticker"): t.ticker,
                            tr("股数", "Shares"): _fmt_shares(t.shares),
                            tr("成交价", "Price"): f"{t.price:,.2f}",
                            tr("币种", "Ccy"): t.currency,
                            tr(
                                f"已实现盈亏 ({_ms['currency']})",
                                f"Realized P&L ({_ms['currency']})",
                            ): (
                                _fmt_signed_money(float(t.realized_pnl), _ms["currency_symbol"])
                                if t.realized_pnl is not None
                                else "—"
                            ),
                            tr("逻辑", "Rationale"): t.rationale,
                        }
                        for t in _visible_trades
                    ]
                    st.dataframe(
                        pd.DataFrame(_tl_rows),
                        use_container_width=True,
                        hide_index=True,
                    )

            _mtm_hist = data.load_portfolio_mtm_history(
                active_portfolio.id, end_date=as_of
            )
            if len(_mtm_hist) >= 2:
                _hist = _mtm_hist.sort_values("as_of_date").copy()
                _hist["date"] = pd.to_datetime(_hist["as_of_date"])
                _nav_base = float(_hist["nav"].iloc[0])
                _chart_series: dict[str, object] = {
                    "Date": _hist["date"],
                    tr("实盘组合净值 (Base=100)", "Live Portfolio NAV (Base=100)"): (
                        (_hist["nav"].astype(float) / _nav_base) * 100.0
                        if _nav_base > 0
                        else _hist["nav"].astype(float)
                    ),
                }
                if "benchmark_close" in _hist.columns:
                    # Anchor benchmark rebase strictly to row 0 so both curves share the same base date.
                    _first_b = _hist["benchmark_close"].iloc[0]
                    if pd.notna(_first_b) and float(_first_b) > 0:
                        _b_base = float(_first_b)
                        _chart_series[
                            f"{active_portfolio.benchmark} (Base=100)"
                        ] = (_hist["benchmark_close"].astype(float) / _b_base) * 100.0
                _hist_df = pd.DataFrame(_chart_series).melt(
                    id_vars="Date", var_name="Series", value_name="Index"
                )
                _fig_mtm = px.line(
                    _hist_df,
                    x="Date",
                    y="Index",
                    color="Series",
                    title=tr(
                        f"📈 实盘组合净值走势 (vs. {active_portfolio.benchmark})",
                        f"📈 Live Operational NAV Curve (vs. {active_portfolio.benchmark})",
                    ),
                )
                _fig_mtm.update_layout(height=300, margin=dict(l=10, r=10, t=40, b=10))
                st.plotly_chart(_fig_mtm, use_container_width=True)
            else:
                st.caption(
                    tr(
                        "实盘净值曲线将在每个亚盘（16:45 CST）及美盘（06:30 CST）收盘任务运行后自动累积。",
                        "Live operational NAV curve accumulates automatically after each Asia (16:45 CST) "
                        "and US (06:30 CST) post-close daily-mtm run.",
                    )
                )
        st.divider()

    st.subheader(tr("📚 量化回放模拟持仓与 5 层价值链分布 (arf.fund Simulation Book)", "📚 Quant Simulation Book & 5-Layer Value Chain Distribution (arf.fund)"))
    if cockpit is None or cockpit.positions.empty:
        st.info(tr("没有可展示的回放持仓：回放尚未完成或当前日期区间日线尚未同步。", "No replay positions to show yet: replay pending or recent bars not synced."))
    else:
        st.markdown(tr(f"##### 📑 最后交易日持仓 · {cockpit.last_session}", f"##### 📑 Positions as of Last Session · {cockpit.last_session}"))
        shown = cockpit.positions.copy()
        weight_col = "Portfolio Weight" if "Portfolio Weight" in shown.columns else "组合权重"
        shown[weight_col] = shown[weight_col].map(lambda v: f"{v:+.1%}")
        st.dataframe(shown, use_container_width=True, hide_index=True)

        st.markdown(
            tr(
                "##### 🍰 Jensen Huang 5 层价值链风险暴露",
                "##### 🍰 Jensen Huang 5-Layer Value Chain Exposure",
            )
        )
        fig_bar = px.bar(
            cockpit.layer_exposure,
            x="Layer",
            y="Exposure",
            color="Exposure",
            color_continuous_scale=["#f87171", "#94a3b8", "#38bdf8"],
        )
        fig_bar.update_layout(
            margin=dict(l=10, r=10, t=10, b=10),
            height=320,
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
            font=dict(color="#cbd5e1"),
        )
        st.plotly_chart(fig_bar, use_container_width=True)

# ── TAB 3: 调仓指令与风控熔断 ────────────────────────────────────────────────
with tab_rebalance:
    st.subheader(tr("📋 调仓指令与风控审计 (T+1 Execution Pipeline)", "📋 Rebalance Orders & Risk Audit (T+1 Execution Pipeline)"))
    if cockpit is None:
        st.info(tr("没有可展示的调仓记录：回放尚未完成。", "No rebalance records to show: the replay has not completed."))
    else:
        st.markdown(
            tr(
                "根据 **Decide at T, Execute at T+1** 铁律，以下订单来自回放引擎的实际决策与撮合记录：",
                "Under the **Decide at T, Execute at T+1** rule, the orders below come from the replay "
                "engine's actual decisions and fills:",
            )
        )
        col_orders, col_clamps = st.columns([3, 2])
        with col_orders:
            st.markdown(tr("##### 🎯 报单票据 (Orders)", "##### 🎯 Order Tickets (Orders)"))
            if cockpit.order_note:
                st.caption(cockpit.order_note)
            if cockpit.staged_orders.empty:
                st.info(tr("该交易日没有产生订单。", "No orders were generated on this session."))
            else:
                st.dataframe(cockpit.staged_orders, use_container_width=True, hide_index=True)
        with col_clamps:
            st.markdown(tr("##### 🛡️ 主风控硬阈值触发日志 (Risk Clamps)", "##### 🛡️ Main Risk Hard-Limit Trigger Log (Risk Clamps)"))
            if cockpit.clamps.empty:
                st.info(tr("该周期没有触发风控阈值。", "No risk limits were triggered in this period."))
            else:
                st.dataframe(cockpit.clamps, use_container_width=True, hide_index=True)
        for note in cockpit.notes:
            st.caption(f"ℹ️ {note}")

# ── TAB 4: 分析师与策略计分卡 ────────────────────────────────────────────────
with tab_scorecard:
    st.subheader(tr("🏆 分析师与策略量化计分卡 (Scorecard)", "🏆 Analyst & Strategy Quantitative Scorecard"))
    st.caption(
        tr(
            "基于回放期间的前瞻预测与实际价格反馈（无前视偏误）统计：",
            "Computed from forward forecasts and realized price feedback during the replay (no look-ahead bias):",
        )
    )

    scorecard = cockpit.scorecard if cockpit is not None else None
    if scorecard is None:
        st.info(
            tr(
                "计分卡不可用：回放尚未完成，或窗口内没有足够的决策记录。",
                "Scorecard unavailable: the replay has not completed, or there are not enough "
                "decision records in the window.",
            )
        )
    else:
        col_analyst, col_strat = st.columns(2)
        with col_analyst:
            st.markdown(tr("##### 🧑‍💼 分析师能力评估 (Analyst Performance)", "##### 🧑‍💼 Analyst Performance"))
            analysts_score = pd.DataFrame([
                {
                    "Analyst": row.name,
                    "Views": row.n_views,
                    "Hit Rate": row.hit_rate,
                    "Slugging": row.slugging,
                    "IC": row.ic_mean,
                    "Dates": row.n_dates,
                }
                for row in scorecard.analysts
            ])
            st.dataframe(
                analysts_score.style.format({
                    "Hit Rate": "{:.1%}", "Slugging": "{:.2f}×", "IC": "{:+.3f}",
                }, na_rep="—"),
                use_container_width=True,
                hide_index=True,
            )
        _pnl_col = f"P&L ({_sym.strip()})"
        with col_strat:
            st.markdown(tr("##### 💼 策略 Pod 盈亏归因 (Strategy Attribution)", "##### 💼 Strategy Pod P&L Attribution"))
            strategy_score = pd.DataFrame([
                {
                    "Strategy": row.name,
                    "Periods": row.n_periods,
                    _pnl_col: row.pnl,
                    "Return": row.return_pct,
                    "Win Rate": row.win_rate,
                    "Max DD": row.max_drawdown_pct,
                }
                for row in scorecard.strategies
            ])
            st.dataframe(
                strategy_score.style.format({
                    _pnl_col: "{:,.0f}", "Return": "{:+.2%}",
                    "Win Rate": "{:.1%}", "Max DD": "{:.2%}",
                }, na_rep="—"),
                use_container_width=True,
                hide_index=True,
            )

# ── TAB 5: CIO 指挥中心与数据同步 ────────────────────────────────────────────
with tab_control:
    st.subheader(tr("🎮 CIO 控制中心与数据同步 (Control Center)", "🎮 CIO Control Center & Data Sync"))
    st.caption(
        tr(
            "生产环境的数据源是 GCS 中的权威 arf.db；Lighthouse 定时把中国腿推送进同一对象。",
            "In production the source of truth is the authoritative arf.db in GCS; Lighthouse "
            "pushes the China leg into the same object on a schedule.",
        )
    )
    _is_operator = can_operate()
    if not _is_operator:
        render_operator_action_hint(tr("数据同步与前瞻计算写回", "Data sync and forecast persistence"))

    st.session_state.setdefault("cio_halted", False)
    halted = bool(st.session_state["cio_halted"])

    if halted:
        st.error(tr("🛑 **本会话已冻结**：驾驶舱操作已锁定。解除后需重新运行回放。", "🛑 **Session frozen**: cockpit operations are locked. Re-run the replay after unfreezing."))
    else:
        st.success(tr("🟢 **ACTIVE NORMAL**：回放只读运行，未发现挂起风控违规。", "🟢 **ACTIVE NORMAL**: replay running read-only; no pending risk violations found."))

    try:
        freshness = data.load_data_freshness()
    except Exception as exc:  # noqa: BLE001
        freshness = {"legs": {}, "runs": {}}
        st.warning(tr(f"无法读取数据新鲜度：{exc}", f"Unable to read data freshness: {exc}"))

    from arf.cloud_sync import SyncResult, gcs_blob_info, sync_dual_cloud

    @st.cache_data(ttl=300, show_spinner=False)
    def _blob_info() -> dict[str, object]:
        return gcs_blob_info()

    act_col1, act_col2, act_col3 = st.columns(3)

    with act_col1:
        st.markdown(tr("#### ☁️ 1. 刷新权威数据", "#### ☁️ 1. Refresh Authoritative Data"))
        st.caption(tr("GCS 模式：丢弃缓存并重新下载权威 arf.db。", "GCS mode: discard the cache and re-download the authoritative arf.db."))
        if st.button(
            tr("🔄 刷新数据", "🔄 Refresh Data"),
            use_container_width=True,
            disabled=halted or not _is_operator,
        ):
            with st.spinner(tr("正在刷新…", "Refreshing…")):
                report: dict[str, SyncResult] = {}
                if os.getenv("DATA_SOURCE", "local").lower() == "gcs":
                    try:
                        data.refresh_data()
                        data.get_conn()  # forces a fresh download
                        report["gcs"] = SyncResult(
                            "gcs", "ok", "re-downloaded the authoritative GCS database"
                        )
                    except Exception as exc:  # noqa: BLE001
                        report["gcs"] = SyncResult("gcs", "error", str(exc))
                    report["lighthouse"] = SyncResult(
                        "lighthouse",
                        "skipped",
                        "Lighthouse publishes the China leg to GCS on its systemd timer.",
                    )
                else:
                    report = sync_dual_cloud(
                        data.get_db_path(), connection=data.get_conn()
                    )
                    data.refresh_data()
            st.session_state["cio_sync_report"] = {
                name: (result.status, result.message, result.rows)
                for name, result in report.items()
            }
            st.rerun()

        for name, (status, message, rows) in st.session_state.get("cio_sync_report", {}).items():
            if status == "error":
                st.error(f"{name}: {message}")
            elif status == "skipped":
                st.info(f"{name}: {message}")
            else:
                suffix = f" · {rows}" if rows else ""
                st.success(f"{name}: {message}{suffix}")

        blob = _blob_info()
        if blob:
            st.caption(
                f"GCS: gs://{blob.get('bucket')}/{blob.get('object')} · "
                f"{(blob.get('size') or 0) / 1e6:.1f} MB · updated {blob.get('updated')}"
            )
        legs = freshness.get("legs", {})
        if legs:
            st.caption(
                tr("最新快照 · ", "Latest snapshot · ") + " · ".join(f"{leg}: {latest}" for leg, latest in legs.items())
            )
        runs = freshness.get("runs", {})
        if runs:
            st.caption(
                tr("最近运行 · ", "Latest runs · ") + " · ".join(
                    f"{source}: {started} ({status})"
                    for source, (started, status) in runs.items()
                )
            )

    with act_col2:
        st.markdown(tr("#### ⚡ 2. 模拟实盘状态", "#### ⚡ 2. Paper Trading Status"))
        st.caption(
            tr(
                "本环境未部署持久化 paper fund；驾驶舱展示的是只读回放。",
                "No persistent paper fund is deployed in this environment; the cockpit shows a read-only replay.",
            )
        )
        st.info(
            tr(
                "Cloud Run 生产容器没有持久磁盘，因此驾驶舱以只读内存回放模式运行，"
                "不执行或伪造持久化模拟盘推进。",
                "The Cloud Run production container has no persistent disk, so the cockpit runs "
                "read-only in-memory replay without executing or faking persistent paper-fund ticks.",
            )
        )

    with act_col3:
        st.markdown(tr("#### 📈 3. 重新回放", "#### 📈 3. Re-run Replay"))
        _leg_label_zh = "中国 A+H" if active_leg == "China" else "美股"
        _leg_label_en = "China A+HK" if active_leg == "China" else "US"
        if _is_pre_inception:
            st.caption(
                tr(
                    "所选快照早于组合建仓日，暂未运行回放。",
                    "Selected snapshot precedes portfolio inception; replay inactive.",
                )
            )
        else:
            _cap_suffix_zh = "（滚动 365 天）" if _window_capped_365 else ""
            _cap_suffix_en = " (rolling 365D)" if _window_capped_365 else ""
            st.caption(
                tr(
                    f"窗口 {start_iso} → {end_iso}{_cap_suffix_zh}，{len(replay_universe)} 只{_leg_label_zh} AI 标的。",
                    f"Window {start_iso} → {end_iso}{_cap_suffix_en}, {len(replay_universe)} {_leg_label_en} AI names.",
                )
            )
        if st.button(
            tr("🚀 重新运行回放", "🚀 Re-run Replay"),
            use_container_width=True,
            disabled=halted or not _is_operator,
        ):
            st.cache_data.clear()
            st.rerun()

        # In GCS mode the DuckDB is a temp download. Forecast rows generated
        # there are now uploaded back (guarded by the object generation), so
        # the button can persist instead of pretending the write is lost.
        if st.button(
            tr("🔮 计算并保存前瞻晴雨表", "🔮 Compute & Save Predictive Barometer"),
            use_container_width=True,
            disabled=halted or not _is_operator,
        ):
            with st.spinner(tr("正在计算 4 层前瞻预测晴雨表…", "Computing the 4-layer predictive barometer…")):
                from arf.forecast import generate_forecasts_for_universe
                conn = data.get_conn()
                generate_forecasts_for_universe(as_of, conn, persist=True)
                data.persist_db_to_gcs()
                st.cache_data.clear()
                st.rerun()
        if data.DATA_SOURCE == "gcs":
            st.caption(
                tr(
                    "GCS 模式：前瞻预测在临时副本生成后自动回传 `arf.db`；"
                    "若管线已写入更新版本，回传会安全跳过。",
                    "GCS mode: forecasts are generated on a temporary copy and `arf.db` is "
                    "uploaded back automatically; if the pipeline has written a newer version, "
                    "the upload is safely skipped.",
                )
            )

    st.divider()
    st.markdown(tr("#### 🛡️ 风控冻结开关 (Session Kill-Switch)", "#### 🛡️ Session Kill-Switch"))
    st.caption(
        tr(
            "本环境没有持久化账本，此开关只冻结当前浏览器会话中的驾驶舱操作；"
            "它不会改写 GCS 中的数据，也不会阻止其他会话。",
            "This environment has no persistent ledger; this switch only freezes cockpit "
            "operations in the current browser session. It does not modify data in GCS and "
            "does not block other sessions.",
        )
    )
    c_halt1, c_halt2 = st.columns([1, 4])
    with c_halt1:
        if halted:
            if st.button(
                tr("✅ 解除冻结", "✅ Unfreeze"),
                use_container_width=True,
                disabled=not _is_operator,
            ):
                st.session_state["cio_halted"] = False
                st.rerun()
        else:
            if st.button(
                tr("🛑 冻结本会话", "🛑 Freeze This Session"),
                type="primary",
                use_container_width=True,
                disabled=not _is_operator,
            ):
                st.session_state["cio_halted"] = True
                st.rerun()
    with c_halt2:
        state_text = "🛑 **SESSION FROZEN**" if halted else "🟢 **ACTIVE NORMAL**"
        st.caption(tr(f"当前会话状态：{state_text}", f"Current session state: {state_text}"))
