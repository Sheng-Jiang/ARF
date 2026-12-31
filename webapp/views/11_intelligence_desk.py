"""Publishing: deterministic quarterly memo packs and weekly delta briefings."""

from __future__ import annotations

from datetime import date

import duckdb
import pandas as pd
import streamlit as st

from arf.alerts import compute_weekly_delta, render_weekly_briefing_markdown
from arf.memo import (
    build_flagged_names_table,
    build_froth_solvency_matrix,
    build_theme_cohort_table,
    build_three_pole_table,
    build_value_chain_table,
    build_vertical_scurve_table,
    render_memo_markdown,
)
from arf.memo_render import default_shock_scenarios, render_flagship_memo_html
from webapp import data
from webapp.auth import require_role
from webapp.mobile import inject_mobile_css
from webapp.ui import badge_computed, render_context_bar, render_sidebar, tr

st.set_page_config(
    page_title=tr("ARF — 备忘录与发布", "ARF — Publishing"),
    page_icon="🏛️",
    layout="wide",
)
inject_mobile_css()
require_role(
    "guest",
    section_title=tr("备忘录与发布", "Publishing"),
)

selected = render_sidebar()
if selected is None:
    st.info(tr("请在左侧选择快照日期。", "Select a snapshot date in the sidebar."))
    st.stop()

try:
    as_of = data.latest_common_scored_date(selected)
except duckdb.Error as exc:
    st.error(tr(f"无法查找双腿评分快照：{exc}", f"Unable to find a scored snapshot for both legs: {exc}"))
    st.stop()

if as_of is None:
    st.info(
        tr(
            "所选日期及之前没有同时完成美股与中国腿评分的快照。",
            "No snapshot on or before the selected date has completed scoring for both US and China legs.",
        )
    )
    st.stop()

st.title(tr("备忘录与发布", "Publishing"))
if as_of != selected:
    st.warning(
        tr(
            f"所选日期 **{selected}** 并非双腿完整评分日；本页使用最近的双腿评分快照 **{as_of}**。",
            f"Selected date **{selected}** is not a fully scored date for both legs; using the latest common snapshot **{as_of}**.",
        )
    )
render_context_bar(as_of)
badge_computed("Memo & Briefing")


def _load_memo_tables(
    target_date: date,
) -> tuple[object, object, object, object, object, object]:
    cursor = data.get_cursor()
    try:
        try:
            flagged_names = build_flagged_names_table(cursor, target_date)
        except duckdb.Error:
            flagged_names = pd.DataFrame()
        return (
            build_three_pole_table(cursor, target_date),
            build_froth_solvency_matrix(cursor, target_date),
            build_theme_cohort_table(cursor, target_date, data.UNIVERSE_PATH),
            build_vertical_scurve_table(cursor, target_date),
            build_value_chain_table(cursor, target_date),
            flagged_names,
        )
    finally:
        cursor.close()


memo_tab, delta_tab = st.tabs([
    tr("季度备忘录", "Quarterly Memo"),
    tr("周度变动简报", "Weekly Delta Briefing"),
])

with memo_tab:
    st.subheader(tr("季度备忘录", "Quarterly Memo"))
    memo_lang = "zh" if tr("zh", "en") == "zh" else "en"
    include_tearsheet = st.checkbox(
        tr("包含咨询条款页", "Include advisory tear-sheet"),
        value=True,
    )

    try:
        three_pole, froth_solvency, themes, s_curves, value_chain, flagged_names = (
            _load_memo_tables(as_of)
        )
        memo_md = render_memo_markdown(
            as_of,
            three_pole,
            froth_solvency,
            themes,
            s_curves,
            value_chain,
        )
        memo_html = render_flagship_memo_html(
            as_of,
            three_pole,
            froth_solvency,
            themes,
            s_curves,
            value_chain,
            flagged_names,
            lang=memo_lang,
            include_tearsheet=include_tearsheet,
            shock_scenarios=default_shock_scenarios(),
        )
    except (duckdb.Error, ValueError, OSError, KeyError) as exc:
        st.error(tr(f"无法生成备忘录：{exc}", f"Unable to generate memo: {exc}"))
    else:
        col1, col2 = st.columns(2)
        with col1:
            st.download_button(
                tr("下载 Markdown", "Download Markdown"),
                data=memo_md.encode("utf-8"),
                file_name=f"arf_memo_{as_of.isoformat()}.md",
                mime="text/markdown",
                use_container_width=True,
            )
        with col2:
            st.download_button(
                tr("下载 HTML", "Download HTML"),
                data=memo_html.encode("utf-8"),
                file_name=f"arf_memo_{as_of.isoformat()}.html",
                mime="text/html",
                use_container_width=True,
            )
        st.markdown(memo_md)

with delta_tab:
    st.subheader(tr("周度变动简报", "Weekly Delta Briefing"))
    try:
        cursor = data.get_cursor()
        try:
            weekly_delta = compute_weekly_delta(cursor, as_of=as_of)
            briefing_md = render_weekly_briefing_markdown(
                weekly_delta,
                lang=memo_lang,
            )
        finally:
            cursor.close()
    except (duckdb.Error, ValueError) as exc:
        st.error(tr(f"无法生成周度简报：{exc}", f"Unable to generate weekly briefing: {exc}"))
    else:
        st.download_button(
            tr("下载周度简报", "Download Weekly Briefing"),
            data=briefing_md.encode("utf-8"),
            file_name=f"arf_weekly_delta_{as_of.isoformat()}.md",
            mime="text/markdown",
            use_container_width=True,
        )
        st.markdown(briefing_md)
