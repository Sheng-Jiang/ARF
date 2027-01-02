"""Deterministic dual-channel Exception Packet emitter (ADR-003 Interaction Form 1).

Produces two synchronized artifacts at the end of ``daily-mtm`` and ``weekly``
pipeline runs without invoking any LLM:
- ``latest_brief.json`` (AX channel): compact ``<1.2K``-token machine-readable
  JSON brief for zero-GUI morning checks (`cio-morning-brief` skill / agents).
- ``latest_brief.md`` (UX channel): 1-page BidAgent-style human exception brief
  with top status line, actionable Watchdog breaches, Dual-Book MTM summary,
  and S-Flag / Froth flag transitions.
"""
from __future__ import annotations

import json
import logging
import math
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from arf import storage
from arf.alerts import FlagTransition, compute_weekly_delta
from arf.cio_book import (
    CIOBook,
    book_custom_kills,
    book_held_tickers,
    book_watch_tickers,
    evaluate_portfolio_mtm,
    load_cio_book,
)
from arf.db import query_latest_forecasts, query_supply_chain_links
from arf.forecast import CANONICAL_SUPPLY_CHAIN_LINKS

log = logging.getLogger(__name__)


def _to_date(value: object) -> date | None:
    if value is None or value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _is_true(value: object) -> bool:
    try:
        return bool(value) if pd.notna(value) else False
    except (TypeError, ValueError):
        return False


def _clean_float(value: object, digits: int = 4) -> float | None:
    if value is None or value is pd.NA or value is pd.NaT or isinstance(value, bool):
        return None
    try:
        if pd.isna(value):
            return None
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    rounded = round(num, digits)
    return 0.0 if rounded == 0.0 else rounded


def _safe_load_book(book_path: Path | None) -> CIOBook | None:
    try:
        return load_cio_book(book_path)
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not load CIO book (%s) for exception packet: %s", book_path, exc)
        return None


def _load_latest_snapshot_readonly(conn: Any, as_of: date) -> pd.DataFrame:
    try:
        df = conn.execute(
            """
            SELECT *
            FROM snapshots
            WHERE as_of_date = (
                SELECT MAX(as_of_date) FROM snapshots WHERE as_of_date <= ?
            )
            """,
            [as_of],
        ).fetchdf()
        return df
    except Exception:  # noqa: BLE001
        return pd.DataFrame()


def _load_latest_prices_readonly(
    conn: Any,
    tickers: list[str],
    as_of: date,
    *,
    snap_df: pd.DataFrame | None = None,
) -> dict[str, tuple[date, float]]:
    clean = sorted({t.strip().upper() for t in tickers if t and t.strip()})
    if not clean:
        return {}
    snap_dates: dict[str, date] = {}
    if snap_df is not None and not snap_df.empty and {"ticker", "as_of_date"}.issubset(snap_df.columns):
        for _, s_row in snap_df.iterrows():
            tk_raw = s_row.get("ticker")
            dt_raw = _to_date(s_row.get("as_of_date"))
            if pd.notna(tk_raw) and dt_raw is not None:
                snap_dates[str(tk_raw).strip().upper()] = dt_raw
    placeholders = ", ".join("?" for _ in clean)
    try:
        rows = conn.execute(
            f"""
            SELECT UPPER(ticker) AS ticker, date, close
            FROM daily_prices
            WHERE UPPER(ticker) IN ({placeholders})
              AND date <= ?
              AND close IS NOT NULL
              AND close > 0
            ORDER BY date DESC
            """,
            [*clean, as_of],
        ).fetchall()
    except Exception:  # noqa: BLE001
        return {}

    out: dict[str, tuple[date, float]] = {}
    for tk, raw_dt, raw_close in rows:
        key = str(tk).strip().upper()
        if key in out:
            continue
        dt = _to_date(raw_dt)
        if dt is None:
            continue
        snap_d = snap_dates.get(key)
        if snap_d is not None and dt < snap_d:
            continue
        out[key] = (dt, float(raw_close))
    return out


def _load_latest_mtm_fx_readonly(conn: Any, as_of: date) -> dict[str, float]:
    try:
        row = conn.execute(
            """
            SELECT fx_rates_json
            FROM portfolio_mtm_history
            WHERE as_of_date <= ? AND fx_rates_json IS NOT NULL
            ORDER BY as_of_date DESC, recorded_at DESC
            LIMIT 1
            """,
            [as_of],
        ).fetchone()
    except Exception:  # noqa: BLE001
        return {}
    if not row or not row[0]:
        return {}
    try:
        parsed = json.loads(str(row[0]))
        if isinstance(parsed, dict):
            return {
                str(k).strip().upper(): float(v)
                for k, v in parsed.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) > 0
            }
    except Exception:  # noqa: BLE001
        pass
    return {}


def _load_technicals_readonly(conn: Any, as_of: date) -> pd.DataFrame:
    try:
        return conn.execute(
            """
            SELECT ticker, technical_score, chip_profit_ratio, chip_avg_cost,
                   ma_bullish_alignment, rsi
            FROM technical_metrics
            WHERE as_of_date = (
                SELECT MAX(as_of_date) FROM technical_metrics WHERE as_of_date <= ?
            )
            """,
            [as_of],
        ).fetchdf()
    except Exception:  # noqa: BLE001
        return pd.DataFrame()


def _load_forecasts_readonly(conn: Any, as_of: date) -> pd.DataFrame:
    try:
        return query_latest_forecasts(conn, horizon_days=90, as_of_date=as_of)
    except Exception:  # noqa: BLE001
        return pd.DataFrame()


def _load_links_readonly(conn: Any) -> pd.DataFrame:
    try:
        df = query_supply_chain_links(conn)
        if not df.empty:
            return df
    except Exception:  # noqa: BLE001
        pass
    return pd.DataFrame(CANONICAL_SUPPLY_CHAIN_LINKS)


def _compact_transition(item: FlagTransition, held_set: set[str]) -> dict[str, Any]:
    return {
        "ticker": item.ticker,
        "name": item.name or item.ticker,
        "leg": item.leg,
        "held": item.ticker.strip().upper() in held_set,
        "arf_curr": _clean_float(item.arf_curr, 1),
        "decile_curr": item.decile_curr,
    }


def _compute_flag_transitions_readonly(
    conn: Any,
    as_of: date,
    held_set: set[str],
) -> dict[str, Any]:
    empty = {
        "as_of_date": None,
        "previous_as_of_date": None,
        "solvency_entered": [],
        "solvency_exited": [],
        "froth_entered": [],
        "froth_exited": [],
    }
    try:
        raw_dates = conn.execute(
            "SELECT DISTINCT as_of_date FROM snapshots WHERE as_of_date <= ? ORDER BY as_of_date ASC",
            [as_of],
        ).fetchall()
    except Exception:  # noqa: BLE001
        return empty

    dates = sorted({d for (raw,) in raw_dates if (d := _to_date(raw)) is not None})
    if len(dates) < 2:
        return empty

    try:
        delta = compute_weekly_delta(conn, as_of=dates[-1], previous_as_of=dates[-2])
    except Exception:  # noqa: BLE001
        return empty

    return {
        "as_of_date": delta.as_of_date.isoformat(),
        "previous_as_of_date": delta.previous_as_of_date.isoformat(),
        "solvency_entered": [_compact_transition(t, held_set) for t in delta.solvency_entered],
        "solvency_exited": [_compact_transition(t, held_set) for t in delta.solvency_exited],
        "froth_entered": [_compact_transition(t, held_set) for t in delta.froth_entered],
        "froth_exited": [_compact_transition(t, held_set) for t in delta.froth_exited],
    }


def _fmt_signed_ccy(amount: float, symbol: str) -> str:
    sign = "+" if amount >= 0 else "-"
    return f"{sign}{symbol}{abs(amount):,.2f}"


def _render_exception_markdown(
    packet: dict[str, Any],
    currency_symbols: dict[str, str],
    lang: str = "en",
) -> str:
    is_zh = lang == "zh"
    status = packet["status"]
    as_of_str = packet["as_of_date"]
    alerts: list[dict[str, Any]] = packet["watchdog_alerts"]["items"]
    transitions = packet["flag_transitions"]

    if status == "ALL_CLEAR":
        status_line = (
            "🟢 ALL CLEAR — 0 项风控突破，双组合运行正常。"
            if is_zh
            else "🟢 ALL CLEAR — 0 Watchdog breaches, 0 active book vetoes."
        )
    elif status == "CRITICAL_BREACH":
        crit_n = packet["watchdog_alerts"]["critical_count"]
        status_line = (
            f"🔴 [DECISION REQUIRED] — 检测到 {max(crit_n, 1)} 项硬性风控突破，需 CIO 决策。"
            if is_zh
            else f"🔴 [DECISION REQUIRED] — {max(crit_n, 1)} critical breach(es) require CIO action."
        )
    else:
        status_line = (
            "🟡 [REVIEW REQUIRED] — 检测到预警或风险标记迁移，建议复核。"
            if is_zh
            else "🟡 [REVIEW REQUIRED] — Warning or risk-flag transition detected for review."
        )

    title = (
        f"# ARF 每日异常简报 — {as_of_str}"
        if is_zh
        else f"# ARF Exception Brief — {as_of_str}"
    )
    lines = [
        title,
        "",
        f"**{'状态' if is_zh else 'Status'}:** {status_line}",
        "",
    ]

    if alerts:
        lines.append("## 触发规则与处置建议" if is_zh else "## Actionable Watchdog Alerts")
        lines.append("")
        for item in alerts:
            badge = (
                "🔴 [DECISION REQUIRED]"
                if item["decision_required"]
                else "🟡 [REVIEW REQUIRED]"
            )
            held_tag = (
                ("持仓" if is_zh else "HELD")
                if item["held"]
                else ("观察" if is_zh else "WATCH")
            )
            name_part = f" ({item['name']})" if item.get("name") and item["name"] != item["ticker"] else ""
            lines.append(
                f"- **{badge} `{item['ticker']}`{name_part}** [{held_tag}] — `{item['alert_type']}`"
            )
            lines.append(
                f"  - **{'规则' if is_zh else 'Rule'}:** {item['triggered_rule']}"
            )
            lines.append(
                f"  - **{'读数' if is_zh else 'Metric'}:** `{item['current_value']}`"
            )
            lines.append(
                f"  - **{'建议动作' if is_zh else 'Recommended Action'}:** `{item['recommended_action']}`"
            )
        lines.append("")

    lines.append("## 双账本盯市摘要" if is_zh else "## Dual-Book MTM Summary")
    lines.append("")
    portfolios: list[dict[str, Any]] = packet["portfolios"]
    if portfolios:
        if is_zh:
            lines.append("| 组合 ID | 币种 | 净值 (NAV) | 现金占比 | 已实现盈亏 | 浮动盈亏 | 总回报 |")
        else:
            lines.append("| Book | CCY | NAV | Cash % | Realized P&L | Open Unrealized P&L | Total Return |")
        lines.append("|---|---|---:|---:|---:|---:|---:|")
        for p in portfolios:
            sym = currency_symbols.get(p["currency"], f"{p['currency']} ")
            lines.append(
                f"| `{p['id']}` | {p['currency']} | {sym}{p['nav']:,.2f} | "
                f"{p['cash_pct'] * 100:.1f}% | {_fmt_signed_ccy(p['realized_pnl'], sym)} | "
                f"{_fmt_signed_ccy(p['open_unrealized_pnl'], sym)} | "
                f"{p['total_return_pct'] * 100:+.2f}% |"
            )
    else:
        lines.append("_未配置运营账本。_" if is_zh else "_No operational portfolios configured._")
    lines.append("")

    lines.append("## 风险标记迁移 (S-Flag & Froth)" if is_zh else "## S-Flag & Froth Transitions")
    lines.append("")
    s_in = transitions["solvency_entered"]
    s_out = transitions["solvency_exited"]
    f_in = transitions["froth_entered"]
    f_out = transitions["froth_exited"]
    if not (s_in or s_out or f_in or f_out):
        lines.append(
            "- 无新增 S-Flag 偿债压力或 Froth 泡沫标记迁移。"
            if is_zh
            else "- None (no new S-Flag or Froth transitions)."
        )
    else:
        if transitions.get("previous_as_of_date") and transitions.get("as_of_date"):
            lines.append(
                f"_Window: {transitions['previous_as_of_date']} -> {transitions['as_of_date']}_"
            )
        for label, items in (
            ("S-Flag Entered", s_in),
            ("Froth Entered", f_in),
            ("S-Flag Exited", s_out),
            ("Froth Exited", f_out),
        ):
            if items:
                formatted = ", ".join(
                    f"`{it['ticker']}` ({'HELD' if it['held'] else it['leg']})"
                    for it in items
                )
                lines.append(f"- **{label}:** {formatted}")
    lines.append("")
    return "\n".join(lines)


def build_exception_packet(
    conn: Any,
    as_of: date,
    book_path: Path | None = None,
    lang: str = "en",
) -> tuple[dict[str, Any], str]:
    """Build deterministic AX JSON dict and UX Markdown exception brief.

    Strictly read-only on ``conn``: never writes or migrates DuckDB tables.
    """
    from arf.agent.cio_loop import evaluate_thesis_watchdog

    norm_lang = "zh" if str(lang).lower().startswith("zh") else "en"
    book = _safe_load_book(book_path)
    held_tickers = book_held_tickers(book)
    watch_tickers = book_watch_tickers(book)
    held_set = {t.strip().upper() for t in held_tickers}

    snap_df = _load_latest_snapshot_readonly(conn, as_of)
    all_book_tickers = sorted(held_set | {w.strip().upper() for w in watch_tickers})
    latest_prices = _load_latest_prices_readonly(
        conn, all_book_tickers, as_of, snap_df=snap_df
    )
    observed_fx = _load_latest_mtm_fx_readonly(conn, as_of)

    portfolios_out: list[dict[str, Any]] = []
    currency_symbols: dict[str, str] = {}
    held_veto_tickers: set[str] = set()
    portfolio_held_map: dict[str, set[str]] = {}

    if book is not None:
        for portfolio in book.portfolios:
            mtm = evaluate_portfolio_mtm(
                portfolio,
                snap_df,
                latest_prices=latest_prices,
                fx_rates=observed_fx or None,
                as_of=as_of,
            )
            summary = mtm["summary"]
            positions_df: pd.DataFrame = mtm["positions"]
            currency_symbols[summary["currency"]] = summary["currency_symbol"]
            p_tickers: set[str] = set()
            if not positions_df.empty:
                for _, pos in positions_df.iterrows():
                    tk = str(pos["ticker"]).strip().upper()
                    p_tickers.add(tk)
                    if _is_true(pos.get("froth_flag")) or _is_true(pos.get("solvency_stress_flag")):
                        held_veto_tickers.add(tk)
            portfolio_held_map[portfolio.id] = p_tickers
            portfolios_out.append({
                "id": summary["portfolio_id"],
                "name": summary["name"] if norm_lang == "zh" else summary["name_en"],
                "currency": summary["currency"],
                "nav": round(float(summary["nav"]), 2),
                "cash_pct": round(float(summary["cash_pct"]), 4),
                "realized_pnl": round(float(summary["realized_pnl"]), 2),
                "open_unrealized_pnl": round(float(summary["open_unrealized_pnl"]), 2),
                "total_return_pct": round(float(summary["total_return_pct"]), 4),
                "decision_required": False,  # updated after watchdog evaluation
            })

    # Overlay newer daily closes onto snapshot copy for live price-based watchdog rules
    watchdog_snap = snap_df.copy()
    if not watchdog_snap.empty and latest_prices and "ticker" in watchdog_snap.columns:
        for idx, row in watchdog_snap.iterrows():
            tk = str(row["ticker"]).strip().upper()
            if tk in latest_prices:
                watchdog_snap.at[idx, "price"] = latest_prices[tk][1]

    fc_df = _load_forecasts_readonly(conn, as_of)
    links_df = _load_links_readonly(conn)
    tech_df = _load_technicals_readonly(conn, as_of)

    raw_alerts = []
    if not watchdog_snap.empty:
        raw_alerts = evaluate_thesis_watchdog(
            conn,
            as_of=as_of,
            held_tickers=held_tickers if book is not None else None,
            snap_df=watchdog_snap,
            fc_df=fc_df,
            links_df=links_df,
            tech_df=tech_df,
            custom_kills=book_custom_kills(book),
            watch_tickers=watch_tickers if book is not None else None,
        )

    alert_items: list[dict[str, Any]] = []
    critical_tickers: set[str] = set(held_veto_tickers)
    for alert in raw_alerts:
        tk = alert.ticker.strip().upper()
        is_held = tk in held_set
        action_val = (
            alert.recommended_action.value
            if hasattr(alert.recommended_action, "value")
            else str(alert.recommended_action)
        )
        is_crit = alert.severity == "CRITICAL"
        if is_crit:
            critical_tickers.add(tk)
        alert_items.append({
            "ticker": tk,
            "name": alert.name or tk,
            "held": is_held,
            "severity": alert.severity,
            "alert_type": alert.alert_type,
            "triggered_rule": alert.triggered_rule,
            "current_value": alert.current_value,
            "recommended_action": action_val,
            "decision_required": is_crit,
        })

    for p_entry in portfolios_out:
        p_held = portfolio_held_map.get(p_entry["id"], set())
        p_entry["decision_required"] = bool(p_held & critical_tickers)

    transitions = _compute_flag_transitions_readonly(conn, as_of, held_set)
    for t_item in transitions["solvency_entered"] + transitions["froth_entered"]:
        if t_item["held"]:
            critical_tickers.add(t_item["ticker"].strip().upper())

    critical_count = sum(1 for a in alert_items if a["severity"] == "CRITICAL")
    warning_count = sum(1 for a in alert_items if a["severity"] == "WARNING")

    has_critical = critical_count > 0 or bool(critical_tickers)
    has_attention = (
        bool(alert_items)
        or bool(transitions["solvency_entered"])
        or bool(transitions["froth_entered"])
    )

    if has_critical:
        status = "CRITICAL_BREACH"
        decision_required = True
    elif has_attention:
        status = "ATTENTION_REQUIRED"
        decision_required = False
    else:
        status = "ALL_CLEAR"
        decision_required = False

    packet: dict[str, Any] = {
        "as_of_date": as_of.isoformat(),
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": status,
        "decision_required": decision_required,
        "portfolios": portfolios_out,
        "watchdog_alerts": {
            "count": len(alert_items),
            "critical_count": critical_count,
            "warning_count": warning_count,
            "items": alert_items,
        },
        "flag_transitions": transitions,
    }
    markdown_brief = _render_exception_markdown(packet, currency_symbols, lang=norm_lang)
    return packet, markdown_brief


def emit_exception_packet(
    conn: Any,
    as_of: date,
    data_dir: Path = Path("data"),
    book_path: Path | None = None,
    upload_gcs: bool = False,
    lang: str = "en",
) -> dict[str, str]:
    """Build and write local + optional GCS exception packet files.

    Writes ``latest_brief.{json,md}`` and ``brief_<as_of>.{json,md}`` under
    ``data_dir / "packets"``, and when ``upload_gcs=True`` uploads all four
    objects to ``packets/*`` in GCS with ``cache_control="no-store"``.
    """
    packet, markdown_brief = build_exception_packet(
        conn, as_of=as_of, book_path=book_path, lang=lang
    )
    packets_dir = data_dir / "packets"
    packets_dir.mkdir(parents=True, exist_ok=True)

    json_text = json.dumps(packet, ensure_ascii=False, indent=2) + "\n"
    json_bytes = json_text.encode("utf-8")
    md_bytes = markdown_brief.encode("utf-8")

    latest_json = packets_dir / "latest_brief.json"
    latest_md = packets_dir / "latest_brief.md"
    dated_json = packets_dir / f"brief_{as_of.isoformat()}.json"
    dated_md = packets_dir / f"brief_{as_of.isoformat()}.md"

    latest_json.write_bytes(json_bytes)
    latest_md.write_bytes(md_bytes)
    dated_json.write_bytes(json_bytes)
    dated_md.write_bytes(md_bytes)

    if upload_gcs:
        for obj_name, payload, ctype in (
            ("packets/latest_brief.json", json_bytes, "application/json; charset=utf-8"),
            ("packets/latest_brief.md", md_bytes, "text/markdown; charset=utf-8"),
            (
                f"packets/brief_{as_of.isoformat()}.json",
                json_bytes,
                "application/json; charset=utf-8",
            ),
            (
                f"packets/brief_{as_of.isoformat()}.md",
                md_bytes,
                "text/markdown; charset=utf-8",
            ),
        ):
            storage.upload_bytes(
                obj_name,
                payload,
                content_type=ctype,
                cache_control="no-store",
            )

    return {
        "status": str(packet["status"]),
        "latest_json": str(latest_json),
        "latest_md": str(latest_md),
        "dated_json": str(dated_json),
        "dated_md": str(dated_md),
    }
