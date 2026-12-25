"""ARF 2.0 智能投研台与尽调工坊 — Memo Pack、尽调评分卡与时点回放审计。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from arf.diligence import (
    GO_THRESHOLD,
    NO_GO_THRESHOLD,
    evaluate_scorecard,
    load_scorecards,
    render_diligence_memo_markdown,
)
from arf.memo import (
    _records,
    build_froth_solvency_matrix,
    build_theme_cohort_table,
    build_three_pole_table,
    build_value_chain_table,
    build_vertical_scurve_table,
    render_memo_markdown,
)
from arf.replay import ReplayConfig, run_replay_audit
from webapp import data
from webapp.mobile import inject_mobile_css, show_plotly
from webapp.ui import render_sidebar, tr

_REPO_ROOT = Path(__file__).resolve().parents[2]
SKILLS_DIR = _REPO_ROOT / "config" / "skills"

st.set_page_config(
    page_title=tr("ARF — 智能投研台", "ARF — Intelligence Desk"),
    page_icon="🏛️",
    layout="wide",
)
inject_mobile_css()

as_of = render_sidebar()

st.title(tr("🏛️ ARF 2.0 智能投研台与尽调工坊", "🏛️ ARF 2.0 Intelligence Desk & Diligence Studio"))
st.caption(
    tr(
        "面向家族办公室、VC 与企业战略的确定性投研输出台：Q1 旗舰备忘录数据包、10 分制尽调评分卡与严格时点回放审计。",
        "Deterministic intelligence workbench for SFOs, VCs, and strategy desks: "
        "Q1 Flagship Memo packs, 10-point diligence scorecards, and strict point-in-time replay audits.",
    )
)

tab_memo, tab_dd, tab_pit = st.tabs([
    tr("📄 Q1 旗舰备忘录数据包", "📄 Q1 Flagship Memo Pack"),
    tr("🧪 尽调评分卡工坊", "🧪 Diligence Scorecard Studio"),
    tr("🔍 时点回放审计", "🔍 Point-in-Time Empirical Audit"),
])


def _is_true(value: object) -> bool:
    try:
        return bool(value) if pd.notna(value) else False
    except (TypeError, ValueError):
        return False


def _fmt_text(value: object) -> str:
    try:
        if value is None or pd.isna(value):
            return "—"
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    return text if text and text.lower() != "nan" else "—"


def _fmt_opt_float(value: object, fmt: str = ".2f") -> str:
    try:
        if value is None or pd.isna(value):
            return "—"
        return format(float(value), fmt)
    except (TypeError, ValueError):
        return "—"


@st.cache_data(ttl=3600, show_spinner=False)
def _cached_replay_audit(
    db_sig: str,
    as_of_iso: str,
    horizons: tuple[int, ...],
    min_common: int,
    core_only: bool,
    strict_pit: bool,
) -> dict:
    cur = data.get_cursor()
    try:
        audit = run_replay_audit(
            cur,
            date.fromisoformat(as_of_iso),
            ReplayConfig(
                horizons_days=horizons,
                min_common_tickers=min_common,
                core_only=core_only,
                strict_point_in_time=strict_pit,
            ),
        )
        return audit.model_dump(mode="json")
    finally:
        cur.close()


def _load_memo_tables(target_date: date) -> tuple[pd.DataFrame, ...]:
    cur = data.get_cursor()
    try:
        return (
            build_three_pole_table(cur, target_date),
            build_froth_solvency_matrix(cur, target_date),
            build_theme_cohort_table(cur, target_date, data.UNIVERSE_PATH),
            build_vertical_scurve_table(cur, target_date),
            build_value_chain_table(cur, target_date),
        )
    finally:
        cur.close()


# ── Tab 1: Q1 Flagship Memo Pack ──────────────────────────────────────────────
with tab_memo:
    if as_of is None:
        st.info(tr("当前数据库暂无快照，请先运行管线。", "No snapshot available yet — run the pipeline first."))
    else:
        st.subheader(
            tr(
                f"旗舰备忘录数据包 · 快照日期 {as_of.isoformat()}",
                f"Flagship Memo Data Pack · Snapshot {as_of.isoformat()}",
            )
        )
        try:
            three_pole, froth_solvency, themes, vertical_scurves, value_chain = _load_memo_tables(as_of)
        except Exception as exc:  # noqa: BLE001 — keep UI resilient on partial/legacy DBs
            st.error(tr(f"加载备忘录数据包失败：{exc}", f"Failed to build memo pack: {exc}"))
            three_pole = pd.DataFrame()
            froth_solvency = pd.DataFrame()
            themes = pd.DataFrame()
            vertical_scurves = pd.DataFrame()
            value_chain = pd.DataFrame()

        total_companies = int(three_pole["company_count"].fillna(0).sum()) if not three_pole.empty else 0
        total_froth = int(three_pole["froth_count"].fillna(0).sum()) if not three_pole.empty else 0
        total_sflag = int(three_pole["s_flag_count"].fillna(0).sum()) if not three_pole.empty else 0
        theme_count = int(themes["theme"].nunique()) if not themes.empty else 0

        k1, k2, k3, k4 = st.columns(4)
        k1.metric(tr("覆盖公司", "Companies Covered"), total_companies)
        k2.metric(tr("★ 泡沫预警", "★ Froth Flagged"), total_froth)
        k3.metric(tr("⚠ 偿付压力", "⚠ S-Flagged"), total_sflag)
        k4.metric(tr("主题篮子数", "Active Themes"), theme_count)

        c1, c2 = st.columns(2)
        with c1:
            st.markdown(tr("##### 🌐 三极市场对比", "##### 🌐 3-Pole Comparison"))
            st.dataframe(three_pole, use_container_width=True, hide_index=True)
        with c2:
            st.markdown(tr("##### ⚖️ 泡沫 vs 偿付压力矩阵", "##### ⚖️ Froth vs. S-Flag Matrix"))
            st.dataframe(froth_solvency, use_container_width=True, hide_index=True)

        st.markdown(tr("##### 🏷️ 主题观察篮子汇总", "##### 🏷️ Theme Cohort Summary"))
        st.dataframe(themes, use_container_width=True, hide_index=True)

        st.markdown(
            tr(
                "##### 📈 五层垂直 S 曲线（自由现金流已换算为 USD）",
                "##### 📈 Solvency & Vertical S-Curves (FCF Normalized to USD)",
            )
        )
        st.dataframe(vertical_scurves, use_container_width=True, hide_index=True)

        if not value_chain.empty:
            st.markdown(tr("##### 🔗 价值链市值快照", "##### 🔗 Value-Chain Market-Cap Snapshot"))
            st.dataframe(value_chain, use_container_width=True, hide_index=True)

        memo_md = render_memo_markdown(
            as_of, three_pole, froth_solvency, themes, vertical_scurves, value_chain
        )
        memo_json = json.dumps(
            {
                "as_of_date": as_of.isoformat(),
                "three_pole": _records(three_pole),
                "froth_solvency": _records(froth_solvency),
                "theme_cohorts": _records(themes),
                "vertical_scurves": _records(vertical_scurves),
                "value_chain": _records(value_chain),
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )

        d1, d2 = st.columns(2)
        with d1:
            st.download_button(
                tr("⬇️ 下载备忘录数据包 (.md)", "⬇️ Download Memo Data Pack (.md)"),
                data=memo_md.encode("utf-8"),
                file_name=f"arf_memo_{as_of.isoformat()}.md",
                mime="text/markdown",
                use_container_width=True,
            )
        with d2:
            st.download_button(
                tr("⬇️ 下载结构化数据 (.json)", "⬇️ Download Structured JSON (.json)"),
                data=memo_json.encode("utf-8"),
                file_name=f"arf_memo_{as_of.isoformat()}.json",
                mime="application/json",
                use_container_width=True,
            )


# ── Tab 2: Diligence Scorecard Studio ─────────────────────────────────────────
with tab_dd:
    st.subheader(
        tr(
            "10 分制确定性尽调评分卡与客户简报生成",
            "10-Point Deterministic Diligence Scorecard & Client Memo Generator",
        )
    )
    try:
        scorecards = load_scorecards(SKILLS_DIR)
    except Exception as exc:  # noqa: BLE001
        st.error(tr(f"加载评分卡失败：{exc}", f"Failed to load scorecards: {exc}"))
        scorecards = {}

    if scorecards:
        card_options = list(scorecards.keys())
        selected_id = st.selectbox(
            tr("选择尽调评分卡", "Select Diligence Scorecard"),
            card_options,
            format_func=lambda cid: f"{scorecards[cid].name} ({cid})",
            key="dd_scorecard_id",
        )
        scorecard = scorecards[selected_id]
        st.caption(scorecard.purpose)

        snap_df = pd.DataFrame()
        if as_of is not None:
            cur = data.get_cursor()
            try:
                snap_df = cur.execute(
                    """
                    SELECT ticker, name, leg, layer, arf, decile, froth_flag,
                           solvency_stress_flag, roe, ps_ratio, net_debt_to_ebitda,
                           interest_coverage
                    FROM snapshots
                    WHERE as_of_date = ?
                    ORDER BY ticker
                    """,
                    [as_of],
                ).fetchdf()
            except duckdb.Error as exc:
                st.warning(tr(f"无法读取快照关联信息：{exc}", f"Could not load snapshot links: {exc}"))
            finally:
                cur.close()
        ticker_choices = [""] + (
            snap_df["ticker"].dropna().astype(str).tolist() if not snap_df.empty else []
        )

        meta1, meta2, meta3 = st.columns([2, 1.5, 1.5])
        with meta1:
            target_name = st.text_input(
                tr("标的 / 公司名称", "Target / Company Name"),
                value="Example AI Infra Co.",
                key="dd_target_name",
            )
        with meta2:
            selected_ticker = st.selectbox(
                tr("关联 ARF 快照代码（可选）", "Link ARF Ticker (Optional)"),
                ticker_choices,
                key="dd_ticker",
            )
        with meta3:
            evaluator = st.text_input(
                tr("评估人 / 机构", "Evaluator"),
                value="ARF 2.0 Intelligence Desk",
                key="dd_evaluator",
            )

        exec_summary = st.text_area(
            tr("执行摘要（写入导出简报）", "Executive Summary (Included in Exported Memo)"),
            value="",
            height=72,
            key="dd_exec_summary",
        )

        quant_context: dict[str, object] = {}
        if selected_ticker and not snap_df.empty:
            match = snap_df[snap_df["ticker"] == selected_ticker]
            if not match.empty:
                r = match.iloc[0]
                quant_context = {
                    "Leg / Layer": f"{_fmt_text(r.get('leg'))} / {_fmt_text(r.get('layer'))}",
                    "ARF Score": _fmt_opt_float(r.get("arf"), ".1f"),
                    "Decile": f"D{int(r['decile'])}" if pd.notna(r.get("decile")) else "—",
                    "Froth Flag": "YES" if _is_true(r.get("froth_flag")) else "NO",
                    "S-Flag (Solvency)": "YES" if _is_true(r.get("solvency_stress_flag")) else "NO",
                    "ROE": f"{float(r['roe']):.1%}" if pd.notna(r.get("roe")) else "—",
                    "P/S": _fmt_opt_float(r.get("ps_ratio"), ".1f"),
                    "Net Debt / EBITDA": _fmt_opt_float(r.get("net_debt_to_ebitda"), ".2f"),
                    "Interest Coverage": _fmt_opt_float(r.get("interest_coverage"), ".2f"),
                }
                with st.expander(
                    tr(f"已关联 {selected_ticker} 的 ARF 定量上下文", f"Linked ARF Quant Context: {selected_ticker}"),
                    expanded=False,
                ):
                    st.dataframe(
                        pd.DataFrame([{"Metric": k, "Value": str(v)} for k, v in quant_context.items()]),
                        use_container_width=True,
                        hide_index=True,
                    )

        st.markdown(
            tr(
                "##### 评分细则（权重合计 100%，高权重 ≤ 3.0 触发红灯否决）",
                "##### Criteria Scoring (Weights Sum to 100%; High-Weight ≤ 3.0 Triggers Critical Veto)",
            )
        )

        scores: dict[str, float] = {}
        notes: dict[str, str] = {}
        left_col, right_col = st.columns(2)
        for idx, item in enumerate(scorecard.criteria):
            col = left_col if idx % 2 == 0 else right_col
            with col:
                scores[item.id] = st.slider(
                    f"{item.criterion} ({item.weight:.0%})",
                    min_value=0.0,
                    max_value=10.0,
                    value=5.0,
                    step=0.5,
                    key=f"dd_score_{selected_id}_{item.id}",
                    help=item.guidance,
                )
                notes[item.id] = st.text_input(
                    tr("证据 / 备注", "Evidence / Note"),
                    value="",
                    key=f"dd_note_{selected_id}_{item.id}",
                    placeholder=item.guidance[:70],
                    label_visibility="collapsed",
                )

        if not target_name.strip():
            st.info(tr("请输入标的 / 公司名称以生成评估结论与简报。", "Enter a target company name to compute the verdict and memo."))
        else:
            assessment = evaluate_scorecard(
                scorecard,
                target_name=target_name,
                scores=scores,
                notes=notes,
                ticker=selected_ticker or None,
                as_of_date=as_of if isinstance(as_of, date) else date.today(),
                evaluator=evaluator,
                quant_context=quant_context,
                executive_summary=exec_summary,
            )

            st.divider()
            v_col1, v_col2, v_col3 = st.columns(3)
            verdict_display = {
                "GO": tr("🟢 建议推进 (GO)", "🟢 GO"),
                "CONDITIONAL": tr("🟡 有条件推进 (CONDITIONAL)", "🟡 CONDITIONAL"),
                "NO_GO": tr("🔴 一票否决 / 放弃 (NO-GO)", "🔴 NO-GO"),
            }[assessment.verdict]
            v_col1.metric(tr("确定性结论", "Deterministic Verdict"), verdict_display)
            v_col2.metric(tr("加权总分", "Weighted Score"), f"{assessment.weighted_score:.2f} / 10.00")
            v_col3.metric(tr("触发红灯否决", "Critical Vetoes"), len(assessment.critical_vetoes))

            if assessment.critical_vetoes:
                st.warning(
                    tr(
                        f"⚠️ 触发高权重否决项：{', '.join(assessment.critical_vetoes)}",
                        f"⚠️ Critical red-flag vetoes triggered: {', '.join(assessment.critical_vetoes)}",
                    )
                )

            chart_colors = [
                "#EF4444"
                if (r.is_critical_veto or r.score < NO_GO_THRESHOLD)
                else ("#F59E0B" if r.score < GO_THRESHOLD else "#10B981")
                for r in assessment.results
            ]
            fig = go.Figure(
                go.Bar(
                    x=[r.score for r in assessment.results],
                    y=[f"{r.criterion} ({r.weight:.0%})" for r in assessment.results],
                    orientation="h",
                    marker_color=chart_colors,
                    text=[f"{r.score:.1f}" for r in assessment.results],
                    textposition="auto",
                )
            )
            fig.update_layout(
                xaxis=dict(range=[0, 10], title=tr("得分 (/10)", "Score (/10)")),
                yaxis=dict(autorange="reversed"),
                height=380,
                margin=dict(l=10, r=20, t=20, b=30),
            )
            show_plotly(fig)

            dd_md = render_diligence_memo_markdown(assessment)
            safe_slug = "".join(
                ch.lower() if ch.isalnum() else "_" for ch in target_name.strip()
            ).strip("_") or "target"
            st.download_button(
                tr("⬇️ 导出 Go/No-Go 尽调简报 (.md)", "⬇️ Download Go/No-Go Diligence Memo (.md)"),
                data=dd_md.encode("utf-8"),
                file_name=f"arf_dd_{assessment.scorecard_id}_{safe_slug}_{assessment.as_of_date.isoformat()}.md",
                mime="text/markdown",
                use_container_width=True,
            )


# ── Tab 3: Point-in-Time Empirical Audit ──────────────────────────────────────
with tab_pit:
    st.subheader(
        tr(
            "时点回放审计 (Factor Stability & Forward IC)",
            "Point-in-Time Empirical Audit (Factor Stability & Forward IC)",
        )
    )
    if as_of is None:
        st.info(tr("当前数据库暂无快照，无法运行回放审计。", "No snapshot available yet — replay audit requires at least one snapshot."))
    else:
        p1, p2, p3, p4 = st.columns([1.2, 1.2, 1.3, 1.8])
        with p1:
            strict_pit = st.checkbox(
                tr("严格时点 (--strict-pit)", "Strict PIT (--strict-pit)"),
                value=True,
                help=tr(
                    "仅使用 fetched_at ≤ snapshot_date 的修订版本，杜绝历史重跑导致的前视偏差。",
                    "Restrict each snapshot_date to revisions fetched on or before that date (zero restatement lookahead).",
                ),
                key="pit_strict",
            )
        with p2:
            core_only = st.checkbox(
                tr("仅核心池 (Core only)", "Core cohort only"),
                value=True,
                key="pit_core_only",
            )
        with p3:
            min_common = st.slider(
                tr("最少共同样本数", "Min common tickers"),
                min_value=2,
                max_value=20,
                value=5,
                key="pit_min_common",
            )
        with p4:
            horizons = st.multiselect(
                tr("前瞻收益窗口（自然日）", "Forward Horizons (calendar days)"),
                options=[30, 90, 180, 365],
                default=[30, 90, 365],
                key="pit_horizons",
            )

        if not horizons:
            st.info(tr("请至少选择一个前瞻窗口。", "Select at least one forward horizon."))
        else:
            audit_data: dict | None = None
            try:
                audit_data = _cached_replay_audit(
                    data.replay_signature(),
                    as_of.isoformat(),
                    tuple(sorted(horizons)),
                    min_common,
                    core_only,
                    strict_pit,
                )
            except (ValueError, duckdb.Error) as exc:
                st.info(str(exc))

            if audit_data is not None:
                m1, m2, m3, m4 = st.columns(4)
                m1.metric(tr("可见快照数", "Visible Snapshots"), audit_data["snapshot_count"])
                m2.metric(tr("审计修订批次", "Revision Runs Checked"), audit_data["revision_runs_checked"])
                m3.metric(tr("审计行数", "Rows Checked"), audit_data["snapshot_rows_checked"])
                first_dt = audit_data.get("first_snapshot_date")
                last_dt = audit_data.get("latest_snapshot_date")
                window_str = f"{first_dt} → {last_dt}" if first_dt and last_dt else "—"
                m4.metric(tr("时间窗口", "Window"), window_str)

                stab_df = pd.DataFrame(audit_data["stability"])
                fwd_df = pd.DataFrame(audit_data["forward_performance"])

                st.markdown(tr("##### 因子秩相关性（相邻快照稳定性）", "##### Factor Rank Stability (Adjacent Snapshots)"))
                if not stab_df.empty and stab_df["rank_correlation"].notna().any():
                    fig_stab = go.Figure()
                    for (leg, cohort, factor), grp in stab_df.groupby(["leg", "cohort", "factor"]):
                        grp = grp.sort_values("to_date")
                        fig_stab.add_trace(
                            go.Scatter(
                                x=grp["to_date"],
                                y=grp["rank_correlation"],
                                mode="lines+markers",
                                name=f"{leg}/{cohort} · {factor}",
                            )
                        )
                    fig_stab.update_layout(
                        yaxis=dict(range=[-1.05, 1.05], title="Spearman ρ"),
                        height=320,
                        margin=dict(l=10, r=20, t=20, b=30),
                    )
                    show_plotly(fig_stab)
                    st.dataframe(stab_df, use_container_width=True, hide_index=True)
                else:
                    st.info(
                        tr(
                            "当前过滤条件下无足够的相邻快照样本。",
                            "Insufficient adjacent snapshot pairs under the current filters.",
                        )
                    )

                st.markdown(tr("##### 前瞻收益秩 IC", "##### Forward Realized-Return Rank IC"))
                if not fwd_df.empty:
                    st.dataframe(fwd_df, use_container_width=True, hide_index=True)
                else:
                    st.info(
                        tr(
                            "当前截止日期下暂无满足窗口期的前瞻收益样本（系统严格剔除未来价格）。",
                            "No matured forward-return horizons exist by this cutoff (future prices are strictly censored).",
                        )
                    )

                audit_json = json.dumps(audit_data, indent=2, sort_keys=True, allow_nan=False)
                st.download_button(
                    tr("⬇️ 下载审计报告 (.json)", "⬇️ Download Replay Audit JSON (.json)"),
                    data=audit_json.encode("utf-8"),
                    file_name=f"replay_audit_{audit_data['as_of_date']}.json",
                    mime="application/json",
                    use_container_width=True,
                )
