"""Deterministic 5-Stage WriteGate CLI for config/cio_book.yaml (arf-book).

Stages:
1. Read-Only Status (`arf-book status`): Evaluates MTM & 5-layer/sub-factor policy.
2. Zero-LLM Trade Planning (`arf-book plan`): Computes deterministic SELL->BUY
   accounting, capital conservation proof, and optimistic base_book_sha256 lock.
3. Risk & Policy Gate Scan (inside `plan`): Evaluates G1-G4 / Froth / S-Flag
   gates on BUY tickers and 5-layer / sub-factor concentration on post-trade book.
4. Human Review Artifact (inside `plan`): Emits `.plan.json` + `.plan.md` Diff
   without mutating `config/cio_book.yaml`.
5. Atomic Optimistic-Locked Commit (`arf-book apply`): Verifies `base_book_sha256`,
   blocks hard vetoes (exit code 2) unless `--override-veto-reason` is supplied,
   validates `CIOBook` schema + round-trip integrity, writes atomically, and
   optionally publishes to GCS.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import duckdb
import pandas as pd
import yaml
from pydantic import ValidationError

from arf import storage
from arf.agent.cio_loop import evaluate_cio_gates
from arf.agent.schemas import GateVerdict
from arf.cio_book import (
    DEFAULT_CIO_BOOK_GCS_OBJECT,
    DEFAULT_CIO_BOOK_PATH,
    BookHolding,
    BookTrade,
    CIOBook,
    PortfolioBook,
    _fx_multiplier,
    _infer_currency,
    evaluate_portfolio_mtm,
    evaluate_portfolio_policy,
    extract_snapshot_fx_rates,
    get_portfolio,
    load_cio_book,
    reset_cio_book_cache,
)
from arf.forecast import _num

DEFAULT_GCS_BUCKET = "arf-data-ai-rf"

HARD_VETO_VERDICTS: frozenset[str] = frozenset({
    GateVerdict.BLOCKED_FROTH.value,
    GateVerdict.BLOCKED_SOLVENCY.value,
    GateVerdict.BLOCKED_INSUFFICIENT_CRITERIA.value,
})


@dataclass(frozen=True)
class TradeSpec:
    """Parsed CLI trade instruction before price/FX resolution."""

    action: Literal["BUY", "SELL"]
    ticker: str
    shares: float
    price: float | None = None
    fx_rate: float | None = None


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _extract_yaml_preamble(text: str) -> str:
    """Return leading comment/blank header lines before the first YAML key."""
    preamble: list[str] = []
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            preamble.append(line)
        else:
            break
    if not any(line.lstrip().startswith("#") for line in preamble):
        return ""
    return "".join(preamble)


def _resolve_book_arg(book_arg: Path | None) -> Path:
    if book_arg is not None:
        return book_arg
    cwd_candidate = Path("config/cio_book.yaml")
    if cwd_candidate.exists():
        return cwd_candidate
    return DEFAULT_CIO_BOOK_PATH


def _parse_positive_float(raw: str, label: str, spec: str) -> float:
    try:
        val = float(raw)
    except ValueError as exc:
        raise ValueError(
            f"Invalid {label} {raw!r} in trade spec {spec!r}; expected a positive number."
        ) from exc
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(
            f"Invalid {label} {raw!r} in trade spec {spec!r}; must be finite and > 0."
        )
    return val


def parse_trade_spec(spec: str) -> TradeSpec:
    """Parse `<ACTION>:<TICKER>:<SHARES>[@<PRICE>][:<FX_RATE>]`."""
    text = spec.strip()
    parts = text.split(":")
    if len(parts) not in (3, 4):
        raise ValueError(
            f"Malformed --trade spec {spec!r}. Expected "
            "<ACTION>:<TICKER>:<SHARES>[@<PRICE>][:<FX_RATE>] "
            "(e.g. SELL:688008.SH:80 or BUY:688825.SH:300@36.44)."
        )

    raw_action, raw_ticker, raw_qty_price = parts[0], parts[1], parts[2]
    raw_fx = parts[3] if len(parts) == 4 else None

    action = raw_action.strip().upper()
    if action not in ("BUY", "SELL"):
        raise ValueError(
            f"Invalid trade action {raw_action!r} in {spec!r}; expected BUY or SELL."
        )
    ticker = raw_ticker.strip().upper()
    if not ticker:
        raise ValueError(f"Missing ticker in trade spec {spec!r}.")

    if "@" in raw_qty_price:
        shares_str, price_str = raw_qty_price.split("@", 1)
        shares = _parse_positive_float(shares_str.strip(), "shares", spec)
        price = _parse_positive_float(price_str.strip(), "price", spec)
    else:
        shares = _parse_positive_float(raw_qty_price.strip(), "shares", spec)
        price = None

    fx_rate = (
        _parse_positive_float(raw_fx.strip(), "fx_rate", spec)
        if raw_fx is not None and raw_fx.strip()
        else None
    )
    if raw_fx is not None and not raw_fx.strip():
        raise ValueError(f"Empty trailing FX rate in trade spec {spec!r}.")

    return TradeSpec(
        action=action,  # type: ignore[arg-type]
        ticker=ticker,
        shares=shares,
        price=price,
        fx_rate=fx_rate,
    )


def _parse_fx_overrides(fx_args: list[str]) -> dict[str, float]:
    """Parse `--fx TICKER=RATE` or `--fx CCY=RATE` overrides."""
    overrides: dict[str, float] = {}
    for item in fx_args:
        sep = "=" if "=" in item else (":" if ":" in item else None)
        if sep is None:
            raise ValueError(
                f"Malformed --fx override {item!r}; expected TICKER=RATE or CCY=RATE (e.g. 0700.HK=0.86)."
            )
        key_raw, val_raw = item.split(sep, 1)
        key = key_raw.strip().upper()
        if not key:
            raise ValueError(f"Missing ticker/currency key in --fx {item!r}.")
        rate = _parse_positive_float(val_raw.strip(), "fx_rate", item)
        overrides[key] = rate
    return overrides


def _open_readonly_db(db_path: Path) -> duckdb.DuckDBPyConnection | None:
    if not db_path.exists():
        return None
    return duckdb.connect(str(db_path), read_only=True)


def _resolve_db_as_of(
    conn: duckdb.DuckDBPyConnection | None,
    explicit_as_of: str | None,
) -> date | None:
    if explicit_as_of:
        return date.fromisoformat(explicit_as_of)
    if conn is None:
        return None
    for sql in (
        "SELECT MAX(as_of_date) FROM snapshots",
        "SELECT MAX(date) FROM daily_prices",
    ):
        try:
            row = conn.execute(sql).fetchone()
            if row and row[0] is not None:
                val = row[0]
                return val.date() if isinstance(val, pd.Timestamp) else val
        except duckdb.Error:
            continue
    return None


def _load_snapshot_as_of(
    conn: duckdb.DuckDBPyConnection | None,
    as_of: date | None,
) -> pd.DataFrame:
    if conn is None:
        return pd.DataFrame()
    try:
        if as_of is not None:
            df = conn.execute(
                """
                SELECT * FROM snapshots
                WHERE as_of_date = (
                    SELECT MAX(as_of_date) FROM snapshots WHERE as_of_date <= ?
                )
                """,
                [as_of],
            ).fetchdf()
            if not df.empty:
                return df
            return (
                conn.execute(
                    "SELECT * FROM snapshots WHERE as_of_date <= ? ORDER BY as_of_date DESC",
                    [as_of],
                )
                .fetchdf()
                .drop_duplicates("ticker")
            )
        return conn.execute(
            "SELECT * FROM snapshots WHERE as_of_date = (SELECT MAX(as_of_date) FROM snapshots)"
        ).fetchdf()
    except duckdb.Error:
        return pd.DataFrame()


def _load_latest_prices_as_of(
    conn: duckdb.DuckDBPyConnection | None,
    tickers: list[str],
    as_of: date | None,
    snapshot_df: pd.DataFrame,
) -> dict[str, tuple[date, float]]:
    """Return latest verified close <= as_of per ticker without overriding newer snapshot dates."""
    if conn is None or not tickers:
        return {}
    clean_tickers = sorted({t.strip().upper() for t in tickers if t.strip()})
    if not clean_tickers:
        return {}

    snap_dates: dict[str, date] = {}
    if not snapshot_df.empty and "ticker" in snapshot_df.columns and "as_of_date" in snapshot_df.columns:
        for _, r in snapshot_df.iterrows():
            tk = str(r.get("ticker") or "").strip().upper()
            ad = r.get("as_of_date")
            if tk and ad is not None and pd.notna(ad):
                snap_dates[tk] = ad.date() if isinstance(ad, pd.Timestamp) else ad

    placeholders = ", ".join("?" for _ in clean_tickers)
    params: list[object] = list(clean_tickers)
    date_clause = ""
    if as_of is not None:
        date_clause = "AND date <= ?"
        params.append(as_of)

    try:
        df = conn.execute(
            f"""
            WITH ranked AS (
                SELECT UPPER(ticker) AS tk, date, close,
                       ROW_NUMBER() OVER (PARTITION BY UPPER(ticker) ORDER BY date DESC) AS rk
                FROM daily_prices
                WHERE UPPER(ticker) IN ({placeholders})
                  AND close IS NOT NULL AND close > 0
                  {date_clause}
            )
            SELECT tk, date, close FROM ranked WHERE rk = 1
            """,
            params,
        ).fetchdf()
    except duckdb.Error:
        return {}

    out: dict[str, tuple[date, float]] = {}
    for _, row in df.iterrows():
        tk = str(row["tk"]).strip().upper()
        raw_d = row["date"]
        d_val = raw_d.date() if isinstance(raw_d, pd.Timestamp) else raw_d
        snap_d = snap_dates.get(tk)
        if snap_d is not None and d_val < snap_d:
            continue
        out[tk] = (d_val, float(row["close"]))
    return out


def _coerce_date(value: object) -> date | None:
    if value is None or pd.isna(value):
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


def _lookup_verified_price(
    conn: duckdb.DuckDBPyConnection | None,
    ticker: str,
    as_of: date,
) -> tuple[float, str]:
    """Look up latest verified close <= as_of in `daily_prices` or `snapshots.price`.

    Prefers `daily_prices` only when its bar date is at least as fresh as the
    latest `snapshots` row `<= as_of` (matching `_load_latest_prices_as_of`).
    """
    if conn is not None:
        daily_hit: tuple[float, date] | None = None
        snap_hit: tuple[float, date] | None = None

        try:
            row = conn.execute(
                """
                SELECT close, date FROM daily_prices
                WHERE UPPER(ticker) = ? AND date <= ? AND close IS NOT NULL AND close > 0
                ORDER BY date DESC LIMIT 1
                """,
                [ticker, as_of],
            ).fetchone()
            if row and row[0] is not None and float(row[0]) > 0:
                daily_dt = _coerce_date(row[1])
                if daily_dt is not None:
                    daily_hit = (float(row[0]), daily_dt)
        except duckdb.Error:
            pass

        try:
            row = conn.execute(
                """
                SELECT price, as_of_date FROM snapshots
                WHERE UPPER(ticker) = ? AND as_of_date <= ? AND price IS NOT NULL AND price > 0
                ORDER BY as_of_date DESC LIMIT 1
                """,
                [ticker, as_of],
            ).fetchone()
            if row and row[0] is not None and float(row[0]) > 0:
                snap_dt = _coerce_date(row[1])
                if snap_dt is not None:
                    snap_hit = (float(row[0]), snap_dt)
        except duckdb.Error:
            pass

        if daily_hit is not None and (snap_hit is None or daily_hit[1] >= snap_hit[1]):
            return daily_hit[0], f"daily_prices({daily_hit[1].isoformat()})"
        if snap_hit is not None:
            return snap_hit[0], f"snapshots({snap_hit[1].isoformat()})"

    raise ValueError(
        f"No verified close price <= {as_of.isoformat()} found for {ticker} in daily_prices or snapshots. "
        f"Sync arf.db first or pass an explicit execution price via {ticker}:<SHARES>@<PRICE>."
    )


def _lookup_customer_implied_growths(
    conn: duckdb.DuckDBPyConnection | None,
    supplier_ticker: str,
    snap_by_ticker: dict[str, dict[str, Any]],
) -> list[float]:
    if conn is None:
        return []
    try:
        links = conn.execute(
            "SELECT customer_ticker FROM supply_chain_links WHERE UPPER(supplier_ticker) = ?",
            [supplier_ticker],
        ).fetchall()
    except duckdb.Error:
        return []

    growths: list[float] = []
    for (cust_raw,) in links:
        cust = str(cust_raw or "").strip().upper()
        cg = _num(snap_by_ticker.get(cust, {}).get("implied_growth"))
        if cg is not None and math.isfinite(cg):
            growths.append(cg)
    return growths


def _clean_shares(val: float) -> int | float:
    rounded_int = round(val)
    if abs(val - rounded_int) < 1e-9:
        return int(rounded_int)
    return round(val, 6)


def _reconcile_portfolio_rounding(portfolio: PortfolioBook) -> None:
    """Guarantee exact capital conservation & SELL realized_pnl reconciliation."""
    base_ccy = portfolio.currency.strip().upper()
    logged_realized = round(
        sum(
            float(t.realized_pnl)
            for t in portfolio.trade_log
            if t.action == "SELL" and t.realized_pnl is not None
        ),
        2,
    )
    portfolio.realized_pnl = 0.0 if logged_realized == 0.0 else logged_realized

    total_cost_base = 0.0
    for h in portfolio.holdings:
        h_ccy = _infer_currency(h.ticker, h.currency)
        entry_fx = 1.0 if h_ccy == base_ccy else float(h.cost_fx_rate or 1.0)
        total_cost_base += float(h.shares or 0.0) * float(h.cost_basis or 0.0) * entry_fx

    expected_capital = float(portfolio.initial_capital) + float(portfolio.realized_pnl)
    expected_cash = round(expected_capital - total_cost_base, 2)
    if abs(expected_cash - float(portfolio.cash_reserve)) <= 0.05:
        portfolio.cash_reserve = max(0.0, expected_cash)


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)


def _json_safe_summary(summary: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in summary.items():
        if isinstance(v, pd.Timestamp):
            out[k] = v.date().isoformat()
        elif isinstance(v, date):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


def _json_safe_positions(positions_df: pd.DataFrame) -> list[dict[str, Any]]:
    if positions_df is None or positions_df.empty:
        return []
    rows: list[dict[str, Any]] = []
    for _, series in positions_df.iterrows():
        item: dict[str, Any] = {}
        for k, v in series.to_dict().items():
            if v is None or (not isinstance(v, (str, bool)) and pd.isna(v)):
                item[k] = None
            elif isinstance(v, pd.Timestamp):
                item[k] = v.date().isoformat()
            elif isinstance(v, date):
                item[k] = v.isoformat()
            else:
                item[k] = v
        rows.append(item)
    return rows


# ── Subcommand 1: status ──────────────────────────────────────────────────────


def _format_status_table(payload: dict[str, Any]) -> str:
    lines = [
        f"CIO Book: {payload['book_path']} (sha256: {payload['book_sha256'][:12]}…)",
        f"As-Of Date: {payload['as_of_date'] or 'cost-basis (no snapshot)'}",
        "",
    ]
    for p in payload["portfolios"]:
        s = p["summary"]
        pol = p["policy"]
        sym = s["currency_symbol"]
        lines.extend([
            f"=== {s['portfolio_id']} — {s['name_en']} ({s['currency']}) ===",
            (
                f"  NAV: {sym}{s['nav']:,.2f} | Cash: {sym}{s['cash_reserve']:,.2f} ({s['cash_pct']:.1%}) | "
                f"Invested: {s['invested_pct']:.1%} | Return: {s['total_return_pct']:+.2%}"
            ),
            (
                f"  Realized P&L: {sym}{s['realized_pnl']:+,.2f} | "
                f"Open Unrealized P&L: {sym}{s['open_unrealized_pnl']:+,.2f} | "
                f"Total P&L: {sym}{s['total_pnl']:+,.2f}"
            ),
            (
                f"  Policy: L1-L3={pol['l1_l3_weight']:.1%} | L4-L5={pol['l4_l5_weight']:.1%} | "
                f"MaxSingle={pol['max_single_ticker'] or '—'} ({pol['max_single_weight']:.1%}) | "
                f"MaxCluster={pol['max_cluster_name'] or '—'} ({pol['max_cluster_weight']:.1%})"
            ),
        ])
        if p["positions"]:
            lines.append("  Holdings:")
            for pos in p["positions"]:
                arf_str = f"{pos['arf']:.1f}" if pos.get("arf") is not None else "—"
                dec_str = f"D{pos['decile']}" if pos.get("decile") is not None else "—"
                flags = ("★FROTH " if pos.get("froth_flag") else "") + (
                    "⚠S-FLAG" if pos.get("solvency_stress_flag") else ""
                )
                lines.append(
                    f"    {pos['ticker']:<10} {pos['layer']:<3} sh={pos['shares']:g} "
                    f"cost={pos['cost_basis']:,.2f} px={pos['live_price']:,.2f} "
                    f"wt={pos['weight_pct']:.1%} ret={pos['return_pct']:+.2%} "
                    f"ARF={arf_str} ({dec_str}) {flags}".rstrip()
                )
        for veto in pol["vetoes"]:
            lines.append(f"  [VETO] {veto['message']}")
        for warn in pol["warnings"]:
            lines.append(f"  [WARN] {warn['message']}")
        lines.append("")
    return "\n".join(lines).rstrip()


def cmd_status(args: argparse.Namespace) -> int:
    book_path = _resolve_book_arg(args.book)
    if not book_path.exists():
        print(
            f"error: CIO book not found at {book_path}. Pass --book <path/to/cio_book.yaml>.",
            file=sys.stderr,
        )
        return 1

    try:
        book = load_cio_book(book_path)
    except (ValidationError, ValueError, yaml.YAMLError) as exc:
        print(f"error: invalid CIO book {book_path}: {exc}", file=sys.stderr)
        return 1
    if book is None:
        print(f"error: unable to load CIO book {book_path}.", file=sys.stderr)
        return 1

    if args.portfolio:
        target = get_portfolio(book, args.portfolio)
        if target is None:
            avail = ", ".join(p.id for p in book.portfolios) or "(none)"
            print(
                f"error: portfolio {args.portfolio!r} not found in {book_path}. "
                f"Available portfolios: {avail}",
                file=sys.stderr,
            )
            return 1
        portfolios = [target]
    else:
        portfolios = list(book.portfolios)

    conn = _open_readonly_db(args.db)
    try:
        resolved_as_of = _resolve_db_as_of(conn, args.as_of)
        snapshot_df = _load_snapshot_as_of(conn, resolved_as_of)
        all_tickers = [
            h.ticker
            for p in portfolios
            for h in p.holdings
        ] + [
            t.ticker
            for p in portfolios
            for t in p.trade_log
        ]
        latest_prices = _load_latest_prices_as_of(conn, all_tickers, resolved_as_of, snapshot_df)
    finally:
        if conn is not None:
            conn.close()

    portfolio_entries: list[dict[str, Any]] = []
    for portfolio in portfolios:
        mtm = evaluate_portfolio_mtm(
            portfolio,
            snapshot_df,
            latest_prices=latest_prices,
            as_of=resolved_as_of,
        )
        policy = evaluate_portfolio_policy(mtm["positions"])
        portfolio_entries.append({
            "summary": _json_safe_summary(mtm["summary"]),
            "positions": _json_safe_positions(mtm["positions"]),
            "policy": policy,
            "trade_count": len(mtm["trade_log"]),
        })

    payload = {
        "book_path": str(book_path),
        "book_sha256": _sha256_file(book_path),
        "as_of_date": resolved_as_of.isoformat() if resolved_as_of else None,
        "portfolios": portfolio_entries,
    }
    if args.format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_format_status_table(payload))
    return 0


# ── Subcommand 2: plan ────────────────────────────────────────────────────────


def _render_plan_markdown(plan: dict[str, Any]) -> str:
    pre_s = plan["pre_summary"]
    post_s = plan["post_summary"]
    sym = post_s["currency_symbol"]
    base_ccy = post_s["currency"]
    pol = plan["policy_check"]
    pre_pol = plan["pre_policy_check"]

    lines = [
        f"# WriteGate Rotation Plan — `{plan['portfolio_id']}` ({plan['as_of_date']})",
        "",
    ]

    if plan["has_hard_veto"]:
        veto_items = [
            c for c in plan["buy_gate_checks"] if c["gate_verdict"] in HARD_VETO_VERDICTS
        ]
        lines.extend([
            "> [!CAUTION]",
            "> **HARD VETO ACTIVE** — One or more `BUY` trades hit a mandatory outside-model circuit breaker. "
            "`arf-book apply` will block with exit code `2` unless `--override-veto-reason` is supplied.",
            *(
                f"> - **{item['ticker']}**: `{item['gate_verdict']}` — {item['gate_details']}"
                for item in veto_items
            ),
            "",
        ])
    elif pol["vetoes"] or pol["warnings"] or any(
        c["gate_verdict"] not in ("PASSED", "SKIPPED_NO_DB") for c in plan["buy_gate_checks"]
    ):
        lines.extend([
            "> [!WARNING]",
            "> **POLICY ADVISORY** — Zero hard `BUY` vetoes, but portfolio concentration or hurdle advisories require IC review.",
            "",
        ])
    else:
        lines.extend([
            "> [!NOTE]",
            "> **ALL GATES CLEAR** — Zero hard vetoes and all 5-layer & sub-factor concentration checks passed.",
            "",
        ])

    lines.extend([
        f"- **Base Book SHA-256:** `{plan['base_book_sha256']}`",
        f"- **Portfolio:** {post_s['name_en']} (`{plan['portfolio_id']}`, base `{base_ccy}`)",
        f"- **Execution As-Of Date:** `{plan['as_of_date']}`",
        f"- **Staged At:** `{plan['staged_at']}`",
        "",
        "## 1. Staged Trades (SELL Executed Before BUY)",
        "",
        f"| # | Action | Ticker | Shares | Price | Ccy | FX -> {base_ccy} | Gross ({base_ccy}) | Realized P&L ({base_ccy}) | Price Source | Gate Verdict |",
        "| ---: | :---: | :--- | ---: | ---: | :---: | ---: | ---: | ---: | :--- | :--- |",
    ])

    gate_by_ticker = {c["ticker"]: c for c in plan["buy_gate_checks"]}
    for idx, t in enumerate(plan["trades"], start=1):
        pnl_cell = (
            f"{sym}{t['realized_pnl']:+,.2f}"
            if t.get("realized_pnl") is not None
            else "—"
        )
        gate_cell = (
            f"`{gate_by_ticker[t['ticker']]['gate_verdict']}`"
            if t["action"] == "BUY" and t["ticker"] in gate_by_ticker
            else "—"
        )
        lines.append(
            f"| {idx} | **{t['action']}** | `{t['ticker']}` | {t['shares']:g} | "
            f"{t['price']:,.4f} | {t['currency']} | {t['fx_rate']:.5f} | "
            f"{sym}{t['gross_base']:,.2f} | {pnl_cell} | {t['price_source']} | {gate_cell} |"
        )

    lines.extend([
        "",
        "## 2. Before -> After Holdings Diff",
        "",
        "| Ticker | Layer | Before Shares | After Shares | Δ Shares | Before Weight | After Weight | After Cost Basis |",
        "| :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])

    pre_pos_map = {r["ticker"]: r for r in plan["pre_positions"]}
    post_pos_map = {r["ticker"]: r for r in plan["post_positions"]}
    all_tickers = list(dict.fromkeys([*pre_pos_map.keys(), *post_pos_map.keys()]))
    for tk in all_tickers:
        b_row = pre_pos_map.get(tk)
        a_row = post_pos_map.get(tk)
        layer = (a_row or b_row or {}).get("layer", "—")
        b_sh = float(b_row["shares"]) if b_row else 0.0
        a_sh = float(a_row["shares"]) if a_row else 0.0
        d_sh = a_sh - b_sh
        b_wt = f"{float(b_row['weight_pct']):.1%}" if b_row else "0.0%"
        a_wt = f"{float(a_row['weight_pct']):.1%}" if a_row else "0.0%"
        a_cb = f"{float(a_row['cost_basis']):,.4f} {a_row['currency']}" if a_row else "*(exited)*"
        d_str = f"{d_sh:+g}" if abs(d_sh) > 1e-9 else "0"
        lines.append(
            f"| `{tk}` | {layer} | {b_sh:g} | {a_sh:g} | **{d_str}** | {b_wt} | {a_wt} | {a_cb} |"
        )

    pre_expected = pre_s["initial_capital"] + pre_s["realized_pnl"]
    pre_actual = pre_s["cost_invested"] + pre_s["cash_reserve"]
    post_expected = post_s["initial_capital"] + post_s["realized_pnl"]
    post_actual = post_s["cost_invested"] + post_s["cash_reserve"]

    lines.extend([
        "",
        "## 3. Zero-LLM Capital Conservation Proof",
        "",
        f"| Ledger Metric ({base_ccy}) | Before | After | Delta |",
        "| :--- | ---: | ---: | ---: |",
        f"| Initial Capital | {sym}{pre_s['initial_capital']:,.2f} | {sym}{post_s['initial_capital']:,.2f} | {sym}0.00 |",
        f"| Cumulative Realized P&L | {sym}{pre_s['realized_pnl']:+,.2f} | {sym}{post_s['realized_pnl']:+,.2f} | {sym}{post_s['realized_pnl'] - pre_s['realized_pnl']:+,.2f} |",
        f"| **Expected Capital (`Initial + Realized`)** | **{sym}{pre_expected:,.2f}** | **{sym}{post_expected:,.2f}** | **{sym}{post_expected - pre_expected:+,.2f}** |",
        f"| Cost Invested | {sym}{pre_s['cost_invested']:,.2f} | {sym}{post_s['cost_invested']:,.2f} | {sym}{post_s['cost_invested'] - pre_s['cost_invested']:+,.2f} |",
        f"| Cash Reserve | {sym}{pre_s['cash_reserve']:,.2f} | {sym}{post_s['cash_reserve']:,.2f} | {sym}{post_s['cash_reserve'] - pre_s['cash_reserve']:+,.2f} |",
        f"| **Actual Capital (`Cost + Cash`)** | **{sym}{pre_actual:,.2f}** | **{sym}{post_actual:,.2f}** | **{sym}{post_actual - pre_actual:+,.2f}** |",
        f"| Conservation Residual | {sym}{pre_actual - pre_expected:+.2f} | {sym}{post_actual - post_expected:+.2f} | — |",
        f"| Operational NAV | {sym}{pre_s['nav']:,.2f} | {sym}{post_s['nav']:,.2f} | {sym}{post_s['nav'] - pre_s['nav']:+,.2f} |",
        "",
        "## 4. 5-Layer & Sub-Factor Concentration Policy Check",
        "",
        "| Policy Dimension | Target / Limit | Before | After |",
        "| :--- | :---: | ---: | ---: |",
        f"| L1–L3 Physical Chokepoints | 60.0% – 75.0% | {pre_pol['l1_l3_weight']:.1%} | {pol['l1_l3_weight']:.1%} |",
        f"| L4–L5 Platforms & Apps | ≤ 30.0% | {pre_pol['l4_l5_weight']:.1%} | {pol['l4_l5_weight']:.1%} |",
        f"| Largest Single Position | ≤ 30.0% | {pre_pol['max_single_ticker'] or '—'} ({pre_pol['max_single_weight']:.1%}) | {pol['max_single_ticker'] or '—'} ({pol['max_single_weight']:.1%}) |",
        f"| Largest Sub-Factor Cluster | ≤ 30.0% | {pre_pol['max_cluster_name'] or '—'} ({pre_pol['max_cluster_weight']:.1%}) | {pol['max_cluster_name'] or '—'} ({pol['max_cluster_weight']:.1%}) |",
        "",
    ])

    if plan["buy_gate_checks"]:
        lines.append("### BUY Candidate G1–G4 / Froth / S-Flag Gate Checks")
        lines.append("")
        for c in plan["buy_gate_checks"]:
            lines.append(f"- **`{c['ticker']}`**: `{c['gate_verdict']}` — {c['gate_details']}")
        lines.append("")

    if pol["vetoes"] or pol["warnings"]:
        lines.append("### Post-Trade Policy Advisories & Held Vetoes")
        lines.append("")
        for v in pol["vetoes"]:
            lines.append(f"- 🔴 **VETO (`{v['code']}`)**: {v['message']}")
        for w in pol["warnings"]:
            lines.append(f"- 🟡 **WARNING (`{w['code']}`)**: {w['message']}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def cmd_plan(args: argparse.Namespace) -> int:
    book_path = _resolve_book_arg(args.book)
    if not book_path.exists():
        print(
            f"error: CIO book not found at {book_path}. Pass --book <path/to/cio_book.yaml>.",
            file=sys.stderr,
        )
        return 1

    base_book_sha256 = _sha256_file(book_path)
    try:
        book = load_cio_book(book_path)
    except (ValidationError, ValueError, yaml.YAMLError) as exc:
        print(f"error: invalid CIO book {book_path}: {exc}", file=sys.stderr)
        return 1
    if book is None:
        print(f"error: unable to load CIO book {book_path}.", file=sys.stderr)
        return 1

    try:
        specs = [parse_trade_spec(raw) for raw in args.trade]
        fx_overrides = _parse_fx_overrides(args.fx)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    proposed_book = book.model_copy(deep=True)
    portfolio = get_portfolio(proposed_book, args.portfolio)
    if portfolio is None:
        avail = ", ".join(p.id for p in book.portfolios) or "(none)"
        print(
            f"error: portfolio {args.portfolio!r} not found in {book_path}. "
            f"Available portfolios: {avail}",
            file=sys.stderr,
        )
        return 1

    conn = _open_readonly_db(args.db)
    has_db = conn is not None
    try:
        resolved_as_of = _resolve_db_as_of(conn, args.as_of) or date.today()
        if resolved_as_of < portfolio.inception_date:
            print(
                f"error: trade as-of date {resolved_as_of.isoformat()} cannot precede "
                f"portfolio inception_date ({portfolio.inception_date.isoformat()}).",
                file=sys.stderr,
            )
            return 1
        if portfolio.trade_log:
            latest_logged = max(t.trade_date for t in portfolio.trade_log)
            if resolved_as_of < latest_logged:
                print(
                    f"error: trade as-of date {resolved_as_of.isoformat()} precedes latest "
                    f"recorded trade_date ({latest_logged.isoformat()}) in {portfolio.id!r}. "
                    f"Pass --as-of >= {latest_logged.isoformat()}.",
                    file=sys.stderr,
                )
                return 1

        snapshot_df = _load_snapshot_as_of(conn, resolved_as_of)
        snap_by_ticker: dict[str, dict[str, Any]] = {}
        if not snapshot_df.empty and "ticker" in snapshot_df.columns:
            for _, r in snapshot_df.iterrows():
                rd = r.to_dict()
                tk = str(rd.get("ticker") or "").strip().upper()
                if tk:
                    snap_by_ticker[tk] = rd

        relevant_tickers = (
            [h.ticker for h in portfolio.holdings]
            + [t.ticker for t in portfolio.trade_log]
            + [s.ticker for s in specs]
        )
        latest_prices = _load_latest_prices_as_of(
            conn, relevant_tickers, resolved_as_of, snapshot_df
        )

        # Evaluate pre-trade MTM & policy before mutating proposed_book
        pre_portfolio = get_portfolio(book, args.portfolio)
        assert pre_portfolio is not None
        pre_mtm = evaluate_portfolio_mtm(
            pre_portfolio,
            snapshot_df,
            latest_prices=latest_prices,
            as_of=resolved_as_of,
        )
        pre_policy = evaluate_portfolio_policy(pre_mtm["positions"])

        # Process SELL trades strictly BEFORE BUY trades so proceeds fund purchases
        ordered_specs = [s for s in specs if s.action == "SELL"] + [
            s for s in specs if s.action == "BUY"
        ]
        fx_rates = extract_snapshot_fx_rates(snapshot_df)
        base_ccy = portfolio.currency.strip().upper()
        holdings_by_ticker: dict[str, BookHolding] = {
            h.ticker.strip().upper(): h for h in portfolio.holdings
        }
        holdings_order: list[str] = [h.ticker.strip().upper() for h in portfolio.holdings]

        cash = float(portfolio.cash_reserve)
        realized_total = float(portfolio.realized_pnl)
        rationale_text = (args.rationale or "").strip()

        executed_records: list[dict[str, Any]] = []
        post_latest_prices = dict(latest_prices)

        for spec in ordered_specs:
            tk = spec.ticker
            existing_holding = holdings_by_ticker.get(tk)
            s_row = snap_by_ticker.get(tk, {})
            snap_ccy = (
                str(s_row["currency"]).strip().upper()
                if pd.notna(s_row.get("currency")) and str(s_row.get("currency")).strip()
                else None
            )

            if spec.price is not None:
                exec_price = spec.price
                price_source = "explicit(@PRICE)"
            else:
                try:
                    exec_price, price_source = _lookup_verified_price(conn, tk, resolved_as_of)
                except ValueError as exc:
                    print(f"error: {exc}", file=sys.stderr)
                    return 1

            if existing_holding is not None:
                trade_ccy = _infer_currency(tk, existing_holding.currency)
            else:
                trade_ccy = _infer_currency(tk, snap_ccy)

            explicit_fx = (
                spec.fx_rate
                or fx_overrides.get(tk)
                or fx_overrides.get(trade_ccy)
            )
            if trade_ccy == base_ccy:
                if explicit_fx is not None and abs(explicit_fx - 1.0) > 1e-6:
                    print(
                        f"error: same-currency trade {tk} ({trade_ccy}->{base_ccy}) must have fx_rate=1.0 "
                        f"(got {explicit_fx}).",
                        file=sys.stderr,
                    )
                    return 1
                trade_fx = 1.0
            else:
                trade_fx = (
                    float(explicit_fx)
                    if explicit_fx is not None
                    else _fx_multiplier(trade_ccy, base_ccy, fx_rates)
                )

            post_latest_prices[tk] = (resolved_as_of, exec_price)

            if spec.action == "SELL":
                if existing_holding is None:
                    print(
                        f"error: cannot SELL {tk}: ticker is not held in portfolio {portfolio.id!r}.",
                        file=sys.stderr,
                    )
                    return 1
                held_shares = float(existing_holding.shares or 0.0)
                if spec.shares > held_shares + 1e-9:
                    print(
                        f"error: cannot SELL {spec.shares:g} shares of {tk}: only {held_shares:g} "
                        f"shares held in portfolio {portfolio.id!r}.",
                        file=sys.stderr,
                    )
                    return 1

                entry_fx = (
                    1.0
                    if trade_ccy == base_ccy
                    else float(existing_holding.cost_fx_rate or trade_fx)
                )
                proceeds_base = spec.shares * exec_price * trade_fx
                cost_sold_base = spec.shares * float(existing_holding.cost_basis or 0.0) * entry_fx
                trade_realized = round(proceeds_base - cost_sold_base, 2)
                if trade_realized == 0.0:
                    trade_realized = 0.0

                cash = round(cash + proceeds_base, 2)
                realized_total = round(realized_total + trade_realized, 2)

                rem_shares = held_shares - spec.shares
                if rem_shares <= 1e-9:
                    del holdings_by_ticker[tk]
                    holdings_order = [item for item in holdings_order if item != tk]
                else:
                    existing_holding.shares = float(_clean_shares(rem_shares))

                trade_entry = BookTrade(
                    trade_date=resolved_as_of,
                    action="SELL",
                    ticker=tk,
                    shares=float(_clean_shares(spec.shares)),
                    price=round(exec_price, 6),
                    currency=trade_ccy,
                    fx_rate=1.0 if trade_ccy == base_ccy else round(trade_fx, 6),
                    cost_fx_rate=None if trade_ccy == base_ccy else round(entry_fx, 6),
                    realized_pnl=trade_realized,
                    rationale=rationale_text or f"WriteGate SELL {spec.shares:g} {tk} @ {exec_price:.4f}",
                )
                portfolio.trade_log.append(trade_entry)
                executed_records.append({
                    "trade_date": resolved_as_of.isoformat(),
                    "action": "SELL",
                    "ticker": tk,
                    "shares": _clean_shares(spec.shares),
                    "price": round(exec_price, 6),
                    "price_source": price_source,
                    "currency": trade_ccy,
                    "fx_rate": 1.0 if trade_ccy == base_ccy else round(trade_fx, 6),
                    "cost_fx_rate": None if trade_ccy == base_ccy else round(entry_fx, 6),
                    "gross_base": round(proceeds_base, 2),
                    "realized_pnl": trade_realized,
                    "rationale": trade_entry.rationale,
                })
            else:
                cost_base = spec.shares * exec_price * trade_fx
                if cost_base > cash + 0.01:
                    print(
                        f"error: insufficient cash_reserve in portfolio {portfolio.id!r} for "
                        f"BUY {spec.shares:g} {tk} @ {exec_price:.4f} {trade_ccy}: "
                        f"required {cost_base:,.2f} {base_ccy} exceeds available cash {cash:,.2f} {base_ccy}. "
                        "Add a funding SELL trade or reduce BUY share count.",
                        file=sys.stderr,
                    )
                    return 1

                if existing_holding is not None:
                    old_shares = float(existing_holding.shares or 0.0)
                    old_cb = float(existing_holding.cost_basis or 0.0)
                    old_fx = (
                        1.0
                        if trade_ccy == base_ccy
                        else float(existing_holding.cost_fx_rate or trade_fx)
                    )
                    new_shares = float(_clean_shares(old_shares + spec.shares))
                    new_total_cost_base = old_shares * old_cb * old_fx + cost_base
                    if trade_ccy == base_ccy:
                        existing_holding.shares = new_shares
                        existing_holding.cost_basis = round(new_total_cost_base / new_shares, 6)
                        existing_holding.cost_fx_rate = 1.0
                    else:
                        new_cost_local = old_shares * old_cb + spec.shares * exec_price
                        new_cb_local = round(new_cost_local / new_shares, 6)
                        new_entry_fx = round(new_total_cost_base / (new_shares * new_cb_local), 8)
                        existing_holding.shares = new_shares
                        existing_holding.cost_basis = new_cb_local
                        existing_holding.cost_fx_rate = new_entry_fx
                else:
                    snap_leg = (
                        str(s_row["leg"]).strip()
                        if pd.notna(s_row.get("leg")) and str(s_row.get("leg")).strip()
                        else (portfolio.leg if portfolio.leg in ("US", "China") else None)
                    )
                    new_holding = BookHolding(
                        ticker=tk,
                        leg=snap_leg,
                        shares=float(_clean_shares(spec.shares)),
                        cost_basis=round(exec_price, 6),
                        currency=trade_ccy,
                        cost_fx_rate=1.0 if trade_ccy == base_ccy else round(trade_fx, 6),
                        thesis=rationale_text or f"WriteGate BUY {tk} ({resolved_as_of.isoformat()})",
                    )
                    holdings_by_ticker[tk] = new_holding
                    holdings_order.append(tk)

                cash = max(0.0, round(cash - cost_base, 2))
                trade_entry = BookTrade(
                    trade_date=resolved_as_of,
                    action="BUY",
                    ticker=tk,
                    shares=float(_clean_shares(spec.shares)),
                    price=round(exec_price, 6),
                    currency=trade_ccy,
                    fx_rate=1.0 if trade_ccy == base_ccy else round(trade_fx, 6),
                    rationale=rationale_text or f"WriteGate BUY {spec.shares:g} {tk} @ {exec_price:.4f}",
                )
                portfolio.trade_log.append(trade_entry)
                executed_records.append({
                    "trade_date": resolved_as_of.isoformat(),
                    "action": "BUY",
                    "ticker": tk,
                    "shares": _clean_shares(spec.shares),
                    "price": round(exec_price, 6),
                    "price_source": price_source,
                    "currency": trade_ccy,
                    "fx_rate": 1.0 if trade_ccy == base_ccy else round(trade_fx, 6),
                    "cost_fx_rate": None,
                    "gross_base": round(cost_base, 2),
                    "realized_pnl": None,
                    "rationale": trade_entry.rationale,
                })

        portfolio.holdings = [holdings_by_ticker[tk] for tk in holdings_order if tk in holdings_by_ticker]
        portfolio.cash_reserve = cash
        portfolio.realized_pnl = realized_total
        _reconcile_portfolio_rounding(portfolio)

        if proposed_book.updated_at is None or resolved_as_of >= proposed_book.updated_at:
            proposed_book.updated_at = resolved_as_of

        # Prove strict Pydantic ledger validation passes 100% before staging
        proposed_book_dict = proposed_book.model_dump(mode="json", exclude_none=True)
        validated_proposed = CIOBook.model_validate(proposed_book_dict)
        validated_portfolio = get_portfolio(validated_proposed, portfolio.id)
        assert validated_portfolio is not None

        # Stage 4: G1-G4 / Froth / S-Flag gates on BUY tickers + Post-Trade Policy Scan
        buy_tickers = list(
            dict.fromkeys(s.ticker for s in ordered_specs if s.action == "BUY")
        )
        buy_gate_checks: list[dict[str, Any]] = []
        for b_tk in buy_tickers:
            if not has_db:
                buy_gate_checks.append({
                    "ticker": b_tk,
                    "gate_verdict": "SKIPPED_NO_DB",
                    "gate_details": "arf.db not present during plan; G1-G4 snapshot check skipped.",
                    "is_hard_veto": False,
                })
                continue
            s_row = snap_by_ticker.get(b_tk)
            if s_row is None:
                verdict = GateVerdict.BLOCKED_INSUFFICIENT_CRITERIA
                details = (
                    f"G1 Data Integrity failed: {b_tk} missing from snapshots on or before "
                    f"{resolved_as_of.isoformat()}."
                )
            else:
                cust_growths = _lookup_customer_implied_growths(conn, b_tk, snap_by_ticker)
                verdict, details = evaluate_cio_gates(s_row, cust_growths)
            is_hard = verdict.value in HARD_VETO_VERDICTS
            buy_gate_checks.append({
                "ticker": b_tk,
                "gate_verdict": verdict.value,
                "gate_details": details,
                "is_hard_veto": is_hard,
            })
    finally:
        if conn is not None:
            conn.close()

    # Overlay explicit cross-currency trade FX onto post-trade MTM rates if provided
    post_mtm = evaluate_portfolio_mtm(
        validated_portfolio,
        snapshot_df,
        latest_prices=post_latest_prices,
        as_of=resolved_as_of,
    )
    policy_check = evaluate_portfolio_policy(post_mtm["positions"])
    has_hard_veto = any(bool(item["is_hard_veto"]) for item in buy_gate_checks)

    out_path: Path = (
        args.out
        if args.out is not None
        else Path("data/proposals") / f"{portfolio.id}_{resolved_as_of.isoformat()}.plan.json"
    )
    md_path = out_path.with_suffix(".md")

    plan_payload: dict[str, Any] = {
        "schema_version": 1,
        "staged_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "base_book_path": str(book_path),
        "base_book_sha256": base_book_sha256,
        "as_of_date": resolved_as_of.isoformat(),
        "portfolio_id": portfolio.id,
        "rationale": rationale_text,
        "trades": executed_records,
        "pre_summary": _json_safe_summary(pre_mtm["summary"]),
        "post_summary": _json_safe_summary(post_mtm["summary"]),
        "pre_positions": _json_safe_positions(pre_mtm["positions"]),
        "post_positions": _json_safe_positions(post_mtm["positions"]),
        "pre_policy_check": pre_policy,
        "policy_check": policy_check,
        "buy_gate_checks": buy_gate_checks,
        "has_hard_veto": has_hard_veto,
        "proposed_book": validated_proposed.model_dump(mode="json", exclude_none=True),
    }

    _atomic_write_text(out_path, json.dumps(plan_payload, ensure_ascii=False, indent=2) + "\n")
    _atomic_write_text(md_path, _render_plan_markdown(plan_payload))

    veto_tag = " [HARD VETO ACTIVE]" if has_hard_veto else ""
    print(f"Staged WriteGate plan{veto_tag}:")
    print(f"  JSON: {out_path}")
    print(f"  Diff: {md_path}")
    print(
        f"  Cash: {pre_mtm['summary']['currency_symbol']}{pre_mtm['summary']['cash_reserve']:,.2f} -> "
        f"{post_mtm['summary']['currency_symbol']}{post_mtm['summary']['cash_reserve']:,.2f} | "
        f"Realized P&L: {post_mtm['summary']['currency_symbol']}{post_mtm['summary']['realized_pnl']:+,.2f}"
    )
    return 0


# ── Subcommand 3: apply ───────────────────────────────────────────────────────


def cmd_apply(args: argparse.Namespace) -> int:
    plan_path: Path = args.plan_path
    if not plan_path.exists():
        print(f"error: plan file not found: {plan_path}", file=sys.stderr)
        return 1

    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: failed to parse plan JSON {plan_path}: {exc}", file=sys.stderr)
        return 1

    if not isinstance(plan, dict) or "base_book_sha256" not in plan or "proposed_book" not in plan:
        print(
            f"error: {plan_path} is not a valid arf-book plan (missing base_book_sha256 or proposed_book).",
            file=sys.stderr,
        )
        return 1

    book_path = _resolve_book_arg(args.book)
    if not book_path.exists():
        print(f"error: target CIO book not found at {book_path}.", file=sys.stderr)
        return 1

    current_sha256 = _sha256_file(book_path)
    expected_sha256 = str(plan["base_book_sha256"])
    if current_sha256 != expected_sha256:
        print(
            f"error: optimistic lock conflict on {book_path}!\n"
            f"  plan base_book_sha256: {expected_sha256}\n"
            f"  current file sha256:   {current_sha256}\n"
            "The CIO book was modified after `arf-book plan`. Re-run `arf-book plan` against the latest book.",
            file=sys.stderr,
        )
        return 1

    buy_checks = plan.get("buy_gate_checks") or []
    vetoed_checks = [
        c for c in buy_checks
        if isinstance(c, dict) and str(c.get("gate_verdict")) in HARD_VETO_VERDICTS
    ]
    has_hard_veto = bool(plan.get("has_hard_veto")) or bool(vetoed_checks)
    override_reason = (args.override_veto_reason or "").strip()

    if has_hard_veto and not override_reason:
        print(
            "error: apply BLOCKED by hard outside-model veto (exit code 2):",
            file=sys.stderr,
        )
        for item in vetoed_checks:
            print(
                f"  - {item.get('ticker')}: {item.get('gate_verdict')} ({item.get('gate_details')})",
                file=sys.stderr,
            )
        print(
            "Re-plan without vetoed names, or pass --override-veto-reason \"<IC sign-off reason>\" to record an explicit override.",
            file=sys.stderr,
        )
        return 2

    proposed_raw = json.loads(json.dumps(plan["proposed_book"]))
    try:
        validated = CIOBook.model_validate(proposed_raw)
    except ValidationError as exc:
        print(f"error: proposed_book failed CIOBook schema validation:\n{exc}", file=sys.stderr)
        return 1

    if has_hard_veto and override_reason:
        portfolio_id = str(plan.get("portfolio_id") or "")
        target_portfolio = get_portfolio(validated, portfolio_id)
        staged_count = len(plan.get("trades") or [])
        vetoed_tickers = {str(c.get("ticker", "")).strip().upper() for c in vetoed_checks}
        tag = f"[VETO OVERRIDE: {override_reason}]"
        if target_portfolio is not None and staged_count > 0:
            for trade in target_portfolio.trade_log[-staged_count:]:
                if (
                    trade.action == "BUY"
                    and (not vetoed_tickers or trade.ticker in vetoed_tickers)
                    and tag not in trade.rationale
                ):
                    trade.rationale = f"{trade.rationale} {tag}".strip()
            for holding in target_portfolio.holdings:
                if holding.ticker in vetoed_tickers and tag not in holding.thesis:
                    holding.thesis = f"{holding.thesis} {tag}".strip()
        validated = CIOBook.model_validate(validated.model_dump(mode="json", exclude_none=True))
        print(f"Recorded IC veto override on {portfolio_id}: {override_reason}")

    existing_preamble = _extract_yaml_preamble(book_path.read_text(encoding="utf-8"))
    yaml_text = yaml.safe_dump(
        validated.model_dump(mode="json", exclude_none=True),
        allow_unicode=True,
        sort_keys=False,
    )
    _atomic_write_text(book_path, existing_preamble + yaml_text)
    reset_cio_book_cache()

    reloaded = load_cio_book(book_path)
    if reloaded is None:
        print(f"error: round-trip load_cio_book({book_path}) returned None!", file=sys.stderr)
        return 1

    new_sha256 = _sha256_file(book_path)
    print(f"Applied WriteGate plan -> {book_path} (sha256: {new_sha256[:12]}…)")

    if args.publish_gcs:
        bucket = (args.bucket or os.getenv("GCS_BUCKET", "")).strip() or DEFAULT_GCS_BUCKET
        object_name = (
            (args.object_name or os.getenv("CIO_BOOK_GCS_OBJECT", "")).strip()
            or DEFAULT_CIO_BOOK_GCS_OBJECT
        )
        try:
            generation = storage.upload_bytes(
                object_name,
                book_path.read_bytes(),
                content_type="application/yaml",
                cache_control="no-store",
                bucket_name=bucket,
            )
        except Exception as exc:  # noqa: BLE001
            print(
                f"error: local book updated, but GCS publish to gs://{bucket}/{object_name} failed: {exc}",
                file=sys.stderr,
            )
            return 1
        print(f"Published gs://{bucket}/{object_name} (gen={generation})")

    return 0


# ── CLI Parser ────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="arf-book",
        description="Deterministic 5-Stage WriteGate CLI for config/cio_book.yaml.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Read-only MTM & portfolio policy check.")
    p_status.add_argument("--portfolio", default=None, help="Portfolio ID (e.g. cn_hk_100k, us_10k).")
    p_status.add_argument("--book", type=Path, default=None, help="Path to cio_book.yaml.")
    p_status.add_argument("--db", type=Path, default=Path("data/arf.db"), help="Path to DuckDB.")
    p_status.add_argument("--as-of", default=None, help="Point-in-time date (YYYY-MM-DD).")
    p_status.add_argument("--format", choices=["table", "json"], default="table")

    p_plan = sub.add_parser(
        "plan",
        help="Stage deterministic SELL->BUY rotation (.plan.json + .plan.md) without mutating cio_book.yaml.",
    )
    p_plan.add_argument("--portfolio", required=True, help="Target portfolio ID.")
    p_plan.add_argument(
        "--trade",
        action="extend",
        nargs="+",
        required=True,
        help="Trade spec: <SELL|BUY>:<TICKER>:<SHARES>[@<PRICE>][:<FX_RATE>].",
    )
    p_plan.add_argument(
        "--fx",
        action="extend",
        nargs="+",
        default=[],
        help="Optional FX override(s) converting trading ccy -> base ccy (e.g. --fx 0700.HK=0.86).",
    )
    p_plan.add_argument("--as-of", default=None, help="Execution date (YYYY-MM-DD).")
    p_plan.add_argument("--rationale", default="", help="IC trade rationale.")
    p_plan.add_argument("--book", type=Path, default=None, help="Path to cio_book.yaml.")
    p_plan.add_argument("--db", type=Path, default=Path("data/arf.db"), help="Path to DuckDB.")
    p_plan.add_argument("--out", type=Path, default=None, help="Output .plan.json path.")

    p_apply = sub.add_parser(
        "apply",
        help="Verify optimistic SHA-256 lock & veto gates, then atomically write cio_book.yaml.",
    )
    p_apply.add_argument("plan_path", type=Path, help="Path to staged .plan.json file.")
    p_apply.add_argument("--book", type=Path, default=None, help="Path to cio_book.yaml.")
    p_apply.add_argument(
        "--override-veto-reason",
        default="",
        help="Explicit IC override reason required to unlock a hard BUY veto.",
    )
    p_apply.add_argument(
        "--publish-gcs",
        action="store_true",
        help="Upload validated cio_book.yaml to GCS after local atomic write.",
    )
    p_apply.add_argument("--bucket", default="", help="Optional GCS bucket override.")
    p_apply.add_argument("--object", dest="object_name", default="", help="Optional GCS object key override.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "plan":
        return cmd_plan(args)
    if args.command == "apply":
        return cmd_apply(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
