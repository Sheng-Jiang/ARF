"""Shared deterministic diligence scorecard UI."""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd
import streamlit as st
import yaml

from arf.db import query_diligence_assessments, save_diligence_assessment
from arf.diligence import (
    GO_THRESHOLD,
    NO_GO_THRESHOLD,
    DiligenceAssessment,
    evaluate_scorecard,
    load_scorecards,
    render_diligence_memo_markdown,
)
from webapp import data
from webapp.auth import can_operate, render_operator_action_hint
from webapp.ui import badge_computed, tr

log = logging.getLogger(__name__)
_SKILLS_DIR = Path(__file__).resolve().parents[1] / "config" / "skills"
_ARCHIVE_COLUMNS = (
    "assessment_id",
    "as_of_date",
    "scorecard_id",
    "target_name",
    "ticker",
    "weighted_score",
    "verdict",
    "created_at",
)


def _assessment_from_archive(row: pd.Series) -> DiligenceAssessment:
    def _optional_text(name: str, default: str = "") -> str:
        raw = row.get(name)
        if raw is None or pd.isna(raw):
            return default
        text = str(raw).strip()
        return text or default

    def _json_field(name: str, default: object) -> object:
        raw = row.get(name)
        if raw is None or pd.isna(raw):
            return default
        return json.loads(str(raw))

    as_of = row.get("as_of_date")
    if isinstance(as_of, pd.Timestamp):
        as_of = as_of.date()
    return DiligenceAssessment.model_validate(
        {
            "scorecard_id": row.get("scorecard_id"),
            "scorecard_name": row.get("scorecard_name"),
            "target_name": row.get("target_name"),
            "ticker": _optional_text("ticker") or None,
            "as_of_date": as_of,
            "evaluator": _optional_text("evaluator", "ARF Analyst Desk"),
            "weighted_score": row.get("weighted_score"),
            "verdict": row.get("verdict"),
            "critical_vetoes": _json_field("critical_vetoes_json", []),
            "results": _json_field("results_json", []),
            "quant_context": _json_field("quant_context_json", {}),
            "executive_summary": _optional_text("executive_summary"),
        }
    )


def render_diligence_studio(as_of: date, default_ticker: str = "") -> None:
    st.subheader(tr("尽调评分卡", "Diligence Scorecard"))
    badge_computed("Scorecard")

    try:
        scorecards = load_scorecards(_SKILLS_DIR)
    except (ValueError, OSError, yaml.YAMLError) as exc:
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

    assessment_key = f"dd_assessment:{card_id}:{as_of.isoformat()}"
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
        else:
            st.session_state[assessment_key] = assessment.model_dump(mode="json")
            st.session_state.pop(f"{assessment_key}:saved", None)
            st.session_state.pop(f"{assessment_key}:save_status", None)

    assessment_payload = st.session_state.get(assessment_key)
    if assessment_payload:
        assessment = DiligenceAssessment.model_validate(assessment_payload)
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
            key=f"{assessment_key}:download",
        )

        saved_key = f"{assessment_key}:saved"
        if not can_operate():
            render_operator_action_hint(tr("保存尽调评估", "Saving diligence assessments"))
        if st.button(
            tr("保存评估至档案库", "Save Assessment to Archive"),
            disabled=not can_operate() or bool(st.session_state.get(saved_key)),
            use_container_width=True,
            key=f"{assessment_key}:save",
        ):
            try:
                assessment_id = save_diligence_assessment(data.get_conn(), assessment)
            except (duckdb.Error, ValueError) as exc:
                st.error(tr(f"保存评估失败：{exc}", f"Failed to save assessment: {exc}"))
            else:
                st.session_state[saved_key] = assessment_id
                if data.DATA_SOURCE == "gcs":
                    try:
                        synced = data.persist_db_to_gcs()
                    except Exception as exc:  # GCS auth and transport errors are not DuckDB errors.
                        log.exception("GCS sync failed after saving diligence assessment %s", assessment_id)
                        st.session_state[f"{assessment_key}:save_status"] = (
                            "warning",
                            str(exc),
                        )
                    else:
                        if synced:
                            st.session_state[f"{assessment_key}:save_status"] = (
                                "success",
                                "",
                            )
                        else:
                            st.session_state[f"{assessment_key}:save_status"] = (
                                "warning",
                                "",
                            )
                else:
                    st.session_state[f"{assessment_key}:save_status"] = ("success", "")
                st.rerun()

        save_status = st.session_state.get(f"{assessment_key}:save_status")
        if save_status:
            status, detail = save_status
            if status == "success":
                st.success(
                    tr(
                        "评估已保存并同步。" if data.DATA_SOURCE == "gcs" else "评估已保存。",
                        "Assessment saved and synced."
                        if data.DATA_SOURCE == "gcs"
                        else "Assessment saved.",
                    )
                )
            else:
                st.warning(
                    tr(
                        f"评估已保存至本地副本，但未同步到 GCS：{detail}",
                        f"Assessment saved locally only; GCS sync failed or was skipped: {detail}",
                    )
                )

    st.divider()
    st.markdown(tr("##### 已归档尽调评估", "##### Saved Diligence Archive"))
    filter_col1, filter_col2, filter_col3 = st.columns([2, 1, 1])
    with filter_col1:
        archive_card = st.selectbox(
            tr("按评分卡筛选", "Filter by Scorecard"),
            options=["", *sorted(scorecards)],
            format_func=lambda value: (
                tr("全部", "All") if not value else f"{scorecards[value].name} ({value})"
            ),
            key="dd_archive_filter_scorecard",
        )
    with filter_col2:
        archive_ticker = st.text_input(
            tr("代码", "Ticker"),
            key="dd_archive_filter_ticker",
        ).strip().upper()
    with filter_col3:
        archive_verdict = st.selectbox(
            tr("结论", "Verdict"),
            options=["", "GO", "CONDITIONAL", "NO_GO"],
            format_func=lambda value: value or tr("全部", "All"),
            key="dd_archive_filter_verdict",
        )

    cursor = data.get_cursor()
    try:
        archive = query_diligence_assessments(
            cursor,
            scorecard_id=archive_card or None,
            ticker=archive_ticker or None,
            verdict=archive_verdict or None,
            limit=200,
        )
    except duckdb.Error as exc:
        st.warning(tr(f"读取尽调档案失败：{exc}", f"Could not load diligence archive: {exc}"))
        archive = pd.DataFrame()
    finally:
        cursor.close()

    if archive.empty:
        st.info(tr("当前筛选条件下暂无已归档评估。", "No archived assessments match these filters."))
    else:
        visible_columns = [column for column in _ARCHIVE_COLUMNS if column in archive.columns]
        st.dataframe(archive[visible_columns], use_container_width=True, hide_index=True)
        selected_id = st.selectbox(
            tr("选择历史评估", "Select Archived Assessment"),
            options=archive["assessment_id"].astype(str).tolist(),
            key="dd_archive_assessment_id",
        )
        selected = archive.loc[archive["assessment_id"].astype(str) == selected_id]
        if not selected.empty:
            try:
                archived = _assessment_from_archive(selected.iloc[0])
                archived_memo = render_diligence_memo_markdown(archived)
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                st.error(tr(f"无法重建归档评估：{exc}", f"Unable to reconstruct archived assessment: {exc}"))
            else:
                slug = "".join(
                    char.lower() if char.isalnum() or char in ("_", "-") else "_"
                    for char in selected_id
                ).strip("_") or "assessment"
                st.download_button(
                    tr("下载归档简报", "Download Archived Memo"),
                    data=archived_memo.encode("utf-8"),
                    file_name=f"arf_dd_archive_{slug}.md",
                    mime="text/markdown",
                    key="dd_archive_download",
                )
