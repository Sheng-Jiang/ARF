"""ARF 仪表盘 — 页面导航路由、Google OAuth IAM 与语言配置。"""
import streamlit as st

from webapp.auth import (
    AuthContext,
    Role,
    get_auth_context,
    has_role,
    render_account_sidebar,
    require_role,
)
from webapp.ui import get_current_lang, render_language_switcher

# Determine active language before building navigation
is_en = get_current_lang() == "en"

st.set_page_config(
    page_title="ARF — AI Analyst Desk" if is_en else "ARF — AI 投研工作台",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="auto",
)

# Page specs are defined once and titled per language, with `min_role`
# controlling router-level IAM visibility. `url_path` is deliberately
# language-neutral so deep links keep working when the user flips languages.
_PAGES = {
    "valuation": (
        {"zh": "估值", "en": "Valuation"},
        [
            {"path": "views/00_executive_overview.py", "zh": "核心指标概览", "en": "Executive Overview", "icon": "📊", "default": True, "min_role": "guest"},
            {"path": "views/01_valuation_leaderboard.py", "zh": "估值榜单", "en": "Valuation Leaderboard", "icon": "🧮", "url_path": "valuation-leaderboard", "min_role": "guest"},
            {"path": "views/03_bubble_thermometer.py", "zh": "泡沫温度计", "en": "Bubble Thermometer", "icon": "🌡️", "url_path": "bubble-thermometer", "min_role": "guest"},
            {"path": "views/08_dual_value_chain.py", "zh": "双价值链", "en": "Dual Value Chain", "icon": "⚖️", "url_path": "dual-value-chain", "min_role": "guest"},
        ],
    ),
    "research": (
        {"zh": "研究", "en": "Research"},
        [
            {"path": "views/09_ai_radar.py", "zh": "AI 投资雷达", "en": "AI Opportunity Radar", "icon": "🤖", "url_path": "ai-radar", "min_role": "guest"},
            {"path": "views/05_ai_screener.py", "zh": "AI 智能选股", "en": "AI Stock Screener", "icon": "🔍", "url_path": "ai-screener", "min_role": "guest"},
            {"path": "views/07_oneclick_report.py", "zh": "一键研报", "en": "1-Click Research Note", "icon": "📝", "url_path": "research-note", "min_role": "guest"},
            {"path": "views/04_technical_backtest.py", "zh": "技术指标与回测", "en": "Technical Analysis & Backtest", "icon": "📈", "url_path": "technical-backtest", "min_role": "viewer"},
        ],
    ),
    "execution": (
        {"zh": "执行与模拟", "en": "Execution & Simulation"},
        [
            {"path": "views/10_cio_desk.py", "zh": "AI CIO 投资总监", "en": "AI CIO Executive Desk", "icon": "💼", "url_path": "cio-desk", "min_role": "operator"},
            {"path": "views/11_intelligence_desk.py", "zh": "智能投研台与尽调工坊", "en": "Intelligence Desk & DD Studio", "icon": "🏛️", "url_path": "intelligence-desk", "min_role": "guest"},
        ],
    ),
    "system": (
        {"zh": "系统", "en": "System"},
        [
            {"path": "views/06_system_admin.py", "zh": "系统管理", "en": "System Administration", "icon": "⚙️", "url_path": "system-admin", "min_role": "operator"},
        ],
    ),
}

_GROUP_ORDER = {
    "en": ("valuation", "research", "execution", "system"),
    "zh": ("valuation", "research", "execution", "system"),
}


def _visible_page_specs(
    lang: str,
    ctx: AuthContext | None = None,
) -> dict[str, list[dict[str, object]]]:
    """Filter ``_PAGES`` by the caller's role without instantiating ``st.Page``."""
    active_ctx = ctx if ctx is not None else get_auth_context()
    visible: dict[str, list[dict[str, object]]] = {}
    for group_key in _GROUP_ORDER[lang]:
        group_labels, specs = _PAGES[group_key]
        items: list[dict[str, object]] = []
        for spec in specs:
            min_role: Role = spec.get("min_role", "guest")  # type: ignore[assignment]
            if not has_role(min_role, active_ctx):
                continue
            items.append(spec)
        if items:
            visible[group_labels[lang]] = items
    return visible


def _build_pages(lang: str, ctx: AuthContext | None = None) -> dict[str, list[st.Page]]:
    nav: dict[str, list[st.Page]] = {}
    for group_label, specs in _visible_page_specs(lang, ctx).items():
        items: list[st.Page] = []
        for spec in specs:
            kwargs: dict[str, object] = {}
            if spec.get("url_path"):
                kwargs["url_path"] = spec["url_path"]
            if spec.get("visibility"):
                kwargs["visibility"] = spec["visibility"]
            if spec.get("default"):
                kwargs["default"] = True
            items.append(
                st.Page(
                    str(spec["path"]),
                    title=str(spec[lang]),
                    icon=str(spec["icon"]),
                    **kwargs,  # type: ignore[arg-type]
                )
            )
        nav[group_label] = items
    return nav


def _run_app() -> None:
    auth_ctx = get_auth_context()
    render_account_sidebar(auth_ctx)

    # Rendered from the root app so the switcher exists on *every* page, including
    # pages that do not call render_sidebar() and full-screen auth gate views.
    render_language_switcher()

    nav_pages = _build_pages(get_current_lang(), auth_ctx)
    if not nav_pages:
        require_role(
            "viewer",
            ctx=auth_ctx,
            section_title="ARF — AI Analyst Desk" if get_current_lang() == "en" else "ARF — AI 投研工作台",
        )
    else:
        pg = st.navigation(nav_pages)
        pg.run()


from streamlit.runtime.scriptrunner_utils.script_run_context import (  # noqa: E402
    get_script_run_ctx,
)

if get_script_run_ctx() is not None:
    _run_app()
