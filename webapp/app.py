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
    "today": (
        {"zh": "今日", "en": "Today"},
        [
            {"path": "views/00_executive_overview.py", "zh": "晨会简报", "en": "Morning Brief", "icon": "📊", "default": True, "min_role": "guest"},
        ],
    ),
    "books": (
        {"zh": "实盘账本", "en": "Books"},
        [
            {"path": "views/02_book_cn_hk.py", "zh": "中国 A+H 账本", "en": "China A+HK Book", "icon": "📙", "url_path": "book-cn-hk", "min_role": "viewer"},
            {"path": "views/02b_book_us.py", "zh": "美股账本", "en": "US Book", "icon": "📘", "url_path": "book-us", "min_role": "viewer"},
        ],
    ),
    "research": (
        {"zh": "投研覆盖", "en": "Research"},
        [
            {"path": "views/01_valuation_leaderboard.py", "zh": "覆盖池与估值", "en": "Coverage", "icon": "🧮", "url_path": "valuation-leaderboard", "min_role": "guest"},
            {"path": "views/07_oneclick_report.py", "zh": "个股工作台", "en": "Company Workspace", "icon": "📝", "url_path": "research-note", "min_role": "guest"},
            {"path": "views/09_ai_radar.py", "zh": "标的发现", "en": "Discovery", "icon": "🤖", "url_path": "ai-radar", "min_role": "guest"},
            {"path": "views/05_ai_screener.py", "zh": "多因子选股", "en": "Stock Screener", "icon": "🔍", "url_path": "ai-screener", "min_role": "guest"},
        ],
    ),
    "risk": (
        {"zh": "风险与政体", "en": "Risk & Regime"},
        [
            {"path": "views/03_bubble_thermometer.py", "zh": "宏观政体与温度计", "en": "Regime & Thermometer", "icon": "🌡️", "url_path": "bubble-thermometer", "min_role": "guest"},
            {"path": "views/08_dual_value_chain.py", "zh": "双价值链与冲击", "en": "Value Chain & Shocks", "icon": "⚖️", "url_path": "dual-value-chain", "min_role": "guest"},
        ],
    ),
    "decisions": (
        {"zh": "投委会与发布", "en": "Decisions & Publishing"},
        [
            {"path": "views/10_cio_desk.py", "zh": "周一投委会", "en": "Monday IC", "icon": "💼", "url_path": "cio-desk", "min_role": "operator"},
            {"path": "views/11_intelligence_desk.py", "zh": "备忘录与发布", "en": "Publishing", "icon": "🏛️", "url_path": "intelligence-desk", "min_role": "guest"},
        ],
    ),
    "lab": (
        {"zh": "量化实验室", "en": "Lab"},
        [
            {"path": "views/12_lab_mandate_replay.py", "zh": "多空委托回放", "en": "Mandate Replay ($100K L/S)", "icon": "🧪", "url_path": "lab-mandate-replay", "min_role": "viewer"},
            {"path": "views/13_lab_audits.py", "zh": "时点回放与领先滞后", "en": "Empirical & Lead-Lag Audits", "icon": "🔬", "url_path": "lab-audits", "min_role": "viewer"},
            {"path": "views/04_technical_backtest.py", "zh": "技术与策略回测", "en": "Strategy Backtest", "icon": "📈", "url_path": "technical-backtest", "min_role": "viewer"},
        ],
    ),
    "operations": (
        {"zh": "系统运维", "en": "Operations"},
        [
            {"path": "views/06_system_admin.py", "zh": "管道与系统治理", "en": "Pipeline & Governance", "icon": "⚙️", "url_path": "system-admin", "min_role": "operator"},
        ],
    ),
}

_GROUP_ORDER = {
    "en": ("today", "books", "research", "risk", "decisions", "lab", "operations"),
    "zh": ("today", "books", "research", "risk", "decisions", "lab", "operations"),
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
