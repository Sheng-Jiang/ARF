"""US live operational book page."""

import streamlit as st

from webapp import data
from webapp.auth import require_role
from webapp.book_views import render_operational_book
from webapp.mobile import inject_mobile_css
from webapp.ui import render_context_bar, render_sidebar, tr

st.set_page_config(
    page_title=tr("ARF — 美股账本", "ARF — US Book"),
    page_icon="📘",
    layout="wide",
)
inject_mobile_css()
require_role("viewer", section_title=tr("美股账本", "US Book"))

selected = render_sidebar()
if selected is None:
    st.info(tr("请在左侧选择快照日期。", "Select a snapshot date in the sidebar."))
    st.stop()
as_of = data.latest_scored_date(selected, leg="US")
if as_of is None:
    st.error(tr("没有可用的美股快照。", "No scored US snapshot is available."))
    st.stop()

st.title(tr("美股账本 ($10K)", "US Book ($10K)"))
render_context_bar(as_of)
render_operational_book("us_10k", as_of)
