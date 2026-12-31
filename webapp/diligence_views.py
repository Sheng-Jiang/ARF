"""Shared deterministic diligence scorecard UI."""

from __future__ import annotations

from datetime import date

import duckdb
import streamlit as st

from arf.db import save_diligence_assessment
from arf.diligence import (
    GO_THRESHOLD,
    NO_GO_THRESHOLD,
    evaluate_scorecard,
    load_scorecards,
    render_diligence_memo_markdown,
)
from webapp import data
from webapp.auth import can_operate
from webapp.ui import badge_computed, tr


def render_diligence_studio(as_of: date, default_ticker: str = "") -> None:
    st.subheader(tr("尽调评分卡", "Diligence Scorecard"))
    badge_computed("Scorecard")

    try:
        scorecards = load_scorecards(data.UNIVERSE_PATH.parent / "skills")
    except (ValueError, OSError) as exc:
        st.error(tr(f"无法加载尽调评分卡：{exc}", f"Unable to load diligence scorecards: {exc}"))
        return

    card_id = st.selectbox(
        tr("评分卡", "Scorecard"),
        options=sorted(scorecards),
        format_func=lambda value: scorecards[value].name,
    )
    card = scorecards[card_id]
    target_name = st.text_input(
        tr("目标公司", "Target Company"),
        value=default_ticker,
        key="dd_target_name",
    )
    ticker = st.text_input(
        tr("代码（可选）", "Ticker (optional)"),
        value=default_ticker,
        key="dd_ticker",
    ).strip() or None

    scores: dict[str, float] = {}
    notes: dict[str, str] = {}
    for criterion in card.criteria:
        col_score, col_note = st.columns([1, 3])
        with col_score:
            scores[criterion.id] = st.slider(
                criterion.criterion,
                min_value=0.0,
                max_value=10.0,
                value=5.0,
                step=0.5,
                key=f"dd_score_{card_id}_{criterion.id}",
            )
        with col_note:
            notes[criterion.id] = st.text_input(
                tr("依据", "Evidence"),
                key=f"dd_note_{card_id}_{criterion.id}",
                label_visibility="collapsed",
                placeholder=criterion.guidance[:70],
            )

    if st.button(
        tr("生成 Go / Conditional / No-Go 评估", "Generate Go / Conditional / No-Go Assessment"),
        type="primary",
        use_container_width=True,
    ):
        try:
            assessment = evaluate_scorecard(
                card,
                target_name,
                scores,
                notes,
                ticker=ticker,
                as_of_date=as_of,
                evaluator="ARF Analyst Desk",
            )
        except ValueError as exc:
            st.error(tr(f"评估参数无效：{exc}", f"Invalid assessment: {exc}"))
            return

        st.metric(
            tr("加权得分", "Weighted Score"),
            f"{assessment.weighted_score:.2f} / 10",
        )
        verdict_color = (
            "red"
            if assessment.verdict == "NO_GO"
            else ("orange" if assessment.verdict == "CONDITIONAL" else "green")
        )
        st.markdown(
            f":{verdict_color}[{assessment.verdict}]"
            f" · GO ≥ {GO_THRESHOLD:.1f} · NO-GO < {NO_GO_THRESHOLD:.1f}"
        )
        if assessment.critical_vetoes:
            st.warning(
                tr(
                    f"关键否决项：{', '.join(assessment.critical_vetoes)}",
                    f"Critical vetoes: {', '.join(assessment.critical_vetoes)}",
                )
            )

        memo = render_diligence_memo_markdown(assessment)
        st.download_button(
            tr("下载尽调简报", "Download Diligence Memo"),
            data=memo.encode("utf-8"),
            file_name=f"arf_dd_{assessment.scorecard_id}_{as_of.isoformat()}.md",
            mime="text/markdown",
        )

        if st.button(
            tr("保存评估至档案库", "Save Assessment to Archive"),
            disabled=not can_operate(),
            use_container_width=True,
        ):
            try:
                save_diligence_assessment(data.get_conn(), assessment)
                if data.DATA_SOURCE == "gcs":
                    data.persist_db_to_gcs()
            except (duckdb.Error, ValueError, OSError) as exc:
                st.error(tr(f"保存评估失败：{exc}", f"Failed to save assessment: {exc}"))
            else:
                st.success(tr("评估已保存。", "Assessment saved."))
