"""Zero-dependency read-only Model Context Protocol (MCP) server for ARF 2.0.

Implements newline-delimited JSON-RPC 2.0 over stdio so Claude Desktop,
Claude Code, Microsoft Copilot, and Antigravity can query deterministic ARF
snapshots, S-Flag/Froth screens, causal shock simulations, Q1 memo packs,
strict point-in-time replay audits, and diligence scorecards directly inside
an analyst's workspace — without mutating the database.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal, Self, TextIO

import duckdb
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from arf.alerts import compute_weekly_delta
from arf.config import load_universe
from arf.db import query_diligence_assessments
from arf.diligence import load_scorecards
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
from arf.value_chain import simulate_counterfactual

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "arf-intelligence-desk"
SERVER_VERSION = "2.0.0"

JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603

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

_LOCK_RETRY_DELAYS = (0.1, 0.25)


# ── Strict Tool Input Schemas (ADR-001 extra="forbid") ────────────────────────


class GetArfSnapshotArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticker: str | None = None
    leg: Literal["US", "China", "Europe-ref", "Pre-IPO"] | None = None
    cohort: str | None = None
    theme: str | None = None
    as_of_date: date | None = None
    limit: int = Field(default=20, ge=1, le=150)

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


def _available_columns(conn: duckdb.DuckDBPyConnection, table: str) -> set[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'main' AND table_name = ?",
        [table],
    ).fetchall()
    return {row[0] for row in rows}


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


def _jsonrpc_error(req_id: object, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _valid_request_id(req_id: object) -> bool:
    return isinstance(req_id, (str, int)) and not isinstance(req_id, bool)


class ARFMcPServer:
    """Strictly read-only MCP server exposing deterministic ARF 2.0 tools."""

    def __init__(
        self,
        db_path: Path = Path("data/arf.db"),
        universe_path: Path = Path("config/universe.yaml"),
        value_chain_path: Path = Path("config/value_chain.yaml"),
        skills_dir: Path = Path("config/skills"),
    ) -> None:
        self.db_path = db_path
        self.universe_path = universe_path
        self.value_chain_path = value_chain_path
        self.skills_dir = skills_dir

        self._tools: dict[str, tuple[str, type[BaseModel], Callable[[Any], Any]]] = {
            "get_arf_snapshot": (
                "Query read-only ARF 2.0 snapshot rows with valuation, exposure, decile, "
                "Froth Flag, S-Flag solvency metrics, and universe theme tags.",
                GetArfSnapshotArgs,
                self._tool_get_arf_snapshot,
            ),
            "screen_solvency_and_froth": (
                "Screen the latest or requested ARF snapshot for deterministic Froth Flag "
                "and 2-of-3 Eco-Mesh Solvency Stress Flag (S-Flag) triggers across US/China.",
                ScreenSolvencyAndFrothArgs,
                self._tool_screen_solvency_and_froth,
            ),
            "simulate_causal_shock": (
                "Run a deterministic multi-hop shock simulation on the in-memory NetworkX "
                "3-pole (US/China/EU) 5-layer causal value-chain DAG.",
                SimulateCausalShockArgs,
                self._tool_simulate_causal_shock,
            ),
            "get_memo_pack_summary": (
                "Build the deterministic Q1 2027 Flagship Memo tables (3-pole comparison, "
                "Froth vs S-Flag matrix, theme cohorts, USD-normalized vertical S-curves, "
                "and value-chain market caps).",
                GetMemoPackSummaryArgs,
                self._tool_get_memo_pack_summary,
            ),
            "get_replay_audit": (
                "Run the point-in-time empirical replay audit (factor rank stability and "
                "forward realized-return Spearman IC with future-price censoring).",
                GetReplayAuditArgs,
                self._tool_get_replay_audit,
            ),
            "list_diligence_scorecards": (
                "List validated 10-point diligence scorecards from config/skills/ "
                "(including 48-Hour Red-Flag Wrapper Audit and AI Biopharma Wet-Lab Diligence).",
                ListDiligenceScorecardsArgs,
                self._tool_list_diligence_scorecards,
            ),
            "get_diligence_assessments": (
                "Query the append-only archive of completed diligence assessments with "
                "verdicts, critical vetoes, criterion scores, and quantitative context.",
                GetDiligenceAssessmentsArgs,
                self._tool_get_diligence_assessments,
            ),
            "get_weekly_delta": (
                "Compute the deterministic diff between two ARF snapshot dates: S-Flag "
                "and Froth transitions, major score/decile movers, and core leg deltas.",
                GetWeeklyDeltaArgs,
                self._tool_get_weekly_delta,
            ),
        }

    # ── Tool Implementations ──────────────────────────────────────────────────

    def _tool_get_arf_snapshot(self, args: GetArfSnapshotArgs) -> dict[str, Any]:
        conn = _open_readonly(self.db_path)
        try:
            resolved = resolve_as_of(conn, args.as_of_date)
            avail = _available_columns(conn, "snapshots")
            select_sql = _select_snapshot_exprs(avail)

            if args.cohort and "cohort" not in avail and args.cohort.strip() != "core":
                return {"as_of_date": resolved.isoformat(), "count": 0, "rows": []}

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
                params.append(args.cohort.strip())

            df = conn.execute(
                f"SELECT {select_sql} FROM snapshots WHERE {' AND '.join(clauses)} "
                "ORDER BY arf DESC NULLS LAST, ticker ASC",
                params,
            ).fetchdf()
        finally:
            conn.close()

        themes_by_ticker = _theme_map(self.universe_path)
        if not df.empty:
            df["themes"] = df["ticker"].astype(str).str.upper().map(
                lambda t: themes_by_ticker.get(t, [])
            )
            if args.theme:
                target_theme = args.theme.strip()
                df = df[df["themes"].map(lambda ts: target_theme in ts)]
            df = df.head(args.limit)

        rows = _clean_rows(df)
        return {
            "as_of_date": resolved.isoformat(),
            "count": len(rows),
            "rows": rows,
        }

    def _tool_screen_solvency_and_froth(
        self, args: ScreenSolvencyAndFrothArgs
    ) -> dict[str, Any]:
        conn = _open_readonly(self.db_path)
        try:
            resolved = resolve_as_of(conn, args.as_of_date)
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
            resolved = resolve_as_of(conn, args.as_of_date)
            three_pole = build_three_pole_table(conn, resolved)
            froth_solvency = build_froth_solvency_matrix(conn, resolved)
            themes = build_theme_cohort_table(conn, resolved, self.universe_path)
            vertical_scurves = build_vertical_scurve_table(conn, resolved)
            value_chain = build_value_chain_table(conn, resolved)
        finally:
            conn.close()

        return {
            "as_of_date": resolved.isoformat(),
            "three_pole": _clean_rows(three_pole),
            "froth_solvency": _clean_rows(froth_solvency),
            "theme_cohorts": _clean_rows(themes),
            "vertical_scurves": _clean_rows(vertical_scurves),
            "value_chain": _clean_rows(value_chain),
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

        return {
            "count": len(assessments),
            "assessments": assessments,
        }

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

    # ── JSON-RPC 2.0 / MCP Protocol Dispatch ──────────────────────────────────

    def list_tools(self) -> list[dict[str, Any]]:
        tools = []
        for name, (description, schema_cls, _) in self._tools.items():
            tools.append({
                "name": name,
                "description": description,
                "inputSchema": schema_cls.model_json_schema(),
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
                return _jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, f"Unknown tool: {tool_name!r}")
            if not isinstance(raw_args, dict):
                return _jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, "arguments must be an object")

            _, schema_cls, handler = self._tools[tool_name]
            try:
                validated = schema_cls.model_validate(raw_args)
            except ValidationError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": str(exc)}],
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
    args = parser.parse_args()

    # Keep stdout strictly reserved for JSON-RPC wire frames.
    protocol_out = sys.stdout
    sys.stdout = sys.stderr

    server = ARFMcPServer(
        db_path=args.db,
        universe_path=args.universe,
        value_chain_path=args.value_chain,
        skills_dir=args.skills,
    )
    server.serve_stdio(stdout=protocol_out)


if __name__ == "__main__":
    main()
