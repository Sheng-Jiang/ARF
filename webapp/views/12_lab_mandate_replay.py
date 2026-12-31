"""US $100K mandate replay laboratory."""

from datetime import date

import streamlit as st

from arf.cio import (
    build_cockpit,
    default_mandate_path,
    fetch_benchmark,
    replay_window,
    run_replay,
)
from arf.fund import load_spec
from webapp import data
from webapp.auth import require_role
from webapp.mobile import inject_mobile_css
from webapp.ui import badge_computed, get_current_lang, render_context_bar, render_sidebar, tr

st.set_page_config(
    page_title=tr("ARF — 多空委托回放", "ARF — Mandate Replay"),
    page_icon="🧪",
    layout="wide",
)
inject_mobile_css()
require_role("viewer", section_title=tr("多空委托回放", "Mandate Replay"))

selected = render_sidebar()
if selected is None:
    st.info(tr("请在左侧选择快照日期。", "Select a snapshot date in the sidebar."))
    st.stop()
as_of = data.latest_scored_date(selected, leg="US")
if as_of is None:
    st.error(tr("没有可回放的美股快照。", "No scored US snapshot is available for replay."))
    st.stop()

st.title(tr("多空委托回放 ($100K L/S)", "Mandate Replay ($100K L/S)"))
st.warning(tr("🧪 模拟环境 — 不代表真实资金。", "Simulation — not live capital."))
render_context_bar(as_of, sim_mode=True)
badge_computed("Replay")

if st.button(tr("运行 120 日回放", "Run 120-Day Replay"), type="primary"):
    start, end = replay_window(as_of, days=120)
    snapshot = data.load_snapshot(as_of)
    leg_rows = snapshot[snapshot["leg"] == "US"] if "leg" in snapshot.columns else snapshot
    if "cohort" in leg_rows.columns:
        leg_rows = leg_rows[leg_rows["cohort"].fillna("core").isin(["core", "newcomer"])]
    universe = tuple(sorted(leg_rows["ticker"].dropna().astype(str).unique()))
    try:
        mandate_path = default_mandate_path()
        spec = load_spec(mandate_path)
        prices = data.load_price_history(
            universe,
            date.fromisoformat(start),
            date.fromisoformat(end),
        )
        prices[spec.benchmark] = fetch_benchmark(
            spec.benchmark,
            date.fromisoformat(start),
            date.fromisoformat(end),
        )
        replay = run_replay(
            snapshots_df=data.load_snapshot_history(),
            prices=prices,
            mandate_path=str(mandate_path),
            universe=list(universe),
            start=start,
            end=end,
        )
        cockpit = build_cockpit(
            replay,
            snapshot_df=leg_rows,
            spec_path=mandate_path,
            lang=get_current_lang(),
            currency="USD",
        )
        st.caption(tr(f"回放至 {cockpit.last_session}", f"Replay through {cockpit.last_session}"))
        if not cockpit.positions.empty:
            shown = cockpit.positions.copy()
            weight_col = "Portfolio Weight" if "Portfolio Weight" in shown.columns else "组合权重"
            shown[weight_col] = shown[weight_col].map(lambda v: f"{v:+.1%}")
            st.dataframe(shown, use_container_width=True, hide_index=True)
        else:
            st.info(tr("回放没有可展示的持仓。", "The replay produced no positions to display."))
        if not cockpit.staged_orders.empty:
            st.subheader(tr("T+1 调仓指令", "T+1 Rebalance Orders"))
            st.dataframe(cockpit.staged_orders, use_container_width=True, hide_index=True)
        if not cockpit.clamps.empty:
            st.subheader(tr("风控熔断", "Risk Clamps"))
            st.dataframe(cockpit.clamps, use_container_width=True, hide_index=True)
    except Exception as exc:  # noqa: BLE001
        st.error(tr(f"回放失败：{exc}", f"Replay failed: {exc}"))
else:
    st.caption(tr("回放只在用户触发时运行。", "The replay runs only when explicitly triggered."))
