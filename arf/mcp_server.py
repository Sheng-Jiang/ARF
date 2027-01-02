"""Zero-dependency read-only Model Context Protocol (MCP) server for ARF 2.0.

Implements newline-delimited JSON-RPC 2.0 over stdio so Claude Desktop,
Claude Code, Microsoft Copilot, and Antigravity can query deterministic ARF
snapshots, S-Flag/Froth screens, causal shock simulations, Q1 memo packs,
strict point-in-time replay audits, diligence scorecards, operational CIO
portfolio books, and autonomous CIO decision packets directly inside an
analyst's workspace — without mutating the database.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal, Self, TextIO

import duckdb
import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

import arf.forecast as _arf_forecast
from arf.agent.cio_loop import (
    _is_true,
    _num_or,
    _safe_load_cio_book,
    default_kill_conditions_for_row,
    evaluate_cio_gates,
    evaluate_thesis_watchdog,
    scan_material_deltas,
)
from arf.agent.schemas import GateVerdict, KillCondition, ProposalTicket, WatchdogAlert
from arf.alerts import compute_weekly_delta
from arf.cio_book import (
    book_custom_kills,
    book_held_tickers,
    book_watch_tickers,
    evaluate_portfolio_mtm,
    load_cio_book,
)
from arf.config import load_universe
from arf.db import (
    query_diligence_assessments,
    query_latest_forecasts,
    query_supply_chain_links,
)
from arf.diligence import load_scorecards
from arf.forecast import (
    CANONICAL_SUPPLY_CHAIN_LINKS,
    DEFAULT_BOTTLENECK_CLAMP,
    ForecastResult,
    _num,
    calibrate_eps_surprise_probability,
    compute_fair_value_distribution,
    compute_regime_breakout,
    compute_revision_velocity,
    compute_supply_chain_growth,
)
from arf.memo import (
    _clean_scalar,
    _records,
    build_froth_solvency_matrix,
    build_theme_cohort_table,
    build_three_pole_table,
    build_value_chain_table,
    build_vertical_scurve_table,
    resolve_as_of,
)
from arf.replay import ReplayConfig, run_replay_audit
from arf.scoring import _local_market_cap, wacc_for_leg
from arf.value_chain import simulate_counterfactual

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "arf-intelligence-desk"
SERVER_VERSION = "2.0.0"

JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603

DetailTier = Literal["summary", "full"]
CohortFilter = Literal["core", "newcomer", "hotspot", "watch"]

ValueChainNode = Literal[
    "US:L1", "US:L2", "US:L3", "US:L4", "US:L5",
    "China:L1", "China:L2", "China:L3", "China:L4", "China:L5",
    "EU:L1", "EU:L2", "EU:L3", "EU:L4", "EU:L5",
]

_SNAPSHOT_COLUMNS = (
    "ticker",
    "name",
    "as_of_date",
    "leg",
    "cohort",
    "layer",
    "arf",
    "e_score",
    "v_score",
    "decile",
    "froth_flag",
    "solvency_stress_flag",
    "net_debt_to_ebitda",
    "interest_coverage",
    "implied_growth",
    "implied_growth_gap",
    "roe",
    "forward_pe",
    "ps_ratio",
    "free_cash_flow",
    "financial_fx_usd",
    "fx_rate_usd",
)

_SNAPSHOT_SUMMARY_COLUMNS = (
    "ticker",
    "name",
    "leg",
    "cohort",
    "layer",
    "arf",
    "decile",
    "e_score",
    "v_score",
    "froth_flag",
    "solvency_stress_flag",
    "roe",
    "ps_ratio",
    "themes",
)

_HOLDING_SUMMARY_COLUMNS = (
    "ticker",
    "weight_pct",
    "return_pct",
    "pnl_base",
    "arf",
    "decile",
    "froth_flag",
    "solvency_stress_flag",
)

_PROPOSAL_SUMMARY_COLUMNS = (
    "ticker",
    "name",
    "leg",
    "layer",
    "action",
    "conviction",
    "expected_beat_pct",
    "eps_surprise_prob",
    "expected_return_p50",
    "regime_breakout_prob",
    "gate_verdict",
    "rationale",
)

_DEFAULT_SUPPLY_CHAIN_LINKS: list[dict[str, Any]] = getattr(
    _arf_forecast, "DEFAULT_SUPPLY_CHAIN_LINKS", CANONICAL_SUPPLY_CHAIN_LINKS
)

_LOCK_RETRY_DELAYS = (0.1, 0.25)


# ── Strict Flat Tool Input Schemas (ADR-001 & ADR-003 AX-5 <= 8 Params) ───────


class GetArfSnapshotArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticker: str | None = None
    leg: Literal["US", "China", "Europe-ref", "Pre-IPO"] | None = None
    cohort: CohortFilter | None = None
    theme: str | None = None
    as_of_date: date | None = None
    limit: int = Field(default=20, ge=1, le=150)
    detail: DetailTier = "full"

    @field_validator("ticker", "cohort", "theme", mode="before")
    @classmethod
    def _strip_blank_to_none(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped if stripped else None
        return value


class ScreenSolvencyAndFrothArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    leg: Literal["US", "China"] | None = None
    as_of_date: date | None = None
    include_froth: bool = True
    include_solvency: bool = True

    @model_validator(mode="after")
    def _require_at_least_one_flag(self) -> Self:
        if not self.include_froth and not self.include_solvency:
            raise ValueError("At least one of include_froth or include_solvency must be true")
        return self


class SimulateCausalShockArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: ValueChainNode = Field(
        description="Region-prefixed 5-layer node (e.g. 'EU:L2', 'US:L3', 'China:L2')."
    )
    magnitude: float = Field(ge=-1.0, le=1.0, allow_inf_nan=False)
    horizon_months: int = Field(default=18, ge=0, le=36)
    direction: Literal["downstream", "upstream"] = "downstream"


class GetMemoPackSummaryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    as_of_date: date | None = None
    detail: DetailTier = "full"


class GetReplayAuditArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    as_of_date: date | None = None
    horizons_days: list[Annotated[int, Field(ge=1, le=1825)]] = Field(
        default_factory=lambda: [30, 90, 365],
        min_length=1,
        max_length=12,
    )
    min_common_tickers: int = Field(default=5, ge=2, le=100)
    core_only: bool = True
    strict_point_in_time: bool = True

    @field_validator("horizons_days")
    @classmethod
    def _dedupe_sort_horizons(cls, value: list[int]) -> list[int]:
        return sorted(set(value))


class ListDiligenceScorecardsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GetDiligenceAssessmentsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scorecard_id: str | None = None
    ticker: str | None = None
    verdict: Literal["GO", "CONDITIONAL", "NO_GO"] | None = None
    limit: int = Field(default=20, ge=1, le=100)

    @field_validator("scorecard_id", "ticker", "verdict", mode="before")
    @classmethod
    def _strip_blank_to_none(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped if stripped else None
        return value


class GetWeeklyDeltaArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    as_of_date: date | None = None
    previous_as_of_date: date | None = None
    min_arf_move: float = Field(default=10.0, ge=0.0, le=100.0, allow_inf_nan=False)
    min_decile_move: int = Field(default=2, ge=1, le=9)


class GetOperationalBooksArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    portfolio_id: str | None = None
    as_of_date: date | None = None
    detail: DetailTier = "summary"

    @field_validator("portfolio_id", mode="before")
    @classmethod
    def _strip_blank_to_none(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped if stripped else None
        return value


class GetCioDecisionPacketArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    as_of_date: date | None = None
    max_proposals: int = Field(default=8, ge=1, le=25)
    detail: DetailTier = "summary"


# ── Read-Only DuckDB & Serialization Helpers ──────────────────────────────────


def _open_readonly(db_path: Path) -> duckdb.DuckDBPyConnection:
    if not db_path.exists():
        raise FileNotFoundError(f"ARF DuckDB database not found at {db_path}")
    last_exc: Exception | None = None
    for attempt in range(len(_LOCK_RETRY_DELAYS) + 1):
        try:
            return duckdb.connect(str(db_path), read_only=True)
        except duckdb.IOException as exc:
            last_exc = exc
            if attempt < len(_LOCK_RETRY_DELAYS):
                time.sleep(_LOCK_RETRY_DELAYS[attempt])
    raise RuntimeError(
        f"Cannot open {db_path} read-only because another process holds a write lock "
        "(stop the local Streamlit app or wait for the active pipeline run to finish): "
        f"{last_exc}"
    )


def _table_exists(conn: duckdb.DuckDBPyConnection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema = 'main' AND table_name = ? LIMIT 1",
        [table],
    ).fetchone()
    return row is not None


def _available_columns(conn: duckdb.DuckDBPyConnection, table: str) -> set[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'main' AND table_name = ?",
        [table],
    ).fetchall()
    return {row[0] for row in rows}


def _latest_snapshot_date(conn: duckdb.DuckDBPyConnection) -> date | None:
    if not _table_exists(conn, "snapshots"):
        return None
    row = conn.execute("SELECT MAX(as_of_date) FROM snapshots").fetchone()
    if row is None or row[0] is None:
        return None
    raw = row[0]
    return raw.date() if isinstance(raw, pd.Timestamp) else raw


def _resolve_as_of_with_hint(
    conn: duckdb.DuckDBPyConnection,
    as_of_date: date | None,
) -> date:
    try:
        return resolve_as_of(conn, as_of_date)
    except ValueError as exc:
        latest = _latest_snapshot_date(conn)
        if latest is not None and as_of_date is not None:
            raise ValueError(
                f"{exc}. Latest available as_of_date is {latest.isoformat()}; "
                "retry with that date or omit as_of_date."
            ) from exc
        raise


def _select_snapshot_exprs(available: set[str]) -> str:
    return ", ".join(col if col in available else f"NULL AS {col}" for col in _SNAPSHOT_COLUMNS)


def _sanitize_json(value: object) -> object:
    """Recursively ensure RFC 8259 strict JSON compatibility (no NaN/Inf)."""
    if value is None or value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, dict):
        return {str(k): _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(item) for item in value]
    cleaned = _clean_scalar(value)
    if isinstance(cleaned, Decimal):
        cleaned = float(cleaned)
    if isinstance(cleaned, float):
        if not math.isfinite(cleaned):
            return None
        return 0.0 if cleaned == 0.0 else cleaned
    return cleaned


def _json_dumps(payload: object) -> str:
    return json.dumps(
        _sanitize_json(payload),
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
        allow_nan=False,
        default=str,
    )


def _clean_rows(frame: pd.DataFrame) -> list[dict[str, object]]:
    return [_sanitize_json(row) for row in _records(frame)]  # type: ignore[misc]


def _theme_map(universe_path: Path) -> dict[str, list[str]]:
    if not universe_path.exists():
        return {}
    return {
        entry.ticker.upper(): sorted(entry.themes)
        for entry in load_universe(universe_path)
        if entry.themes
    }


def _extract_enum_values(prop_schema: dict[str, Any]) -> list[Any] | None:
    if "enum" in prop_schema and isinstance(prop_schema["enum"], list):
        return prop_schema["enum"]
    for branch in prop_schema.get("anyOf", []):
        if isinstance(branch, dict) and "enum" in branch and isinstance(branch["enum"], list):
            return branch["enum"]
    return None


def _format_validation_error(
    tool_name: str,
    schema_cls: type[BaseModel],
    exc: ValidationError,
) -> str:
    """Format an AX-5 Law #4 directive recovery error while preserving field names."""
    schema = schema_cls.model_json_schema()
    properties: dict[str, Any] = schema.get("properties", {})
    valid_params = sorted(properties.keys())

    issue_lines: list[str] = []
    enum_hints: list[str] = []
    seen_enum_fields: set[str] = set()

    for err in exc.errors(include_url=False):
        loc = err.get("loc", ())
        field_name = ".".join(str(part) for part in loc) if loc else "<arguments>"
        issue_lines.append(f"- {field_name}: {err.get('msg', 'Invalid value')}")
        top_field = str(loc[0]) if loc else ""
        if top_field in properties and top_field not in seen_enum_fields:
            allowed = _extract_enum_values(properties[top_field])
            if allowed:
                seen_enum_fields.add(top_field)
                enum_hints.append(f"{top_field} must be one of {allowed}")

    params_desc = (
        f"Valid parameters for '{tool_name}': {valid_params} (extra keys are forbidden)."
        if valid_params
        else f"Tool '{tool_name}' accepts no parameters ({{}} only; extra keys are forbidden)."
    )
    directive_parts = [f"Action: Fix arguments and retry '{tool_name}'.", params_desc]
    if enum_hints:
        directive_parts.append("Allowed enum values: " + "; ".join(enum_hints) + ".")

    return (
        f"Invalid arguments for tool '{tool_name}':\n"
        + "\n".join(issue_lines)
        + "\n"
        + " ".join(directive_parts)
    )


def _query_latest_daily_closes(
    conn: duckdb.DuckDBPyConnection,
    tickers: list[str],
    as_of: date,
    *,
    snap_df: pd.DataFrame | None = None,
) -> dict[str, tuple[date, float]]:
    """Read latest closes <= as_of from daily_prices if present (strictly read-only).

    Skips any daily bar strictly older than the ticker's snapshot ``as_of_date``
    in ``snap_df`` so stale bars never override fresher snapshot prices.
    """
    if not tickers or not _table_exists(conn, "daily_prices"):
        return {}
    avail = _available_columns(conn, "daily_prices")
    if not {"ticker", "date", "close"}.issubset(avail):
        return {}
    norm_tickers = sorted({t.strip().upper() for t in tickers if t.strip()})
    if not norm_tickers:
        return {}

    snap_dates: dict[str, date] = {}
    if snap_df is not None and not snap_df.empty and {"ticker", "as_of_date"}.issubset(snap_df.columns):
        for _, s_row in snap_df.iterrows():
            tk_raw = s_row.get("ticker")
            dt_raw = s_row.get("as_of_date")
            if pd.notna(tk_raw) and pd.notna(dt_raw):
                sd = dt_raw.date() if isinstance(dt_raw, pd.Timestamp) else dt_raw
                if isinstance(sd, date):
                    snap_dates[str(tk_raw).strip().upper()] = sd

    placeholders = ", ".join("?" for _ in norm_tickers)
    rows = conn.execute(
        f"""
        WITH ranked AS (
            SELECT
                UPPER(ticker) AS ticker_key,
                CAST(date AS DATE) AS bar_date,
                CAST(close AS DOUBLE) AS close_px,
                ROW_NUMBER() OVER (
                    PARTITION BY UPPER(ticker)
                    ORDER BY date DESC
                ) AS rk
            FROM daily_prices
            WHERE UPPER(ticker) IN ({placeholders})
              AND date <= ?
              AND close IS NOT NULL
              AND isfinite(close)
              AND close > 0
        )
        SELECT ticker_key, bar_date, close_px
        FROM ranked
        WHERE rk = 1
        """,
        [*norm_tickers, as_of],
    ).fetchall()

    out: dict[str, tuple[date, float]] = {}
    for tk, bar_date, close_px in rows:
        tk_key = str(tk).strip().upper()
        d_val = bar_date.date() if isinstance(bar_date, pd.Timestamp) else bar_date
        snap_d = snap_dates.get(tk_key)
        if snap_d is not None and d_val < snap_d:
            continue
        out[tk_key] = (d_val, float(close_px))
    return out


def _compute_allocation_summary(positions: pd.DataFrame) -> dict[str, Any]:
    """Compute 5-Layer physical-stack sleeve weights and policy warnings."""
    if positions.empty or "weight_pct" not in positions.columns:
        return {
            "l1_l3_weight": 0.0,
            "l4_l5_weight": 0.0,
            "max_single_weight": 0.0,
            "policy_warnings": [],
        }

    weights = positions["weight_pct"].astype(float)
    layers = (
        positions["layer"].astype(str)
        if "layer" in positions.columns
        else pd.Series(["—"] * len(positions), index=positions.index)
    )
    l1_l3 = round(float(weights[layers.isin(["L1", "L2", "L3"])].sum()), 6)
    l4_l5 = round(float(weights[layers.isin(["L4", "L5"])].sum()), 6)
    max_single = round(float(weights.max()), 6) if not weights.empty else 0.0

    warnings: list[str] = []
    if not (0.60 <= l1_l3 <= 0.75):
        warnings.append(
            f"L1-L3 weight ({l1_l3:.1%}) is outside the policy range of 60-75%."
        )
    if l4_l5 > 0.30:
        warnings.append(f"L4-L5 weight ({l4_l5:.1%}) exceeds 30%.")
    if max_single > 0.30:
        warnings.append(f"Largest single position exposure ({max_single:.1%}) exceeds 30%.")

    return {
        "l1_l3_weight": l1_l3,
        "l4_l5_weight": l4_l5,
        "max_single_weight": max_single,
        "policy_warnings": warnings,
    }


def _load_supply_chain_links_readonly(conn: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Read supply_chain_links if present; fall back to canonical in-memory links."""
    if _table_exists(conn, "supply_chain_links"):
        try:
            df = query_supply_chain_links(conn)
            if not df.empty:
                return df
        except duckdb.Error:
            pass
    return pd.DataFrame(_DEFAULT_SUPPLY_CHAIN_LINKS)


def _load_technicals_readonly(
    conn: duckdb.DuckDBPyConnection,
    as_of: date,
) -> pd.DataFrame:
    if not _table_exists(conn, "technical_metrics"):
        return pd.DataFrame()
    try:
        return conn.execute(
            """
            SELECT *
            FROM technical_metrics
            WHERE as_of_date = (
                SELECT MAX(as_of_date) FROM technical_metrics WHERE as_of_date <= ?
            )
            """,
            [as_of],
        ).fetchdf()
    except duckdb.Error:
        return pd.DataFrame()


def _compute_forecasts_readonly(
    conn: duckdb.DuckDBPyConnection,
    as_of: date,
    snap_df: pd.DataFrame,
    links_df: pd.DataFrame,
    tech_df: pd.DataFrame,
    horizon_days: int = 90,
) -> pd.DataFrame:
    """Compute deterministic 4-layer forecasts purely in-memory with zero DB writes."""
    if snap_df.empty or "ticker" not in snap_df.columns:
        return pd.DataFrame()

    has_reports = _table_exists(conn, "research_reports")
    snap_by_ticker: dict[str, dict[str, Any]] = {}
    for _, s_row in snap_df.iterrows():
        rd = s_row.to_dict()
        tk = str(rd.get("ticker") or "").strip().upper()
        if tk:
            snap_by_ticker[tk] = rd

    tech_by_ticker: dict[str, dict[str, Any]] = {}
    if not tech_df.empty and "ticker" in tech_df.columns:
        for _, t_row in tech_df.iterrows():
            td = t_row.to_dict()
            tk = str(td.get("ticker") or "").strip().upper()
            if tk:
                tech_by_ticker[tk] = td

    cust_growth_map: dict[str, float] = {}
    for tk, rd in snap_by_ticker.items():
        cg = _num(rd.get("eps_2yr_cagr"))
        if cg is None:
            cg = _num(rd.get("revenue_yoy_growth"))
        cust_growth_map[tk] = cg if cg is not None else 0.20

    norm_links = links_df.copy()
    if not norm_links.empty and "supplier_ticker" in norm_links.columns:
        norm_links["supplier_ticker"] = (
            norm_links["supplier_ticker"].astype(str).str.strip().str.upper()
        )

    rows: list[dict[str, Any]] = []
    for tk, row in snap_by_ticker.items():
        price = _num(row.get("price")) or 0.0
        market_cap_local = _local_market_cap(row) or 0.0
        fcf0 = _num(row.get("free_cash_flow"))
        leg = str(row.get("leg") or "US")
        froth = _is_true(row.get("froth_flag"))
        wacc = wacc_for_leg(leg)

        consensus_g = _num(row.get("eps_2yr_cagr"))
        if consensus_g is None:
            consensus_g = 0.15
        organic_g = _num(row.get("revenue_yoy_growth"))
        if organic_g is None:
            organic_g = 0.15

        sub_links = (
            norm_links[norm_links["supplier_ticker"] == tk]
            if not norm_links.empty and "supplier_ticker" in norm_links.columns
            else pd.DataFrame()
        )
        clamp = DEFAULT_BOTTLENECK_CLAMP if not sub_links.empty else None
        pred_growth = compute_supply_chain_growth(
            tk,
            sub_links,
            cust_growth_map,
            organic_growth=organic_g,
            bottleneck_clamp=clamp,
        )
        expected_beat = pred_growth - consensus_g

        v14: float | None = None
        v30: float | None = None
        if has_reports:
            try:
                v14, v30 = compute_revision_velocity(tk, conn, as_of)
            except Exception:
                v14, v30 = None, None

        surprise_prob = calibrate_eps_surprise_probability(expected_beat, v14)
        p10, p50, p90, exp_ret = compute_fair_value_distribution(
            price, fcf0, market_cap_local, pred_growth, wacc=wacc, leg=leg
        )
        breakout_prob, conc_ratio = compute_regime_breakout(
            price, tech_by_ticker.get(tk), expected_beat, froth_flag=froth
        )
        fc = ForecastResult(
            ticker=tk,
            as_of_date=as_of,
            horizon_days=horizon_days,
            predicted_rev_growth=round(pred_growth, 4),
            consensus_rev_growth=round(consensus_g, 4),
            expected_beat_pct=round(expected_beat, 4),
            eps_surprise_prob=round(surprise_prob, 4),
            revision_velocity_14d=round(v14, 4) if v14 is not None else None,
            revision_velocity_30d=round(v30, 4) if v30 is not None else None,
            fair_value_p10=p10,
            fair_value_p50=p50,
            fair_value_p90=p90,
            expected_return_p50=exp_ret,
            regime_breakout_prob=breakout_prob,
            chip_concentration_ratio=conc_ratio,
        )
        rows.append(fc.to_dict())

    return pd.DataFrame(rows)


def _load_or_compute_forecasts_readonly(
    conn: duckdb.DuckDBPyConnection,
    as_of: date,
    snap_df: pd.DataFrame,
    links_df: pd.DataFrame,
    tech_df: pd.DataFrame,
    horizon_days: int = 90,
) -> pd.DataFrame:
    """Read persisted forecasts if present; otherwise compute in-memory without writing."""
    if _table_exists(conn, "forecasts"):
        try:
            fc_df = query_latest_forecasts(conn, horizon_days=horizon_days, as_of_date=as_of)
            if not fc_df.empty:
                return fc_df
        except duckdb.Error:
            pass
    return _compute_forecasts_readonly(
        conn, as_of, snap_df, links_df, tech_df, horizon_days=horizon_days
    )


def _render_decision_markdown_brief(
    as_of: date,
    regime_summary: str,
    watchdog_alerts: list[WatchdogAlert],
    proposals: list[ProposalTicket],
) -> str:
    lines = [
        "# AI-CIO Autonomous Decision Packet",
        f"**As Of Date:** `{as_of.isoformat()}` | **Generated At:** `{datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S UTC')}`",
        "",
        "## 1. Macro & AI Value Chain Regime",
        f"> {regime_summary}",
        "",
        "## 2. Active Thesis Watchdog Alerts",
    ]
    if watchdog_alerts:
        lines.append(
            "| Severity | Ticker | Alert Type | Triggered Rule | Current Metric | Recommended Action |"
        )
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for alert in watchdog_alerts:
            lines.append(
                f"| **{alert.severity}** | **{alert.ticker}** ({alert.name}) | `{alert.alert_type}` | "
                f"{alert.triggered_rule} | `{alert.current_value}` | **{alert.recommended_action}** |"
            )
        lines.append("")
    else:
        lines.append(
            "Watchdog clear: no active positions breached quantitative kill conditions or froth circuit breakers.\n"
        )

    lines.append("## 3. Actionable Proposal Tickets & Risk Gates")
    if proposals:
        lines.append(
            "| Ticker | Action | Conviction | Expected Beat | 12M P50 Upside | Gate Verdict | Rationale |"
        )
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
        for p in proposals:
            beat_val = _num(p.expected_beat_pct)
            p50_val = _num(p.expected_return_p50)
            beat_str = f"{beat_val:+.1%}" if beat_val is not None else "—"
            p50_str = f"{p50_val:+.1%}" if p50_val is not None else "—"
            lines.append(
                f"| **{p.ticker}** ({p.name}) | **{p.action}** | `{p.conviction:+.2f}` | "
                f"{beat_str} | {p50_str} | `{p.gate_verdict}` | {p.rationale} |"
            )
        lines.append("")
    else:
        lines.append("No high-conviction proposals currently pass G1-G4 admission criteria.\n")

    return "\n".join(lines)


def _jsonrpc_error(req_id: object, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _valid_request_id(req_id: object) -> bool:
    return isinstance(req_id, (str, int)) and not isinstance(req_id, bool)


class ARFMcPServer:
    """Strictly read-only MCP server exposing deterministic ARF 2.0 & CIO tools."""

    def __init__(
        self,
        db_path: Path = Path("data/arf.db"),
        universe_path: Path = Path("config/universe.yaml"),
        value_chain_path: Path = Path("config/value_chain.yaml"),
        skills_dir: Path = Path("config/skills"),
        cio_book_path: Path = Path("config/cio_book.yaml"),
    ) -> None:
        self.db_path = db_path
        self.universe_path = universe_path
        self.value_chain_path = value_chain_path
        self.skills_dir = skills_dir
        self.cio_book_path = cio_book_path

        self._tools: dict[str, tuple[str, str, type[BaseModel], Callable[[Any], Any]]] = {
            "get_arf_snapshot": (
                "ARF Snapshot Query",
                "Query read-only ARF 2.0 snapshot rows with valuation, exposure, decile, "
                "Froth Flag, S-Flag solvency metrics, and universe theme tags.",
                GetArfSnapshotArgs,
                self._tool_get_arf_snapshot,
            ),
            "screen_solvency_and_froth": (
                "Solvency & Froth Risk Screen",
                "Screen the latest or requested ARF snapshot for deterministic Froth Flag "
                "and 2-of-3 Eco-Mesh Solvency Stress Flag (S-Flag) triggers across US/China.",
                ScreenSolvencyAndFrothArgs,
                self._tool_screen_solvency_and_froth,
            ),
            "simulate_causal_shock": (
                "3-Pole Causal Value-Chain Shock Simulator",
                "Run a deterministic multi-hop shock simulation on the in-memory NetworkX "
                "3-pole (US/China/EU) 5-layer causal value-chain DAG.",
                SimulateCausalShockArgs,
                self._tool_simulate_causal_shock,
            ),
            "get_memo_pack_summary": (
                "Flagship Memo Data Pack Summary",
                "Build the deterministic Q1 2027 Flagship Memo tables (3-pole comparison, "
                "Froth vs S-Flag matrix, theme cohorts, USD-normalized vertical S-curves, "
                "and value-chain market caps).",
                GetMemoPackSummaryArgs,
                self._tool_get_memo_pack_summary,
            ),
            "get_replay_audit": (
                "Point-in-Time Empirical Replay Audit",
                "Run the point-in-time empirical replay audit (factor rank stability and "
                "forward realized-return Spearman IC with future-price censoring).",
                GetReplayAuditArgs,
                self._tool_get_replay_audit,
            ),
            "list_diligence_scorecards": (
                "List Diligence Scorecards",
                "List validated 10-point diligence scorecards from config/skills/ "
                "(including 48-Hour Red-Flag Wrapper Audit and AI Biopharma Wet-Lab Diligence).",
                ListDiligenceScorecardsArgs,
                self._tool_list_diligence_scorecards,
            ),
            "get_diligence_assessments": (
                "Query Diligence Assessments Archive",
                "Query the append-only archive of completed diligence assessments with "
                "verdicts, critical vetoes, criterion scores, and quantitative context.",
                GetDiligenceAssessmentsArgs,
                self._tool_get_diligence_assessments,
            ),
            "get_weekly_delta": (
                "Weekly Snapshot Delta & Transitions",
                "Compute the deterministic diff between two ARF snapshot dates: S-Flag "
                "and Froth transitions, major score/decile movers, and core leg deltas.",
                GetWeeklyDeltaArgs,
                self._tool_get_weekly_delta,
            ),
            "get_operational_books": (
                "Operational CIO Portfolio Books & MTM",
                "Evaluate read-only mark-to-market NAV, P&L attribution, 5-Layer allocation "
                "compliance, and point-in-time holdings for operational CIO portfolios.",
                GetOperationalBooksArgs,
                self._tool_get_operational_books,
            ),
            "get_cio_decision_packet": (
                "Autonomous CIO Decision Packet & Watchdog",
                "Run the read-only 5-stage CIO Watchdog and G1-G4 risk-gate proposal engine "
                "against snapshots, forecasts, and operational CIO book kill conditions.",
                GetCioDecisionPacketArgs,
                self._tool_get_cio_decision_packet,
            ),
        }

    # ── Tool Implementations ──────────────────────────────────────────────────

    def _build_empty_snapshot_hint(
        self,
        resolved: date,
        latest_date: date | None,
        theme: str | None,
        themes_by_ticker: dict[str, list[str]],
    ) -> str:
        latest_iso = (latest_date or resolved).isoformat()
        valid_themes = sorted({t for ts in themes_by_ticker.values() for t in ts})
        parts = [
            f"0 rows matched on {resolved.isoformat()} "
            f"(latest available as_of_date: {latest_iso})."
        ]
        if theme:
            clean_theme = theme.strip()
            if clean_theme not in valid_themes:
                parts.append(
                    f"Theme {clean_theme!r} matched nothing; valid universe theme slugs: {valid_themes}."
                )
            else:
                parts.append(
                    f"No rows in this snapshot carry theme {clean_theme!r}; valid universe theme slugs: {valid_themes}."
                )
        parts.append("Retry with broader leg/cohort/ticker filters or omit as_of_date.")
        return " ".join(parts)

    def _tool_get_arf_snapshot(self, args: GetArfSnapshotArgs) -> dict[str, Any]:
        themes_by_ticker = _theme_map(self.universe_path)
        conn = _open_readonly(self.db_path)
        try:
            resolved = _resolve_as_of_with_hint(conn, args.as_of_date)
            latest_date = _latest_snapshot_date(conn)
            avail = _available_columns(conn, "snapshots")
            select_sql = _select_snapshot_exprs(avail)

            if args.cohort and "cohort" not in avail and args.cohort != "core":
                return {
                    "as_of_date": resolved.isoformat(),
                    "count": 0,
                    "rows": [],
                    "hint": self._build_empty_snapshot_hint(
                        resolved, latest_date, args.theme, themes_by_ticker
                    ),
                }

            clauses = ["as_of_date = ?"]
            params: list[object] = [resolved]
            if args.ticker:
                clauses.append("UPPER(ticker) = ?")
                params.append(args.ticker.strip().upper())
            if args.leg:
                clauses.append("leg = ?")
                params.append(args.leg)
            if args.cohort and "cohort" in avail:
                clauses.append("COALESCE(cohort, 'core') = ?")
                params.append(args.cohort)

            df = conn.execute(
                f"SELECT {select_sql} FROM snapshots WHERE {' AND '.join(clauses)} "
                "ORDER BY arf DESC NULLS LAST, ticker ASC",
                params,
            ).fetchdf()
        finally:
            conn.close()

        if not df.empty:
            df["themes"] = df["ticker"].astype(str).str.upper().map(
                lambda t: themes_by_ticker.get(t, [])
            )
            if args.theme:
                target_theme = args.theme.strip()
                df = df[df["themes"].map(lambda ts: target_theme in ts)]
            df = df.head(args.limit)

        rows = _clean_rows(df)
        if args.detail == "summary":
            rows = [
                {col: row.get(col) for col in _SNAPSHOT_SUMMARY_COLUMNS}
                for row in rows
            ]

        result: dict[str, Any] = {
            "as_of_date": resolved.isoformat(),
            "count": len(rows),
            "rows": rows,
        }
        if not rows:
            result["hint"] = self._build_empty_snapshot_hint(
                resolved, latest_date, args.theme, themes_by_ticker
            )
        return result

    def _tool_screen_solvency_and_froth(
        self, args: ScreenSolvencyAndFrothArgs
    ) -> dict[str, Any]:
        conn = _open_readonly(self.db_path)
        try:
            resolved = _resolve_as_of_with_hint(conn, args.as_of_date)
            avail = _available_columns(conn, "snapshots")
            select_sql = _select_snapshot_exprs(avail)

            missing_cols: list[str] = []
            flag_clauses: list[str] = []
            if args.include_froth:
                if "froth_flag" in avail:
                    flag_clauses.append("COALESCE(froth_flag, FALSE) = TRUE")
                else:
                    missing_cols.append("froth_flag")
            if args.include_solvency:
                if "solvency_stress_flag" in avail:
                    flag_clauses.append("COALESCE(solvency_stress_flag, FALSE) = TRUE")
                else:
                    missing_cols.append("solvency_stress_flag")
            if missing_cols:
                cols = ", ".join(missing_cols)
                raise RuntimeError(
                    f"Requested flag column(s) missing from the snapshots schema: {cols}; "
                    "run arf.db.init_db() to migrate the database."
                )

            clauses = ["as_of_date = ?", f"({' OR '.join(flag_clauses)})"]
            params: list[object] = [resolved]
            if args.leg:
                clauses.append("leg = ?")
                params.append(args.leg)
            else:
                clauses.append("leg IN ('US', 'China')")
            if "cohort" in avail:
                clauses.append("COALESCE(cohort, 'core') IN ('core', 'newcomer')")

            df = conn.execute(
                f"SELECT {select_sql} FROM snapshots WHERE {' AND '.join(clauses)} "
                "ORDER BY leg, arf DESC NULLS LAST, ticker ASC",
                params,
            ).fetchdf()
        finally:
            conn.close()

        rows = _clean_rows(df)
        return {
            "as_of_date": resolved.isoformat(),
            "count": len(rows),
            "flagged": rows,
        }

    def _tool_simulate_causal_shock(self, args: SimulateCausalShockArgs) -> dict[str, Any]:
        timeline = simulate_counterfactual(
            args.source,
            args.magnitude,
            self.value_chain_path,
            horizon_months=args.horizon_months,
            direction=args.direction,
        )
        peak_by_node: dict[str, float] = {}
        for impacts in timeline.values():
            for node, val in impacts.items():
                prev = peak_by_node.get(node)
                if prev is None or abs(val) > abs(prev):
                    peak_by_node[node] = val

        return {
            "source": args.source,
            "direction": args.direction,
            "magnitude": args.magnitude,
            "horizon_months": args.horizon_months,
            "timeline": {str(m): vals for m, vals in sorted(timeline.items())},
            "peak_impacts": dict(sorted(peak_by_node.items())),
        }

    def _tool_get_memo_pack_summary(self, args: GetMemoPackSummaryArgs) -> dict[str, Any]:
        conn = _open_readonly(self.db_path)
        try:
            resolved = _resolve_as_of_with_hint(conn, args.as_of_date)
            three_pole = build_three_pole_table(conn, resolved)
            froth_solvency = build_froth_solvency_matrix(conn, resolved)
            themes = build_theme_cohort_table(conn, resolved, self.universe_path)
            vertical_scurves = build_vertical_scurve_table(conn, resolved)
            value_chain = build_value_chain_table(conn, resolved)
        finally:
            conn.close()

        three_pole_rows = _clean_rows(three_pole)
        froth_solvency_rows = _clean_rows(froth_solvency)
        theme_rows = _clean_rows(themes)
        scurve_rows = _clean_rows(vertical_scurves)
        vc_rows = _clean_rows(value_chain)

        if args.detail == "summary":
            pole_by_leg: dict[str, dict[str, object]] = {}
            for row in three_pole_rows:
                leg_key = str(row.get("leg") or "")
                if not leg_key:
                    continue
                if leg_key not in pole_by_leg or row.get("cohort") == "core":
                    pole_by_leg[leg_key] = {
                        "leg": leg_key,
                        "cohort": row.get("cohort"),
                        "count": row.get("company_count"),
                        "median_arf": (
                            round(float(row["median_arf"]), 2)
                            if isinstance(row.get("median_arf"), (int, float))
                            else None
                        ),
                        "froth": row.get("froth_count"),
                        "s_flag": row.get("s_flag_count"),
                    }

            scurve_fcf_usd = {
                f"{r.get('leg')}:{r.get('layer')}": r.get("median_free_cash_flow_usd")
                for r in scurve_rows
                if r.get("leg") and r.get("layer")
            }
            theme_medians = {
                f"{r.get('theme')}:{r.get('leg')}": (
                    round(float(r["median_arf"]), 2)
                    if isinstance(r.get("median_arf"), (int, float))
                    else None
                )
                for r in theme_rows
                if r.get("theme") and r.get("leg")
            }
            total_companies = sum(
                int(r["company_count"])
                for r in three_pole_rows
                if isinstance(r.get("company_count"), (int, float))
            )
            total_froth = sum(
                int(r["froth_count"])
                for r in three_pole_rows
                if isinstance(r.get("froth_count"), (int, float))
            )
            total_s_flag = sum(
                int(r["s_flag_count"])
                for r in three_pole_rows
                if isinstance(r.get("s_flag_count"), (int, float))
            )
            return {
                "as_of_date": resolved.isoformat(),
                "totals": {
                    "companies": total_companies,
                    "froth_count": total_froth,
                    "s_flag_count": total_s_flag,
                    "theme_cohorts": len(theme_rows),
                    "value_chain_nodes": len(vc_rows),
                },
                "poles": list(pole_by_leg.values()),
                "scurve_fcf_usd": scurve_fcf_usd,
                "theme_median_arf": theme_medians,
            }

        return {
            "as_of_date": resolved.isoformat(),
            "three_pole": three_pole_rows,
            "froth_solvency": froth_solvency_rows,
            "theme_cohorts": theme_rows,
            "vertical_scurves": scurve_rows,
            "value_chain": vc_rows,
        }

    def _tool_get_replay_audit(self, args: GetReplayAuditArgs) -> dict[str, Any]:
        conn = _open_readonly(self.db_path)
        try:
            audit = run_replay_audit(
                conn,
                args.as_of_date,
                ReplayConfig(
                    horizons_days=tuple(args.horizons_days),
                    min_common_tickers=args.min_common_tickers,
                    core_only=args.core_only,
                    strict_point_in_time=args.strict_point_in_time,
                ),
            )
        finally:
            conn.close()
        return _sanitize_json(audit.model_dump(mode="json"))  # type: ignore[return-value]

    def _tool_list_diligence_scorecards(
        self, _args: ListDiligenceScorecardsArgs
    ) -> dict[str, Any]:
        scorecards = load_scorecards(self.skills_dir)
        return {
            "count": len(scorecards),
            "scorecards": [card.model_dump(mode="json") for card in scorecards.values()],
        }

    def _tool_get_diligence_assessments(
        self, args: GetDiligenceAssessmentsArgs
    ) -> dict[str, Any]:
        conn = _open_readonly(self.db_path)
        try:
            df = query_diligence_assessments(
                conn,
                scorecard_id=args.scorecard_id,
                ticker=args.ticker,
                verdict=args.verdict,
                limit=args.limit,
            )
        finally:
            conn.close()

        assessments: list[dict[str, object]] = []
        for row in _clean_rows(df):
            raw_vetoes = row.pop("critical_vetoes_json", None)
            raw_results = row.pop("results_json", None)
            raw_quant = row.pop("quant_context_json", None)
            row["critical_vetoes"] = json.loads(raw_vetoes) if isinstance(raw_vetoes, str) else []
            row["results"] = json.loads(raw_results) if isinstance(raw_results, str) else []
            row["quant_context"] = json.loads(raw_quant) if isinstance(raw_quant, str) else {}
            assessments.append(_sanitize_json(row))  # type: ignore[arg-type]

        result: dict[str, Any] = {
            "count": len(assessments),
            "assessments": assessments,
        }
        if not assessments and args.scorecard_id is not None:
            try:
                valid_ids = sorted(load_scorecards(self.skills_dir).keys())
            except Exception:
                valid_ids = []
            if args.scorecard_id not in valid_ids:
                result["hint"] = (
                    f"Unknown scorecard_id {args.scorecard_id!r} matched 0 assessments. "
                    f"Valid scorecard IDs: {valid_ids}. "
                    "Call 'list_diligence_scorecards' to inspect scorecard schemas."
                )
        return result

    def _tool_get_weekly_delta(self, args: GetWeeklyDeltaArgs) -> dict[str, Any]:
        conn = _open_readonly(self.db_path)
        try:
            delta = compute_weekly_delta(
                conn,
                as_of=args.as_of_date,
                previous_as_of=args.previous_as_of_date,
                min_arf_move=args.min_arf_move,
                min_decile_move=args.min_decile_move,
            )
        finally:
            conn.close()
        return _sanitize_json(delta.model_dump(mode="json"))  # type: ignore[return-value]

    def _tool_get_operational_books(self, args: GetOperationalBooksArgs) -> dict[str, Any]:
        if self.cio_book_path is None:
            raise FileNotFoundError(
                "CIO book path is None. Configure --cio-book (default: config/cio_book.yaml)."
            )
        book = load_cio_book(self.cio_book_path)
        if book is None:
            raise FileNotFoundError(
                f"CIO book YAML not found at {self.cio_book_path}. "
                "Verify --cio-book points to config/cio_book.yaml."
            )

        matching = [
            p for p in book.portfolios
            if args.portfolio_id is None or p.id == args.portfolio_id
        ]
        if args.portfolio_id is not None and not matching:
            available_ids = [p.id for p in book.portfolios]
            raise ValueError(
                f"Unknown portfolio_id {args.portfolio_id!r}. "
                f"Available portfolios in {self.cio_book_path}: {available_ids}."
            )
        all_book_tickers: list[str] = []
        for p in matching:
            all_book_tickers.extend(h.ticker for h in p.holdings if h.ticker.strip())
            all_book_tickers.extend(t.ticker for t in p.trade_log if t.ticker.strip())

        conn = _open_readonly(self.db_path)
        try:
            resolved = _resolve_as_of_with_hint(conn, args.as_of_date)
            snap_df = conn.execute(
                "SELECT * FROM snapshots WHERE as_of_date = ? ORDER BY ticker ASC",
                [resolved],
            ).fetchdf()
            latest_prices = _query_latest_daily_closes(
                conn, all_book_tickers, resolved, snap_df=snap_df
            )
        finally:
            conn.close()

        portfolio_entries: list[dict[str, Any]] = []
        for portfolio in matching:
            mtm = evaluate_portfolio_mtm(
                portfolio,
                snap_df,
                latest_prices=latest_prices,
                as_of=resolved,
            )
            positions_df: pd.DataFrame = mtm["positions"]
            allocation = _compute_allocation_summary(positions_df)
            pos_rows = _clean_rows(positions_df)
            sorted_pos = sorted(
                pos_rows,
                key=lambda r: (
                    -float(r["weight_pct"]) if isinstance(r.get("weight_pct"), (int, float)) else 0.0,
                    str(r.get("ticker") or ""),
                ),
            )
            top_holdings = [
                {col: row.get(col) for col in _HOLDING_SUMMARY_COLUMNS}
                for row in sorted_pos
            ]

            entry: dict[str, Any] = {
                "portfolio_id": portfolio.id,
                "summary": _sanitize_json(mtm["summary"]),
                "allocation": allocation,
                "position_count": len(pos_rows),
                "top_holdings": top_holdings,
            }
            if args.detail == "full":
                entry["positions"] = pos_rows
                entry["trade_log"] = [
                    _sanitize_json(t.model_dump(mode="json")) for t in mtm["trade_log"]
                ]
            portfolio_entries.append(entry)

        result: dict[str, Any] = {
            "as_of_date": resolved.isoformat(),
            "detail": args.detail,
            "portfolio_count": len(portfolio_entries),
            "portfolios": portfolio_entries,
        }
        if not portfolio_entries:
            available_ids = [p.id for p in book.portfolios]
            result["hint"] = (
                f"No portfolio matched portfolio_id={args.portfolio_id!r}. "
                f"Available portfolios in {self.cio_book_path}: {available_ids}."
            )
        return result

    def _tool_get_cio_decision_packet(self, args: GetCioDecisionPacketArgs) -> dict[str, Any]:
        book = _safe_load_cio_book(self.cio_book_path) if self.cio_book_path is not None else None
        held_tickers = book_held_tickers(book) or None
        custom_kills: dict[str, list[KillCondition]] = book_custom_kills(book)
        watch_tickers = book_watch_tickers(book) or None

        conn = _open_readonly(self.db_path)
        try:
            resolved = _resolve_as_of_with_hint(conn, args.as_of_date)
            snap_df = conn.execute(
                "SELECT * FROM snapshots WHERE as_of_date = ? ORDER BY ticker ASC",
                [resolved],
            ).fetchdf()
            links_df = _load_supply_chain_links_readonly(conn)
            tech_df = _load_technicals_readonly(conn, resolved)
            fc_df = _load_or_compute_forecasts_readonly(
                conn, resolved, snap_df, links_df, tech_df, horizon_days=90
            )
            triage = scan_material_deltas(conn, resolved, snap_df=snap_df, fc_df=fc_df)
            watchdog_alerts = evaluate_thesis_watchdog(
                conn,
                resolved,
                held_tickers=held_tickers,
                snap_df=snap_df,
                fc_df=fc_df,
                links_df=links_df,
                tech_df=tech_df,
                custom_kills=custom_kills,
                watch_tickers=watch_tickers,
            )
        finally:
            conn.close()

        snap_map = {
            str(r["ticker"]).strip().upper(): r.to_dict()
            for _, r in snap_df.iterrows()
            if pd.notna(r.get("ticker")) and str(r["ticker"]).strip()
        }
        fc_map = (
            {
                str(r["ticker"]).strip().upper(): r.to_dict()
                for _, r in fc_df.iterrows()
                if pd.notna(r.get("ticker"))
            }
            if not fc_df.empty and "ticker" in fc_df.columns
            else {}
        )
        tech_map = (
            {
                str(r["ticker"]).strip().upper(): r.to_dict()
                for _, r in tech_df.iterrows()
                if pd.notna(r.get("ticker"))
            }
            if not tech_df.empty and "ticker" in tech_df.columns
            else {}
        )

        bullish_tickers = {
            str(d["ticker"]).strip().upper() for d in triage["high_conviction_longs"]
        }
        froth_tickers = {
            str(d["ticker"]).strip().upper() for d in triage["froth_hazards"]
        }
        invalidated_by_ticker: dict[str, list[WatchdogAlert]] = {}
        for alert in watchdog_alerts:
            if alert.alert_type == "THESIS_INVALIDATED":
                invalidated_by_ticker.setdefault(alert.ticker.strip().upper(), []).append(alert)

        proposals: list[ProposalTicket] = []
        norm_held = {str(t).strip().upper() for t in (held_tickers or []) if str(t).strip()}

        for t, snap_row in snap_map.items():
            f_row = fc_map.get(t, {})
            m_row = tech_map.get(t, {})
            combined_metrics: dict[str, Any] = {**snap_row, **f_row, **m_row}

            cust_implied_growths: list[float] = []
            if not links_df.empty and {"supplier_ticker", "customer_ticker"}.issubset(
                links_df.columns
            ):
                sub_links = links_df[links_df["supplier_ticker"].astype(str).str.upper() == t]
                if not sub_links.empty:
                    for ct in sub_links["customer_ticker"].astype(str).str.upper():
                        cg = _num(snap_map.get(ct, {}).get("implied_growth"))
                        if cg is not None:
                            cust_implied_growths.append(cg)

            gate_verdict, gate_details = evaluate_cio_gates(snap_row, cust_implied_growths)
            exp_beat = _num(f_row.get("expected_beat_pct"))
            exp_ret = _num(f_row.get("expected_return_p50"))
            surprise_prob = _num(f_row.get("eps_surprise_prob"))
            breakout_prob = _num(f_row.get("regime_breakout_prob"))
            is_held = t in norm_held
            is_froth = t in froth_tickers or _is_true(snap_row.get("froth_flag"))

            kill_conds = [
                *default_kill_conditions_for_row(snap_row),
                *custom_kills.get(t, []),
            ]
            breached_reasons: list[str] = [
                a.triggered_rule for a in invalidated_by_ticker.get(t, [])
            ]
            if not breached_reasons:
                for cond in kill_conds:
                    if cond.metric == "froth_flag":
                        continue
                    trig, detail = cond.evaluate(combined_metrics)
                    if trig:
                        breached_reasons.append(detail)

            if is_froth:
                action = "EXIT_INVALIDATED" if is_held else "SHORT_FROTH"
                conviction = -0.85
                decile = snap_row.get("decile")
                ps = _num(snap_row.get("ps_ratio"))
                roe = _num(snap_row.get("roe"))
                ps_str = f"{ps:.1f}" if ps is not None else "N/A"
                roe_str = f"{roe:.1%}" if roe is not None else "N/A"
                rationale = (
                    f"G3 Froth breaker active: D{decile} bubble, P/S={ps_str}, ROE={roe_str}"
                )
                proposals.append(
                    ProposalTicket(
                        ticker=t,
                        name=str(snap_row.get("name") or ""),
                        leg=str(snap_row.get("leg") or "US"),
                        layer=str(snap_row.get("layer") or "L2"),
                        action=action,
                        conviction=conviction,
                        expected_beat_pct=exp_beat,
                        eps_surprise_prob=surprise_prob,
                        expected_return_p50=exp_ret,
                        regime_breakout_prob=breakout_prob,
                        gate_verdict=gate_verdict,
                        gate_details=gate_details,
                        rationale=rationale,
                        kill_conditions=kill_conds,
                    )
                )
            elif is_held and breached_reasons:
                proposals.append(
                    ProposalTicket(
                        ticker=t,
                        name=str(snap_row.get("name") or ""),
                        leg=str(snap_row.get("leg") or "US"),
                        layer=str(snap_row.get("layer") or "L2"),
                        action="EXIT_INVALIDATED",
                        conviction=-0.80,
                        expected_beat_pct=exp_beat,
                        eps_surprise_prob=surprise_prob,
                        expected_return_p50=exp_ret,
                        regime_breakout_prob=breakout_prob,
                        gate_verdict=gate_verdict,
                        gate_details=gate_details,
                        rationale=f"Held position breached kill condition(s): {'; '.join(breached_reasons)}",
                        kill_conditions=kill_conds,
                    )
                )
            elif is_held and exp_ret is not None and exp_ret <= -0.15:
                proposals.append(
                    ProposalTicket(
                        ticker=t,
                        name=str(snap_row.get("name") or ""),
                        leg=str(snap_row.get("leg") or "US"),
                        layer=str(snap_row.get("layer") or "L2"),
                        action="TRIM_HARVEST",
                        conviction=0.50,
                        expected_beat_pct=exp_beat,
                        eps_surprise_prob=surprise_prob,
                        expected_return_p50=exp_ret,
                        regime_breakout_prob=breakout_prob,
                        gate_verdict=gate_verdict,
                        gate_details=gate_details,
                        rationale=(
                            f"Held position reached harvest target: forward expected return "
                            f"{exp_ret:.1%} collapsed below -15%"
                        ),
                        kill_conditions=kill_conds,
                    )
                )
            elif gate_verdict == GateVerdict.PASSED and not breached_reasons and t in bullish_tickers:
                action = "ADD_LONG" if is_held else "INITIATE_LONG"
                base_conv = 0.50
                if exp_beat is not None:
                    base_conv += exp_beat * 1.5
                if exp_ret is not None and exp_ret > 0:
                    base_conv += min(0.30, exp_ret * 0.5)
                conviction = round(float(np.clip(base_conv, 0.20, 0.95)), 2)

                beat_str = f"{exp_beat:+.1%}" if exp_beat is not None else "N/A"
                ret_str = f"{exp_ret:+.1%}" if exp_ret is not None else "N/A"
                win_str = f"{surprise_prob:.0%}" if surprise_prob is not None else "N/A"
                rationale = (
                    f"Passed G1-G4 gates. Supply-chain beat: {beat_str}, "
                    f"12M P50 return: {ret_str}, beat win rate: {win_str}"
                )
                proposals.append(
                    ProposalTicket(
                        ticker=t,
                        name=str(snap_row.get("name") or ""),
                        leg=str(snap_row.get("leg") or "US"),
                        layer=str(snap_row.get("layer") or "L2"),
                        action=action,
                        conviction=conviction,
                        expected_beat_pct=exp_beat,
                        eps_surprise_prob=surprise_prob,
                        expected_return_p50=exp_ret,
                        regime_breakout_prob=breakout_prob,
                        gate_verdict=gate_verdict,
                        gate_details=gate_details,
                        rationale=rationale,
                        kill_conditions=kill_conds,
                    )
                )

        action_priority = {
            "INITIATE_LONG": 0,
            "ADD_LONG": 0,
            "EXIT_INVALIDATED": 1,
            "SHORT_FROTH": 2,
            "TRIM_HARVEST": 3,
            "HOLD_MONITOR": 4,
        }
        proposals.sort(
            key=lambda p: (
                action_priority.get(p.action, 5),
                -abs(p.conviction),
                -_num_or(p.expected_return_p50, -999.0),
            )
        )
        proposals = proposals[: args.max_proposals]

        total_names = len(snap_map)
        froth_count = sum(1 for r in snap_map.values() if _is_true(r.get("froth_flag")))
        sflag_count = sum(1 for r in snap_map.values() if _is_true(r.get("solvency_stress_flag")))
        valid_arf = [_num(r.get("arf")) for r in snap_map.values() if _num(r.get("arf")) is not None]
        median_arf = float(np.median(valid_arf)) if valid_arf else 50.0
        valid_v = [_num(r.get("v_score")) for r in snap_map.values() if _num(r.get("v_score")) is not None]
        median_v = float(np.median(valid_v)) if valid_v else 50.0

        regime_summary = (
            f"As-of {resolved.isoformat()} ({total_names} tickers): Market Median ARF={median_arf:.1f}, "
            f"Median Valuation Stretch V={median_v:.1f}. Active Froth Bubbles={froth_count} names, "
            f"Solvency Stress (S-Flag)={sflag_count} names."
        )

        alerts_payload = [
            _sanitize_json(a.model_dump(mode="json")) for a in watchdog_alerts
        ]
        full_proposals_payload = [
            _sanitize_json(p.model_dump(mode="json")) for p in proposals
        ]

        if args.detail == "summary":
            compact_proposals = [
                {col: p_dict.get(col) for col in _PROPOSAL_SUMMARY_COLUMNS}  # type: ignore[union-attr]
                for p_dict in full_proposals_payload
                if isinstance(p_dict, dict)
            ]
            return {
                "as_of_date": resolved.isoformat(),
                "detail": "summary",
                "regime_summary": regime_summary,
                "watchdog_alert_count": len(alerts_payload),
                "watchdog_alerts": alerts_payload,
                "proposal_count": len(compact_proposals),
                "proposals": compact_proposals,
            }

        return {
            "as_of_date": resolved.isoformat(),
            "detail": "full",
            "regime_summary": regime_summary,
            "watchdog_alert_count": len(alerts_payload),
            "watchdog_alerts": alerts_payload,
            "proposal_count": len(full_proposals_payload),
            "proposals": full_proposals_payload,
            "markdown_brief": _render_decision_markdown_brief(
                resolved, regime_summary, watchdog_alerts, proposals
            ),
        }

    # ── JSON-RPC 2.0 / MCP Protocol Dispatch ──────────────────────────────────

    def list_tools(self) -> list[dict[str, Any]]:
        tools = []
        for name, (human_title, description, schema_cls, _) in self._tools.items():
            tools.append({
                "name": name,
                "description": description,
                "inputSchema": schema_cls.model_json_schema(),
                "annotations": {
                    "title": human_title,
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "idempotentHint": True,
                    "openWorldHint": False,
                },
            })
        return tools

    def handle_message(self, message: object) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            req_id = message.get("id") if isinstance(message, dict) else None
            return _jsonrpc_error(req_id, JSONRPC_INVALID_REQUEST, "Invalid JSON-RPC 2.0 request")

        method = message.get("method")
        if not isinstance(method, str) or not method:
            req_id = message.get("id")
            return _jsonrpc_error(req_id, JSONRPC_INVALID_REQUEST, "Invalid or missing method")

        # Notifications omit `id` entirely and must never receive a response.
        if "id" not in message:
            return None

        req_id = message.get("id")
        if not _valid_request_id(req_id):
            return _jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "Request id must be a string or integer")

        raw_params = message.get("params")
        params = {} if raw_params is None else raw_params

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": self.list_tools()},
            }

        if method == "tools/call":
            if not isinstance(params, dict):
                return _jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, "params must be an object")
            tool_name = params.get("name")
            raw_args = params.get("arguments")
            if raw_args is None:
                raw_args = {}
            if not isinstance(tool_name, str) or tool_name not in self._tools:
                return _jsonrpc_error(
                    req_id,
                    JSONRPC_INVALID_PARAMS,
                    f"Unknown tool: {tool_name!r}. Valid tools: {sorted(self._tools.keys())}",
                )
            if not isinstance(raw_args, dict):
                return _jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, "arguments must be an object")

            _, _, schema_cls, handler = self._tools[tool_name]
            try:
                validated = schema_cls.model_validate(raw_args)
            except ValidationError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": _format_validation_error(tool_name, schema_cls, exc),
                            }
                        ],
                        "isError": True,
                    },
                }

            try:
                result = handler(validated)
            except Exception as exc:  # noqa: BLE001 — return structured MCP tool error
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                        "isError": True,
                    },
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": _json_dumps(result)}],
                    "isError": False,
                },
            }

        return _jsonrpc_error(req_id, JSONRPC_METHOD_NOT_FOUND, f"Method not found: {method!r}")

    def serve_stdio(
        self,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
    ) -> None:
        """Serve newline-delimited JSON-RPC 2.0 requests until EOF."""
        in_stream = sys.stdin if stdin is None else stdin
        out_stream = sys.stdout if stdout is None else stdout
        for line in in_stream:
            text = line.strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except json.JSONDecodeError as exc:
                response: dict[str, Any] | None = _jsonrpc_error(
                    None, -32700, f"Parse error: {exc}"
                )
            else:
                response = self.handle_message(msg)
            if response is not None:
                out_stream.write(
                    json.dumps(_sanitize_json(response), ensure_ascii=False, allow_nan=False) + "\n"
                )
                out_stream.flush()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the read-only ARF 2.0 MCP server over stdio"
    )
    parser.add_argument("--db", type=Path, default=Path("data/arf.db"))
    parser.add_argument("--universe", type=Path, default=Path("config/universe.yaml"))
    parser.add_argument("--value-chain", type=Path, default=Path("config/value_chain.yaml"))
    parser.add_argument("--skills", type=Path, default=Path("config/skills"))
    parser.add_argument("--cio-book", type=Path, default=Path("config/cio_book.yaml"))
    args = parser.parse_args()

    # Keep stdout strictly reserved for JSON-RPC wire frames.
    protocol_out = sys.stdout
    sys.stdout = sys.stderr

    server = ARFMcPServer(
        db_path=args.db,
        universe_path=args.universe,
        value_chain_path=args.value_chain,
        skills_dir=args.skills,
        cio_book_path=args.cio_book,
    )
    server.serve_stdio(stdout=protocol_out)


if __name__ == "__main__":
    main()
