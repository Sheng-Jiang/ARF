from datetime import date
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go


def _fmt(val: object, fmt: str = ".1f") -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return "—"
    try:
        return format(float(val), fmt)
    except (TypeError, ValueError):
        return str(val)


def _pct(val: object) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return "—"
    try:
        return f"{float(val)*100:.1f}%"
    except (TypeError, ValueError):
        return str(val)


def _froth_marker(row: pd.Series) -> str:
    val = row.get("froth_flag")
    if pd.notna(val) and bool(val):
        return "★"
    return ""


def _leg_table(df: pd.DataFrame) -> str:
    cols = [
        ("Ticker", lambda r: r["ticker"]),
        ("Name", lambda r: r.get("name", "")),
        ("Layer", lambda r: r.get("layer", "")),
        ("ARF", lambda r: _fmt(r.get("arf"))),
        ("D", lambda r: _fmt(r.get("decile"), ".0f")),
        ("E", lambda r: _fmt(r.get("e_score"))),
        ("V", lambda r: _fmt(r.get("v_score"))),
        ("Froth", lambda r: "**True** ★" if (pd.notna(r.get("froth_flag")) and bool(r.get("froth_flag"))) else "False"),
        ("Fwd P/E", lambda r: _fmt(r.get("forward_pe"))),
        ("P/S", lambda r: _fmt(r.get("ps_ratio"))),
        ("Rev YoY", lambda r: _pct(r.get("revenue_yoy_growth"))),
        ("ROE", lambda r: _pct(r.get("roe"))),
    ]
    header = " | ".join(c[0] for c in cols)
    sep = " | ".join("---" for _ in cols)
    rows = []
    for _, row in df.sort_values("arf", ascending=False, na_position="last").iterrows():
        rows.append(" | ".join(fn(row) for _, fn in cols))
    return "\n".join([header, sep] + rows)


def _preipo_table(df: pd.DataFrame) -> str:
    header = "Name | Layer | Leg"
    sep = "--- | --- | ---"
    rows = []
    for _, row in df.iterrows():
        rows.append(f"{row.get('name','')} | {row.get('layer','')} | {row.get('leg','')}")
    return "\n".join([header, sep] + rows)


def _newcomer_table(df: pd.DataFrame) -> str:
    """Newcomer leaderboard — no decile/froth columns (they rank in their own
    small group, see compute_arf cohort handling)."""
    cols = [
        ("Ticker", lambda r: r["ticker"]),
        ("Name", lambda r: r.get("name", "")),
        ("Layer", lambda r: r.get("layer", "")),
        ("ARF", lambda r: _fmt(r.get("arf"))),
        ("E", lambda r: _fmt(r.get("e_score"))),
        ("V", lambda r: _fmt(r.get("v_score"))),
        ("Fwd P/E", lambda r: _fmt(r.get("forward_pe"))),
        ("P/S", lambda r: _fmt(r.get("ps_ratio"))),
        ("Rev YoY", lambda r: _pct(r.get("revenue_yoy_growth"))),
        ("ROE", lambda r: _pct(r.get("roe"))),
    ]
    header = " | ".join(c[0] for c in cols)
    sep = " | ".join("---" for _ in cols)
    rows = []
    for _, row in df.sort_values("arf", ascending=False, na_position="last").iterrows():
        rows.append(" | ".join(fn(row) for _, fn in cols))
    return "\n".join([header, sep] + rows)


def _europe_table(df: pd.DataFrame) -> str:
    return _preipo_table(df)


def render_markdown(df: pd.DataFrame, as_of: date) -> str:
    use_cohort = "cohort" in df.columns
    us = df[df["leg"] == "US"]
    china = df[df["leg"] == "China"]
    preipo = df[df["leg"] == "Pre-IPO"]
    europe = df[df["leg"] == "Europe-ref"]

    if use_cohort:
        us_core = us[us["cohort"] == "core"]
        us_new = us[us["cohort"] == "newcomer"]
        us_hot = us[us["cohort"] == "hotspot"]
        china_core = china[china["cohort"] == "core"]
        china_new = china[china["cohort"] == "newcomer"]
        china_hot = china[china["cohort"] == "hotspot"]

        d1_us = int((us_core["decile"] == 1).sum()) if len(us_core) else 0
        d1_china = int((china_core["decile"] == 1).sum()) if len(china_core) else 0
        froth_us = int((us_core["froth_flag"] == True).sum()) if len(us_core) else 0  # noqa: E712
        froth_china = int((china_core["froth_flag"] == True).sum()) if len(china_core) else 0  # noqa: E712

        us_hot_sfx = f" + 热点 {len(us_hot)}" if len(us_hot) else ""
        cn_hot_sfx = f" + 热点 {len(china_hot)}" if len(china_hot) else ""
        lines = [
            f"# AI Relevance Factor Report — {as_of}",
            "",
            f"**As of:** {as_of}  |  **US core:** {len(us_core)} + 新秀 {len(us_new)}{us_hot_sfx}"
            f"  |  **China core:** {len(china_core)} + 新秀 {len(china_new)}{cn_hot_sfx}",
            "",
            "## Bubble Thermometer Summary (核心榜)",
            "",
            "| Leg | D1 count | Froth flags |",
            "| --- | --- | --- |",
            f"| US | {d1_us} | {froth_us} |",
            f"| China | {d1_china} | {froth_china} |",
            "",
            "> ★ = froth flag (D1 + ROE < cost-of-equity + P/S > 25)；新秀与热点独立排名、不占 D1–D10。",
            "",
        ]

        if len(us_core):
            lines += ["## US Leg — 核心榜 (45)", "", _leg_table(us_core), ""]
        if len(china_core):
            lines += ["## China Leg — 核心榜 (45)", "", _leg_table(china_core), ""]
        if len(us_new):
            lines += ["## US Leg — 新秀榜", "", _newcomer_table(us_new), ""]
        if len(china_new):
            lines += ["## China Leg — 新秀榜", "", _newcomer_table(china_new), ""]
        if len(us_hot):
            lines += ["## US Leg — 市场热点 (Hotspots)", "", _newcomer_table(us_hot), ""]
        if len(china_hot):
            lines += ["## China Leg — 市场热点 (Hotspots)", "", _newcomer_table(china_hot), ""]
        if len(preipo):
            lines += ["## 新秀观察 (Pre-IPO)", "", _preipo_table(preipo), ""]
        return "\n".join(lines)

    d1_us = int((us["decile"] == 1).sum()) if len(us) else 0
    d1_china = int((china["decile"] == 1).sum()) if len(china) else 0
    froth_us = int((us["froth_flag"] == True).sum()) if len(us) else 0  # noqa: E712
    froth_china = int((china["froth_flag"] == True).sum()) if len(china) else 0  # noqa: E712

    lines = [
        f"# AI Relevance Factor Report — {as_of}",
        "",
        f"**As of:** {as_of}  |  **US names:** {len(us)}  |  **China names:** {len(china)}",
        "",
        "## Bubble Thermometer Summary",
        "",
        "| Leg | D1 count | Froth flags |",
        "| --- | --- | --- |",
        f"| US | {d1_us} | {froth_us} |",
        f"| China | {d1_china} | {froth_china} |",
        "",
        "> ★ = froth flag (D1 + ROE < cost-of-equity + P/S > 25)",
        "",
    ]

    if len(us):
        lines += ["## US Leg", "", _leg_table(us), ""]

    if len(china):
        lines += ["## China Leg", "", _leg_table(china), ""]

    if len(preipo):
        lines += ["## Pre-IPO Sub-Universe", "", _preipo_table(preipo), ""]

    if len(europe):
        lines += ["## Europe Chokepoint Reference", "", _europe_table(europe), ""]

    return "\n".join(lines)


def render_thermometer_html(thermo: pd.DataFrame) -> str:
    """Return a standalone Plotly HTML chart of bubble-thermometer series."""
    fig = go.Figure()

    if len(thermo):
        for leg in thermo["leg"].unique():
            leg_df = thermo[thermo["leg"] == leg].sort_values("as_of_date")
            if "count_absolute_froth" in leg_df.columns:
                fig.add_trace(go.Scatter(
                    x=leg_df["as_of_date"],
                    y=leg_df["count_absolute_froth"],
                    mode="lines+markers",
                    name=f"{leg} — absolute froth count",
                    line={"width": 3},
                ))
            fig.add_trace(go.Scatter(
                x=leg_df["as_of_date"],
                y=leg_df["count_froth"],
                mode="lines+markers",
                name=f"{leg} — relative froth count (D1)",
                line={"dash": "dash", "width": 1.5},
            ))
            fig.add_trace(go.Scatter(
                x=leg_df["as_of_date"],
                y=leg_df["count_arf_gte_90"],
                mode="lines+markers",
                name=f"{leg} — ARF ≥ 90 count",
                line={"dash": "dot", "width": 1},
            ))
            if "count_solvency_stress" in leg_df.columns:
                fig.add_trace(go.Scatter(
                    x=leg_df["as_of_date"],
                    y=leg_df["count_solvency_stress"],
                    mode="lines+markers",
                    name=f"{leg} — S-Flag solvency stress count",
                    line={"width": 2.5},
                    marker={"symbol": "diamond", "size": 7},
                ))

    fig.update_layout(
        title="ARF Bubble Thermometer",
        xaxis_title="Date",
        yaxis_title="Count of names",
        hovermode="x unified",
    )
    return fig.to_html(full_html=True, include_plotlyjs="cdn")


def _render_gemini_section(conn, as_of: date) -> str:
    import json

    from arf.db import query_gemini_summaries
    
    try:
        summaries_df = query_gemini_summaries(conn, as_of, "overview")
    except Exception:
        return ""
        
    if summaries_df.empty:
        return ""
        
    lines = ["", "## Qualitative Market Sentiment (Gemini Overview)", ""]
    for _, r in summaries_df.iterrows():
        ticker = r.get("ticker", "")
        name = r.get("name", "")
        headline = r.get("headline", "")
        bullets_raw = r.get("bullets_json", "[]")
        reconcile = r.get("reconcile", "")
        
        try:
            bullets = json.loads(bullets_raw)
        except Exception:
            bullets = []
            
        lines.append(f"### {name} ({ticker})")
        if headline:
            lines.append(f"**Headline:** {headline}")
            lines.append("")
        if bullets:
            lines.append("**Key News & Developments:**")
            for b in bullets:
                lines.append(f"- {b}")
            lines.append("")
        if reconcile:
            lines.append(f"**ARF Reconciliation:** {reconcile}")
            lines.append("")
            
    return "\n".join(lines)


def write_report(df: pd.DataFrame, thermo: pd.DataFrame, as_of: date, output_dir: Path, conn=None) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    md = render_markdown(df, as_of=as_of)
    if conn is not None:
        gemini_sec = _render_gemini_section(conn, as_of)
        if gemini_sec:
            md += "\n" + gemini_sec
            
    (output_dir / f"arf_{as_of}.md").write_text(md, encoding="utf-8")
    html = render_thermometer_html(thermo)
    (output_dir / "thermometer.html").write_text(html, encoding="utf-8")

