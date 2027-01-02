"""Shared live operational portfolio ledger renderer."""

from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd
import plotly.express as px
import streamlit as st

from arf.cio_book import (
    CIOBook,
    book_held_tickers,
    evaluate_portfolio_mtm,
    evaluate_portfolio_policy,
    get_portfolio,
    load_cio_book,
)
from webapp import data
from webapp.ui import badge_computed, tr


def _fmt_signed_money(amount: float, symbol: str) -> str:
    sign = "+" if amount >= 0 else "-"
    return f"{sign}{symbol}{abs(amount):,.2f}"


def _fmt_shares(shares: float) -> str:
    if abs(shares - round(shares)) < 1e-6:
        return f"{shares:,.0f}"
    return f"{shares:,.4f}".rstrip("0").rstrip(".")


def render_pre_inception_notice(inception_date: date) -> None:
    """Explain how a book is valued before its inception date."""
    st.info(
        tr(
            f"账本于 {inception_date.isoformat()} 建仓；更早的快照按建仓成本计值，盈亏为零。",
            f"Book opened {inception_date.isoformat()}; earlier snapshots value holdings at inception cost basis with zero P&L.",
        )
    )


@st.cache_data(ttl=300, show_spinner=False)
def _cached_operational_book_mtms(
    book_json: str,
    snapshot_df: pd.DataFrame,
    as_of: date,
    db_version: str,
) -> dict[str, dict[str, Any]]:
    """Compute MTM and key the cache by book contents, date, and DB generation."""
    book = CIOBook.model_validate_json(book_json)
    tickers_set = set(book_held_tickers(book))
    tickers_set.update(
        trade.ticker.strip().upper()
        for portfolio in book.portfolios
        for trade in portfolio.trade_log
        if trade.ticker.strip()
    )
    tickers = tuple(sorted(tickers_set))
    price_frames = data.load_price_history(tickers, as_of, as_of)
    latest_prices: dict[str, tuple[date, float]] = {}
    for ticker, frame in price_frames.items():
        if frame is not None and not frame.empty:
            row = frame.sort_values("date").iloc[-1]
            close = row.get("close")
            if pd.notna(close) and float(close) > 0:
                latest_prices[ticker.upper()] = (pd.Timestamp(row["date"]).date(), float(close))

    return {
        portfolio.id: evaluate_portfolio_mtm(
            portfolio,
            snapshot_df,
            latest_prices=latest_prices,
            as_of=as_of,
        )
        for portfolio in book.portfolios
    }


def evaluate_operational_book_mtms(
    book: CIOBook | None,
    snapshot_df: pd.DataFrame,
    as_of: date,
) -> dict[str, dict[str, Any]]:
    """Compute cached live MTM ledgers from stored prices without running a replay."""
    if book is None:
        return {}
    return _cached_operational_book_mtms(
        book.model_dump_json(),
        snapshot_df,
        as_of,
        data.get_db_version(),
    )


def render_operational_book(portfolio_id: str, as_of: date) -> None:
    """Render one live operational ledger without running an analytical replay."""
    badge_computed("MTM Ledger")

    try:
        book = load_cio_book()
        snapshot = data.load_snapshot(as_of)
        mtm_by_id = evaluate_operational_book_mtms(book, snapshot, as_of)
    except Exception as exc:  # noqa: BLE001
        st.error(tr(f"无法加载运营账本：{exc}", f"Unable to load operational books: {exc}"))
        return

    portfolio = get_portfolio(book, portfolio_id)
    mtm = mtm_by_id.get(portfolio_id)
    if portfolio is None or mtm is None:
        st.error(tr(f"找不到账本：{portfolio_id}", f"Portfolio not found: {portfolio_id}"))
        return

    summary = mtm["summary"]
    positions = mtm["positions"].copy()

    if as_of < portfolio.inception_date:
        render_pre_inception_notice(portfolio.inception_date)

    symbol = summary["currency_symbol"]
    cols = st.columns(6)
    cols[0].metric(tr("运营 NAV", "Operational NAV"), f"{symbol}{summary['nav']:,.2f}")
    cols[1].metric(tr("现金储备", "Cash Reserve"), f"{summary['cash_pct']:.1%}")
    cols[2].metric(
        tr("投资比例", "Invested Ratio"),
        f"{float(summary['invested_pct']):.1%}",
    )
    cols[3].metric(tr("已实现 P&L", "Realized P&L"), _fmt_signed_money(summary["realized_pnl"], symbol))
    cols[4].metric(tr("浮动 P&L", "Open Unrealized P&L"), _fmt_signed_money(summary["unrealized_pnl"], symbol))
    cols[5].metric(
        tr("区间收益", "Total Return"),
        f"{summary['total_return_pct']:+.2%}",
    )

    history = data.load_portfolio_mtm_history(portfolio_id, end_date=as_of)
    if len(history) >= 2:
        hist = history.sort_values("as_of_date").copy()
        hist["Date"] = pd.to_datetime(hist["as_of_date"])
        base_nav = float(hist["nav"].iloc[0])
        chart = pd.DataFrame({
            "Date": hist["Date"],
            tr("实盘组合净值 (Base=100)", "Live Portfolio NAV (Base=100)"): (
                hist["nav"].astype(float) / base_nav * 100.0 if base_nav > 0 else hist["nav"].astype(float)
            ),
        })
        if "benchmark_close" in hist.columns:
            first_bench = hist["benchmark_close"].iloc[0]
            if pd.notna(first_bench) and float(first_bench) > 0:
                bench = tr(portfolio.benchmark, portfolio.benchmark)
                chart[bench] = hist["benchmark_close"].astype(float) / float(first_bench) * 100.0
        chart = chart.melt(id_vars="Date", var_name="Series", value_name="Index")
        fig = px.line(chart, x="Date", y="Index", color="Series")
        fig.update_layout(height=300, margin=dict(l=10, r=10, t=20, b=10))
        st.plotly_chart(fig, use_container_width=True)
    else:
        st.caption(tr("净值曲线将在收盘任务累积后展示。", "The NAV curve will appear after post-close runs accumulate history."))

    st.subheader(tr("持仓明细", "Open Positions"))
    if positions.empty:
        st.info(tr("当前没有开放持仓。", "There are no open positions."))
    else:
        display = pd.DataFrame({
            tr("代码", "Ticker"): positions["ticker"],
            tr("公司", "Company"): positions["name"],
            tr("层级", "Layer"): positions["layer"],
            tr("币种", "Ccy"): positions["currency"],
            tr("持股数", "Shares"): positions["shares"].map(_fmt_shares),
            tr("建仓均价", "Cost Basis"): positions["cost_basis"].map(lambda v: f"{v:,.2f}"),
            tr("最新价", "Live Price"): positions["live_price"].map(lambda v: f"{v:,.2f}"),
            tr("市值", "Value"): positions["market_value_base"].map(lambda v: f"{v:,.2f}"),
            tr("盈亏", "P&L"): positions["pnl_base"].map(lambda v: _fmt_signed_money(float(v), symbol)),
            tr("收益率", "Return"): positions["return_pct"].map(lambda v: f"{v:+.2%}"),
            tr("权重", "Weight"): positions["weight_pct"].map(lambda v: f"{v:.1%}"),
            "ARF": positions["arf"].map(lambda v: f"{v:.1f}" if pd.notna(v) else "—"),
            "D": positions["decile"].map(lambda v: f"D{int(v)}" if pd.notna(v) else "—"),
            tr("风控", "Flags"): [
                ("★" if froth else "") + ("⚠" if stress else "")
                for froth, stress in zip(positions["froth_flag"], positions["solvency_stress_flag"], strict=True)
            ],
        })
        st.dataframe(display, use_container_width=True, hide_index=True)

    st.subheader(tr("价值链与集中度检查", "Value-Chain & Concentration Check"))
    if positions.empty:
        st.caption(tr("没有持仓可计算。", "No positions available for allocation checks."))
    else:
        policy = evaluate_portfolio_policy(positions)
        l1_l3 = float(policy["l1_l3_weight"])
        l4_l5 = float(policy["l4_l5_weight"])
        largest = float(policy["max_single_weight"])
        max_cluster = float(policy["max_cluster_weight"])
        max_cluster_name = str(policy["max_cluster_name"] or "—")
        c1, c2, c3, c4 = st.columns(4)
        c1.metric(tr("L1-L3 权重", "L1-L3 Weight"), f"{l1_l3:.1%}")
        c2.metric(tr("L4-L5 权重", "L4-L5 Weight"), f"{l4_l5:.1%}")
        c3.metric(tr("最大单因子暴露", "Largest Single Exposure"), f"{largest:.1%}")
        c4.metric(
            tr("最大子因子簇", "Largest Sub-Factor Cluster"),
            f"{max_cluster:.1%}",
            delta=max_cluster_name,
            delta_color="off",
        )
        for veto in policy["vetoes"]:
            st.error(tr(veto["message_zh"], veto["message_en"]))
        for warn in policy["warnings"]:
            st.warning(tr(warn["message_zh"], warn["message_en"]))

    trades = mtm.get("trade_log", [])
    if trades:
        with st.expander(tr("调仓成交日志", "Rebalance Trade Log"), expanded=False):
            st.dataframe(pd.DataFrame([{
                tr("日期", "Date"): trade.trade_date.isoformat(),
                tr("方向", "Action"): trade.action,
                tr("代码", "Ticker"): trade.ticker,
                tr("股数", "Shares"): _fmt_shares(trade.shares),
                tr("成交价", "Price"): f"{trade.price:,.2f}",
                tr("逻辑", "Rationale"): trade.rationale,
            } for trade in trades]), use_container_width=True, hide_index=True)
