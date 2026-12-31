"""China A+HK live operational book page."""

import streamlit as st

from webapp import data
from webapp.auth import require_role
from webapp.book_views import render_operational_book
from webapp.mobile import inject_mobile_css
from webapp.ui import render_context_bar, render_sidebar, tr

st.set_page_config(
    page_title=tr("ARF — 中国 A+H 账本", "ARF — China A+HK Book"),
    page_icon="📙",
    layout="wide",
)
inject_mobile_css()
require_role("viewer", section_title=tr("中国 A+H 账本", "China A+HK Book"))

selected = render_sidebar()
if selected is None:
    st.info(tr("请在左侧选择快照日期。", "Select a snapshot date in the sidebar."))
    st.stop()
as_of = data.latest_scored_date(selected, leg="China")
if as_of is None:
    st.error(tr("没有可用的中国 A+H 快照。", "No scored China A+HK snapshot is available."))
    st.stop()

st.title(tr("中国 A+H 账本 (¥100K)", "China A+HK Book (¥100K)"))
render_context_bar(as_of)
render_operational_book("cn_hk_100k", as_of)
