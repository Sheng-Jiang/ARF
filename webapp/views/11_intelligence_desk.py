"""ARF 2.0 智能投研台与尽调工坊 — Memo Pack、尽调评分卡与时点回放审计。"""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path
from typing import Literal

import duckdb
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from arf.alerts import compute_weekly_delta, render_weekly_briefing_markdown
from arf.db import query_diligence_assessments, save_diligence_assessment
from arf.diligence import (
    GO_THRESHOLD,
    NO_GO_THRESHOLD,
    CriterionResult,
    DiligenceAssessment,
    evaluate_scorecard,
    load_scorecards,
    render_diligence_memo_markdown,
)
from arf.memo import (
    _records,
    build_flagged_names_table,
    build_froth_solvency_matrix,
    build_theme_cohort_table,
    build_three_pole_table,
    build_value_chain_table,
    build_vertical_scurve_table,
    render_memo_markdown,
)
from arf.memo_render import default_shock_scenarios, render_flagship_memo_html
from arf.replay import ReplayConfig, run_replay_audit
from arf.strategy.lead_lag import LeadLagConfig, compute_lead_lag_study, load_study_inputs
from webapp import data
from webapp.auth import can_operate, render_operator_action_hint, require_role
from webapp.mobile import inject_mobile_css, show_plotly
from webapp.ui import badge_computed, get_current_lang, render_context_bar, render_sidebar, tr

_REPO_ROOT = Path(__file__).resolve().parents[2]
log = logging.getLogger(__name__)
SKILLS_DIR = _REPO_ROOT / "config" / "skills"
VALUE_CHAIN_PATH = _REPO_ROOT / "config" / "value_chain.yaml"
_ARCHIVE_SUMMARY_COLUMNS = [
    "assessment_id",
    "as_of_date",
    "scorecard_id",
    "target_name",
    "ticker",
    "weighted_score",
    "verdict",
    "created_at",
]
_LEAD_LAG_TEMPLATE_CSV = (
    "customer_ticker,event_date,capex_change_pct,source,notes\n"
    "MSFT,2026-01-29,0.25,TEMPLATE — replace with sourced events,"
    "Example placeholder row only; replace with verified filing or transcript citation\n"
    "META,2026-01-29,0.35,TEMPLATE — replace with sourced events,"
    "Example placeholder row only; replace with verified filing or transcript citation\n"
)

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
render_context_bar(as_of)
badge_computed()

tab_memo, tab_dd, tab_pit, tab_ll = st.tabs([
    tr("📄 Q1 旗舰备忘录数据包", "📄 Q1 Flagship Memo Pack"),
    tr("🧪 尽调评分卡工坊", "🧪 Diligence Scorecard Studio"),
    tr("🔍 时点回放审计", "🔍 Point-in-Time Empirical Audit"),
    tr("🔗 CapEx→EPS 领先滞后研究", "🔗 CapEx→EPS Lead-Lag Study"),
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


def _parse_json_field(raw: object, default: object) -> object:
    try:
        if raw is None or pd.isna(raw):
            return default
    except (TypeError, ValueError):
        pass
    if isinstance(raw, (dict, list)):
        return raw
    text = str(raw).strip()
    if not text:
        return default
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return default


def _to_date_value(raw: object) -> date:
    if isinstance(raw, pd.Timestamp):
        return raw.date()
    if isinstance(raw, date):
        return raw
    text = _fmt_text(raw)
    if text != "—":
        return date.fromisoformat(text[:10])
    return date.today()


def _reconstruct_assessment(row: pd.Series) -> DiligenceAssessment:
    vetoes_raw = _parse_json_field(row.get("critical_vetoes_json"), [])
    vetoes = [str(item) for item in vetoes_raw] if isinstance(vetoes_raw, list) else []

    results_raw = _parse_json_field(row.get("results_json"), [])
    results = (
        [CriterionResult.model_validate(item) for item in results_raw if isinstance(item, dict)]
        if isinstance(results_raw, list)
        else []
    )

    quant_raw = _parse_json_field(row.get("quant_context_json"), {})
    quant_context = dict(quant_raw) if isinstance(quant_raw, dict) else {}

    ticker_raw = row.get("ticker")
    ticker = (
        str(ticker_raw).strip().upper()
        if ticker_raw is not None and pd.notna(ticker_raw) and str(ticker_raw).strip()
        else None
    )
    exec_raw = row.get("executive_summary")
    exec_summary = str(exec_raw).strip() if exec_raw is not None and pd.notna(exec_raw) else ""
    evaluator_raw = row.get("evaluator")
    evaluator = (
        str(evaluator_raw).strip()
        if evaluator_raw is not None and pd.notna(evaluator_raw) and str(evaluator_raw).strip()
        else "ARF 2.0 Intelligence Desk"
    )
    score_raw = row.get("weighted_score")
    weighted_score = float(score_raw) if score_raw is not None and pd.notna(score_raw) else 0.0
    raw_verdict = row.get("verdict")
    verdict_norm = _fmt_text(raw_verdict).upper()
    verdict: Literal["GO", "CONDITIONAL", "NO_GO"]
    if verdict_norm == "GO":
        verdict = "GO"
    elif verdict_norm == "CONDITIONAL":
        verdict = "CONDITIONAL"
    elif verdict_norm == "NO_GO":
        verdict = "NO_GO"
    else:
        raise ValueError(f"Unrecognized stored verdict: {raw_verdict!r}")

    return DiligenceAssessment(
        scorecard_id=str(row.get("scorecard_id") or ""),
        scorecard_name=str(row.get("scorecard_name") or ""),
        target_name=str(row.get("target_name") or ""),
        ticker=ticker,
        as_of_date=_to_date_value(row.get("as_of_date")),
        evaluator=evaluator,
        weighted_score=weighted_score,
        verdict=verdict,
        critical_vetoes=vetoes,
        results=results,
        quant_context=quant_context,
        executive_summary=exec_summary,
    )


def _load_memo_tables(target_date: date) -> tuple[pd.DataFrame, ...]:
    cur = data.get_cursor()
    try:
        try:
            flagged_names = build_flagged_names_table(cur, target_date)
        except duckdb.Error:
            flagged_names = pd.DataFrame()
        return (
            build_three_pole_table(cur, target_date),
            build_froth_solvency_matrix(cur, target_date),
            build_theme_cohort_table(cur, target_date, data.UNIVERSE_PATH),
            build_vertical_scurve_table(cur, target_date),
            build_value_chain_table(cur, target_date),
            flagged_names,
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
            (
                three_pole,
                froth_solvency,
                themes,
                vertical_scurves,
                value_chain,
                flagged_names,
            ) = _load_memo_tables(as_of)
        except Exception as exc:  # noqa: BLE001 — keep UI resilient on partial/legacy DBs
            st.error(tr(f"加载备忘录数据包失败：{exc}", f"Failed to build memo pack: {exc}"))
            three_pole = pd.DataFrame()
            froth_solvency = pd.DataFrame()
            themes = pd.DataFrame()
            vertical_scurves = pd.DataFrame()
            value_chain = pd.DataFrame()
            flagged_names = pd.DataFrame()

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

        is_en = get_current_lang() == "en"
        memo_lang: Literal["en", "zh"] = "en" if is_en else "zh"

        include_tearsheet = st.checkbox(
            tr("包含 1 页咨询尽调服务说明 (Tear-Sheet)", "Include 1-Page Advisory Tear-Sheet"),
            value=True,
            key="memo_include_tearsheet",
        )
        try:
            memo_html = render_flagship_memo_html(
                as_of,
                three_pole,
                froth_solvency,
                themes,
                vertical_scurves,
                value_chain,
                flagged_names,
                lang=memo_lang,
                include_tearsheet=include_tearsheet,
                shock_scenarios=default_shock_scenarios(VALUE_CHAIN_PATH),
            )
        except (ValueError, OSError) as exc:
            st.error(tr(f"生成 HTML 简报失败：{exc}", f"Failed to render HTML briefing: {exc}"))
            memo_html = ""

        d1, d2, d3 = st.columns(3)
        with d1:
            st.download_button(
                tr("⬇️ 下载备忘录数据包 (.md)", "⬇️ Download Memo Data Pack (.md)"),
                data=memo_md.encode("utf-8"),
                file_name=f"arf_memo_{as_of.isoformat()}.md",
                mime="text/markdown",
                use_container_width=True,
                key="memo_dl_md",
            )
        with d2:
            st.download_button(
                tr("⬇️ 下载结构化数据 (.json)", "⬇️ Download Structured JSON (.json)"),
                data=memo_json.encode("utf-8"),
                file_name=f"arf_memo_{as_of.isoformat()}.json",
                mime="application/json",
                use_container_width=True,
                key="memo_dl_json",
            )
        with d3:
            st.download_button(
                tr(
                    "🖨️ 导出可打印执行简报 (.html)",
                    "🖨️ Executive Briefing HTML (Print-to-PDF)",
                ),
                data=memo_html.encode("utf-8"),
                file_name=f"arf_memo_{as_of.isoformat()}_{memo_lang}.html",
                mime="text/html",
                use_container_width=True,
                disabled=not bool(memo_html),
                key="memo_dl_html",
            )

        st.divider()
        st.markdown(
            tr(
                "##### ⚡ 周度异动与标记迁移 (Weekly Movers & Flag Transitions)",
                "##### ⚡ Weekly Movers & Flag Transitions",
            )
        )
        weekly_delta = None
        weekly_error: str | None = None
        cur_delta = data.get_cursor()
        try:
            weekly_delta = compute_weekly_delta(cur_delta, as_of=as_of)
        except (ValueError, duckdb.Error) as exc:
            weekly_error = str(exc)
        finally:
            cur_delta.close()

        if weekly_error is not None or weekly_delta is None:
            st.info(
                tr(
                    f"暂无法生成周度异动差分：{weekly_error or '至少需要 2 个快照日期。'}",
                    f"Weekly delta unavailable: {weekly_error or 'at least 2 snapshot dates are required.'}",
                )
            )
        else:
            st.caption(
                tr(
                    f"对比区间：{weekly_delta.previous_as_of_date.isoformat()} → {weekly_delta.as_of_date.isoformat()}（|ΔARF| ≥ {weekly_delta.min_arf_move:.1f} 或 |Δ分位| ≥ {weekly_delta.min_decile_move}）",
                    f"Window: {weekly_delta.previous_as_of_date.isoformat()} → {weekly_delta.as_of_date.isoformat()} (|ΔARF| ≥ {weekly_delta.min_arf_move:.1f} or |ΔDecile| ≥ {weekly_delta.min_decile_move})",
                )
            )
            w1, w2, w3, w4 = st.columns(4)
            w1.metric(tr("S-Flag 新进入", "S-Flag Entered"), len(weekly_delta.solvency_entered))
            w2.metric(tr("S-Flag 退出", "S-Flag Exited"), len(weekly_delta.solvency_exited))
            w3.metric(tr("泡沫 新进入", "Froth Entered"), len(weekly_delta.froth_entered))
            w4.metric(tr("泡沫 退出", "Froth Exited"), len(weekly_delta.froth_exited))

            if weekly_delta.movers:
                movers_df = pd.DataFrame([m.model_dump(mode="python") for m in weekly_delta.movers])
                mover_cols = [
                    c for c in (
                        "ticker",
                        "name",
                        "leg",
                        "cohort",
                        "arf_prev",
                        "arf_curr",
                        "arf_delta",
                        "decile_prev",
                        "decile_curr",
                        "direction",
                    )
                    if c in movers_df.columns
                ]
                st.dataframe(movers_df[mover_cols], use_container_width=True, hide_index=True)

            briefing_md = render_weekly_briefing_markdown(weekly_delta, lang=memo_lang)
            st.download_button(
                tr("⬇️ 下载周度简报 (.md)", "⬇️ Download Weekly Briefing (.md)"),
                data=briefing_md.encode("utf-8"),
                file_name=f"weekly_briefing_{as_of.isoformat()}_{memo_lang}.md",
                mime="text/markdown",
                use_container_width=True,
                key="weekly_briefing_dl_md",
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
            b1, b2 = st.columns(2)
            with b1:
                st.download_button(
                    tr("⬇️ 导出 Go/No-Go 尽调简报 (.md)", "⬇️ Download Go/No-Go Diligence Memo (.md)"),
                    data=dd_md.encode("utf-8"),
                    file_name=f"arf_dd_{assessment.scorecard_id}_{safe_slug}_{assessment.as_of_date.isoformat()}.md",
                    mime="text/markdown",
                    use_container_width=True,
                    key="dd_dl_md",
                )
            with b2:
                _can_save_dd = can_operate()
                if st.button(
                    tr("💾 保存评估至档案库", "💾 Save Assessment to Archive"),
                    key="dd_save_archive",
                    use_container_width=True,
                    disabled=not _can_save_dd,
                ):
                    try:
                        assessment_id = save_diligence_assessment(data.get_conn(), assessment)
                    except (duckdb.Error, ValueError) as exc:
                        st.error(
                            tr(
                                f"保存评估失败：{exc}",
                                f"Failed to save assessment: {exc}",
                            )
                        )
                    else:
                        if data.DATA_SOURCE == "gcs":
                            synced = False
                            sync_exc: Exception | None = None
                            try:
                                synced = bool(data.persist_db_to_gcs())
                            except Exception as exc:  # noqa: BLE001 — keep UI resilient after local DB commit
                                log.warning(
                                    "GCS sync failed after saving diligence assessment %s: %s",
                                    assessment_id,
                                    exc,
                                )
                                sync_exc = exc

                            if sync_exc is not None:
                                st.warning(
                                    tr(
                                        f"已保存至当前实例临时本地副本（{assessment_id}），"
                                        f"但同步至 GCS 失败：{sync_exc}。请稍后刷新数据或重试。",
                                        f"Saved assessment {assessment_id} to the temporary local copy, "
                                        f"but syncing to GCS failed: {sync_exc}. Refresh data or retry later.",
                                    )
                                )
                            elif synced:
                                st.success(
                                    tr(
                                        f"已保存并同步至云端：{assessment_id}",
                                        f"Saved and synced to cloud archive: {assessment_id}",
                                    )
                                )
                            else:
                                st.warning(
                                    tr(
                                        f"已保存至当前实例临时本地副本（{assessment_id}），"
                                        "但未同步至 GCS（检测到更新的管线数据库已覆盖当前实例）。"
                                        "请先刷新数据后再重新保存。",
                                        f"Saved assessment {assessment_id} only to the temporary local copy; "
                                        "it was NOT synced to GCS because a newer pipeline DB superseded this "
                                        "instance. Refresh data before saving again.",
                                    )
                                )
                        else:
                            st.success(
                                tr(
                                    f"已保存至本地档案库：{assessment_id}",
                                    f"Saved locally to archive: {assessment_id}",
                                )
                            )
                if not _can_save_dd:
                    render_operator_action_hint(tr("归档尽调评估至数据库", "Saving diligence assessments"))

    st.divider()
    st.markdown(
        tr(
            "##### 📚 已归档尽调评估库 (Saved Diligence Archive)",
            "##### 📚 Saved Diligence Archive",
        )
    )
    filter_choices = [""] + sorted(scorecards.keys())
    arch_f1, arch_f2 = st.columns([2, 1])
    with arch_f1:
        filter_scorecard_id = st.selectbox(
            tr("按评分卡筛选", "Filter by Scorecard"),
            filter_choices,
            format_func=lambda cid: (
                "All / 全部"
                if not cid
                else f"{scorecards[cid].name} ({cid})"
            ),
            key="dd_archive_filter_scorecard",
        )
    with arch_f2:
        filter_ticker = st.text_input(
            tr("按代码筛选（可选）", "Filter by Ticker (Optional)"),
            value="",
            placeholder="e.g. NVDA",
            key="dd_archive_filter_ticker",
        ).strip().upper()

    archive_limit = 200
    archive_df = pd.DataFrame()
    total_archive_count = 0
    cur_arch = data.get_cursor()
    try:
        archive_df = query_diligence_assessments(
            cur_arch,
            scorecard_id=filter_scorecard_id or None,
            ticker=filter_ticker or None,
            limit=archive_limit,
        )
        count_clauses: list[str] = []
        count_params: list[object] = []
        if filter_scorecard_id:
            count_clauses.append("scorecard_id = ?")
            count_params.append(filter_scorecard_id)
        if filter_ticker:
            count_clauses.append("UPPER(ticker) = ?")
            count_params.append(filter_ticker)
        count_where = f"WHERE {' AND '.join(count_clauses)}" if count_clauses else ""
        try:
            count_row = cur_arch.execute(
                f"SELECT COUNT(*) FROM diligence_assessments {count_where}",
                count_params,
            ).fetchone()
            total_archive_count = int(count_row[0]) if count_row and count_row[0] is not None else 0
        except duckdb.CatalogException:
            total_archive_count = 0
    except duckdb.Error as exc:
        st.warning(
            tr(f"读取尽调档案库失败：{exc}", f"Could not load diligence archive: {exc}")
        )
    finally:
        cur_arch.close()

    if archive_df.empty:
        st.info(
            tr(
                "当前筛选条件下暂无已归档的尽调评估记录。",
                "No saved diligence assessments match the current filter.",
            )
        )
    else:
        shown_count = len(archive_df)
        total_display = max(total_archive_count, shown_count)
        if total_display > shown_count:
            st.caption(
                tr(
                    f"显示 {shown_count} / {total_display} 条已归档评估记录"
                    f"（已截断为最新 {shown_count} 条，请使用上方筛选条件缩小范围）。",
                    f"Showing {shown_count} of {total_display} archived assessments "
                    f"(truncated to the latest {shown_count}; use filters above to narrow results).",
                )
            )
        else:
            st.caption(
                tr(
                    f"显示 {shown_count} / {total_display} 条已归档评估记录",
                    f"Showing {shown_count} of {total_display} archived assessments",
                )
            )
        summary_cols = [c for c in _ARCHIVE_SUMMARY_COLUMNS if c in archive_df.columns]
        st.dataframe(archive_df[summary_cols], use_container_width=True, hide_index=True)

        archive_ids = archive_df["assessment_id"].dropna().astype(str).tolist()
        selected_aid = st.selectbox(
            tr("选择历史记录导出简报", "Select Archived Assessment to Export"),
            archive_ids,
            key="dd_archive_select_id",
        )
        selected_rows = archive_df[archive_df["assessment_id"].astype(str) == selected_aid]
        if not selected_rows.empty:
            try:
                archived_assessment = _reconstruct_assessment(selected_rows.iloc[0])
                archived_md = render_diligence_memo_markdown(archived_assessment)
                aid_slug = "".join(
                    ch.lower() if ch.isalnum() or ch in ("_", "-") else "_"
                    for ch in selected_aid
                ).strip("_") or "assessment"
                st.download_button(
                    tr(
                        f"⬇️ 下载归档简报 ({selected_aid}.md)",
                        f"⬇️ Download Archived Memo ({selected_aid}.md)",
                    ),
                    data=archived_md.encode("utf-8"),
                    file_name=f"arf_dd_archive_{aid_slug}.md",
                    mime="text/markdown",
                    use_container_width=True,
                    key="dd_archive_dl_md",
                )
            except (ValueError, TypeError) as exc:
                st.error(
                    tr(
                        f"重建归档评估记录失败：{exc}",
                        f"Failed to reconstruct archived assessment: {exc}",
                    )
                )


# ── Tab 3: Point-in-Time Empirical Audit ──────────────────────────────────────
def _render_pit_tab() -> None:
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
                    key="pit_dl_json",
                )


with tab_pit:
    if require_role(
        "viewer",
        section_title=tr("时点回放审计（量化实验室）", "Point-in-Time Empirical Audit (Lab)"),
        stop=False,
    ):
        _render_pit_tab()


# ── Tab 4: CapEx→EPS Lead-Lag Study ───────────────────────────────────────────
def _render_ll_tab() -> None:
    st.subheader(
        tr(
            "客户 CapEx → 供应商一致预期 EPS 修正研究",
            "Customer CapEx → Supplier Consensus EPS Revision Study",
        )
    )
    st.caption(
        tr(
            "仅使用带可验证来源的历史 CapEx 变动事件 CSV，按同机构时点匹配（绝不伪造事件数据）。",
            "Requires a sourced CSV of dated customer CapEx changes matched point-in-time by the same institution (no fabricated events).",
        )
    )

    t1, t2 = st.columns([1.4, 2.6])
    with t1:
        st.download_button(
            tr("⬇️ 下载示例 CSV 模板", "⬇️ Download Sample CSV Template"),
            data=_LEAD_LAG_TEMPLATE_CSV.encode("utf-8"),
            file_name="capex_events_template.csv",
            mime="text/csv",
            use_container_width=True,
            key="ll_template_dl_csv",
        )
    with t2:
        uploaded_events = st.file_uploader(
            tr("上传带来源的 CapEx 事件 CSV", "Upload Sourced CapEx Events CSV"),
            type=["csv"],
            key="ll_events_upload",
        )

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        min_lag_days = int(
            st.number_input(
                tr("最小滞后天数 (min_lag_days)", "Min Lag Days"),
                min_value=1,
                max_value=180,
                value=30,
                step=1,
                key="ll_min_lag",
            )
        )
    with c2:
        max_lag_days = int(
            st.number_input(
                tr("最大滞后天数 (max_lag_days)", "Max Lag Days"),
                min_value=1,
                max_value=365,
                value=60,
                step=1,
                key="ll_max_lag",
            )
        )
    with c3:
        min_rev_share = float(
            st.number_input(
                tr("最低营收占比 % (min_revenue_share_pct)", "Min Revenue Share %"),
                min_value=0.0,
                max_value=100.0,
                value=0.0,
                step=5.0,
                key="ll_min_rev_share",
            )
        )
    with c4:
        min_samples = int(
            st.number_input(
                tr("最少样本量 (min_samples)", "Min Samples"),
                min_value=2,
                max_value=50,
                value=5,
                step=1,
                key="ll_min_samples",
            )
        )

    if uploaded_events is None:
        st.info(
            tr(
                "时点方法论说明：上传包含 `customer_ticker,event_date,capex_change_pct,source,notes` 的 CSV 后，"
                "系统仅选取事件日前最新同机构 EPS 预测与事件后 `[min_lag, max_lag]` 窗口内同机构最新预测计算修正幅度，"
                "严格避免未来信息泄露。本平台不内置或伪造任何历史 CapEx 事件。",
                "Point-in-time methodology: upload a CSV with `customer_ticker,event_date,capex_change_pct,source,notes`. "
                "For each event, the engine compares each institution's latest pre-event supplier EPS estimate against "
                "the same institution's latest estimate inside `[min_lag, max_lag]` days (censored at `as_of`). "
                "No CapEx events are fabricated or pre-bundled.",
            )
        )
    elif as_of is None:
        st.info(
            tr(
                "当前数据库暂无快照日期，无法确定评估截止日 (`as_of`)。",
                "No snapshot date available yet — run the pipeline before running the lead-lag study.",
            )
        )
    else:
        try:
            events_df = pd.read_csv(uploaded_events)
            study_config = LeadLagConfig(
                min_lag_days=min_lag_days,
                max_lag_days=max_lag_days,
                min_revenue_share_pct=min_rev_share,
                min_samples=min_samples,
            )
            cur_ll = data.get_cursor()
            try:
                links_df, reports_df = load_study_inputs(cur_ll, as_of)
            finally:
                cur_ll.close()
            study = compute_lead_lag_study(
                events_df,
                links_df,
                reports_df,
                as_of,
                study_config,
            )
        except (
            ValueError,
            KeyError,
            duckdb.Error,
            pd.errors.EmptyDataError,
            pd.errors.ParserError,
            UnicodeDecodeError,
        ) as exc:
            st.error(tr(f"运行领先滞后研究失败：{exc}", f"Failed to run lead-lag study: {exc}"))
        else:
            lk1, lk2, lk3, lk4 = st.columns(4)
            lk1.metric(tr("有效观测数", "Observations"), study.observation_count)
            lk2.metric(
                tr("Spearman IC", "Spearman IC"),
                f"{study.spearman_ic:.3f}" if study.spearman_ic is not None else "—",
            )
            lk3.metric(
                tr("营收加权 IC", "Rev-Weighted IC"),
                f"{study.revenue_share_weighted_ic:.3f}"
                if study.revenue_share_weighted_ic is not None
                else "—",
            )
            lk4.metric(
                tr("平均供应商 EPS 修正 %", "Mean Supplier EPS Rev %"),
                f"{study.mean_supplier_eps_revision_pct * 100:+.2f}%"
                if study.mean_supplier_eps_revision_pct is not None
                else "—",
            )

            if study.observations:
                obs_df = pd.DataFrame([o.model_dump(mode="python") for o in study.observations])
                rev_shares = pd.to_numeric(obs_df["revenue_share_pct"], errors="coerce").fillna(0.0)
                max_share = float(rev_shares.max()) if not rev_shares.empty else 0.0
                sizes = (
                    (rev_shares / max_share) * 26.0 + 10.0
                    if max_share > 0
                    else [14.0] * len(obs_df)
                )
                hover_texts = [
                    f"{row.customer_ticker} → {row.supplier_ticker}<br>"
                    f"Event: {row.event_date}<br>"
                    f"Rev Share: {row.revenue_share_pct:.1f}%<br>"
                    f"Institutions: {row.institution_count}<br>"
                    f"Source: {row.source}"
                    for row in obs_df.itertuples(index=False)
                ]
                fig_ll = go.Figure(
                    go.Scatter(
                        x=obs_df["capex_change_pct"] * 100.0,
                        y=obs_df["supplier_eps_revision_pct"] * 100.0,
                        mode="markers",
                        text=hover_texts,
                        hovertemplate="%{text}<br>CapEx Δ: %{x:+.1f}%<br>EPS Rev: %{y:+.2f}%<extra></extra>",
                        marker=dict(
                            size=sizes,
                            color="#0ea5e9",
                            opacity=0.8,
                            line=dict(color="#0369a1", width=1),
                        ),
                    )
                )
                fig_ll.update_layout(
                    xaxis=dict(title=tr("客户 CapEx 变动 (%)", "Customer CapEx Change (%)")),
                    yaxis=dict(
                        title=tr(
                            "供应商 EPS 一致预期修正 (%)",
                            "Supplier EPS Revision (%)",
                        )
                    ),
                    height=380,
                    margin=dict(l=10, r=20, t=20, b=30),
                )
                show_plotly(fig_ll)
                st.dataframe(obs_df, use_container_width=True, hide_index=True)
            else:
                st.info(
                    tr(
                        "在当前事件列表、滞后窗口与供应链映射下无匹配的同机构观测样本。",
                        "No matched same-institution observations found for the uploaded events and lag window.",
                    )
                )

            study_json = json.dumps(
                study.model_dump(mode="json"),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
                allow_nan=False,
            )
            st.download_button(
                tr("⬇️ 下载领先滞后研究 (.json)", "⬇️ Download Lead-Lag JSON (.json)"),
                data=study_json.encode("utf-8"),
                file_name=f"lead_lag_{as_of.isoformat()}.json",
                mime="application/json",
                use_container_width=True,
                key="ll_dl_json",
            )


with tab_ll:
    if require_role(
        "viewer",
        section_title=tr("CapEx→EPS 领先滞后研究（量化实验室）", "CapEx→EPS Lead-Lag Study (Lab)"),
        stop=False,
    ):
        _render_ll_tab()
