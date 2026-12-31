"""Point-in-time replay and lead-lag empirical audits."""

import json

import duckdb
import pandas as pd
import streamlit as st

from arf.replay import ReplayConfig, run_replay_audit
from arf.strategy.lead_lag import LeadLagConfig, compute_lead_lag_study, load_study_inputs
from webapp import data
from webapp.auth import require_role
from webapp.mobile import inject_mobile_css
from webapp.ui import badge_computed, render_context_bar, render_sidebar, tr

st.set_page_config(
    page_title=tr("ARF — 时点回放与领先滞后", "ARF — Empirical & Lead-Lag Audits"),
    page_icon="🔬",
    layout="wide",
)
inject_mobile_css()
require_role("viewer", section_title=tr("时点回放与领先滞后", "Empirical & Lead-Lag Audits"))

selected = render_sidebar()
if selected is None:
    st.info(tr("请在左侧选择快照日期。", "Select a snapshot date in the sidebar."))
    st.stop()
as_of = data.latest_scored_date(selected)
if as_of is None:
    st.error(tr("没有可审计的快照。", "No snapshot is available for audit."))
    st.stop()

st.title(tr("时点回放与领先滞后", "Empirical & Lead-Lag Audits"))
render_context_bar(as_of, sim_mode=True)
badge_computed("Empirical Audit")

pit_tab, lead_tab = st.tabs([
    tr("时点回放审计", "Point-in-Time Replay Audit"),
    tr("CapEx→EPS 领先滞后", "CapEx→EPS Lead-Lag"),
])

with pit_tab:
    c1, c2, c3 = st.columns(3)
    strict = c1.checkbox(tr("严格时点", "Strict point-in-time"), value=True)
    core_only = c2.checkbox(tr("仅核心池", "Core cohort only"), value=True)
    horizons = c3.multiselect(
        tr("前瞻窗口", "Forward horizons"),
        [30, 90, 180, 365],
        default=[30, 90, 365],
    )
    if horizons:
        try:
            cursor = data.get_cursor()
            try:
                audit = run_replay_audit(
                    cursor,
                    as_of,
                    ReplayConfig(
                        horizons_days=tuple(sorted(horizons)),
                        core_only=core_only,
                        strict_point_in_time=strict,
                    ),
                )
            finally:
                cursor.close()
            payload = audit.model_dump(mode="json")
            m1, m2, m3 = st.columns(3)
            m1.metric(tr("可见快照", "Visible snapshots"), payload["snapshot_count"])
            m2.metric(tr("审计修订批次", "Revision runs"), payload["revision_runs_checked"])
            m3.metric(tr("审计行数", "Rows checked"), payload["snapshot_rows_checked"])
            stability = pd.DataFrame(payload["stability"])
            performance = pd.DataFrame(payload["forward_performance"])
            if not stability.empty:
                st.dataframe(stability, use_container_width=True, hide_index=True)
            if not performance.empty:
                st.dataframe(performance, use_container_width=True, hide_index=True)
            st.download_button(
                tr("下载审计报告", "Download audit report"),
                data=json.dumps(payload, indent=2, sort_keys=True).encode("utf-8"),
                file_name=f"replay_audit_{as_of.isoformat()}.json",
                mime="application/json",
            )
        except (ValueError, duckdb.Error) as exc:
            st.error(str(exc))
    else:
        st.info(tr("请至少选择一个前瞻窗口。", "Select at least one forward horizon."))

with lead_tab:
    st.caption(
        tr(
            "上传带来源的客户 CapEx 事件 CSV；研究不会伪造事件数据。",
            "Upload a sourced customer CapEx event CSV; this study never fabricates event data.",
        )
    )
    uploaded = st.file_uploader("CSV", type=["csv"])
    if uploaded is not None:
        try:
            events = pd.read_csv(uploaded)
            required = {"customer_ticker", "event_date", "capex_change_pct", "source"}
            missing = required - set(events.columns)
            if missing:
                st.error(tr(f"缺少列：{sorted(missing)}", f"Missing columns: {sorted(missing)}"))
            else:
                links, reports = load_study_inputs(data.get_conn(), as_of)
                study = compute_lead_lag_study(
                    events,
                    links,
                    reports,
                    evaluation_as_of=as_of,
                    config=LeadLagConfig(),
                )
                m1, m2, m3 = st.columns(3)
                m1.metric(tr("有效观测", "Observations"), study.observation_count)
                m2.metric(tr("Spearman IC", "Spearman IC"), "—" if study.spearman_ic is None else f"{study.spearman_ic:+.3f}")
                m3.metric(tr("供应商数", "Supplier count"), study.supplier_count)
                if study.observations:
                    st.dataframe(
                        pd.DataFrame([item.model_dump(mode="json") for item in study.observations]),
                        use_container_width=True,
                        hide_index=True,
                    )
                else:
                    st.info(tr("没有足够的时点匹配观测。", "No sufficiently matched point-in-time observations."))
        except Exception as exc:  # noqa: BLE001
            st.error(tr(f"无法运行领先滞后研究：{exc}", f"Unable to run lead-lag study: {exc}"))
