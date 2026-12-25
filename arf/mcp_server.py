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
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any, Literal, TextIO

import duckdb
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from arf.config import load_universe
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


# ── Strict Tool Input Schemas (ADR-001 extra="forbid") ────────────────────────


class GetArfSnapshotArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticker: str | None = None
    leg: Literal["US", "China", "Europe-ref", "Pre-IPO"] | None = None
    cohort: str | None = None
    theme: str | None = None
    as_of_date: date | None = None
    limit: int = Field(default=20, ge=1, le=150)


class ScreenSolvencyAndFrothArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    leg: Literal["US", "China"] | None = None
    as_of_date: date | None = None
    include_froth: bool = True
    include_solvency: bool = True


class SimulateCausalShockArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1)
    magnitude: float = Field(ge=-1.0, le=1.0)
    horizon_months: int = Field(default=18, ge=0, le=36)
    direction: Literal["downstream", "upstream"] = "downstream"


class GetMemoPackSummaryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    as_of_date: date | None = None


class GetReplayAuditArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    as_of_date: date | None = None
    horizons_days: list[int] = Field(default_factory=lambda: [30, 90, 365], min_length=1)
    min_common_tickers: int = Field(default=5, ge=2, le=100)
    core_only: bool = True
    strict_point_in_time: bool = True


class ListDiligenceScorecardsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _open_readonly(db_path: Path) -> duckdb.DuckDBPyConnection:
    if not db_path.exists():
        raise FileNotFoundError(f"ARF DuckDB database not found at {db_path}")
    return duckdb.connect(str(db_path), read_only=True)


def _available_columns(conn: duckdb.DuckDBPyConnection, table: str) -> set[str]:
    return {row[0] for row in conn.execute(f"DESCRIBE {table}").fetchall()}


def _select_snapshot_exprs(available: set[str]) -> str:
    exprs = []
    for col in _SNAPSHOT_COLUMNS:
        if col in available:
            exprs.append(col)
        else:
            exprs.append(f"NULL AS {col}")
    return ", ".join(exprs)


def _json_dumps(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, default=str)


def _clean_rows(frame: pd.DataFrame) -> list[dict[str, object]]:
    return [{k: _clean_scalar(v) for k, v in row.items()} for row in _records(frame)]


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
                "and 2-of-3 Eco-Mesh Solvency Stress Flag (S-Flag) triggers.",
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
        }

    # ── Tool Implementations ──────────────────────────────────────────────────

    def _tool_get_arf_snapshot(self, args: GetArfSnapshotArgs) -> dict[str, Any]:
        conn = _open_readonly(self.db_path)
        try:
            resolved = resolve_as_of(conn, args.as_of_date)
            avail = _available_columns(conn, "snapshots")
            select_sql = _select_snapshot_exprs(avail)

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

        rows = []
        for row in _clean_rows(df):
            # Preserve theme list cleanly (_clean_scalar keeps lists intact).
            rows.append(row)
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

            flag_clauses: list[str] = []
            if args.include_froth and "froth_flag" in avail:
                flag_clauses.append("COALESCE(froth_flag, FALSE) = TRUE")
            if args.include_solvency and "solvency_stress_flag" in avail:
                flag_clauses.append("COALESCE(solvency_stress_flag, FALSE) = TRUE")
            if not flag_clauses:
                return {"as_of_date": resolved.isoformat(), "count": 0, "flagged": []}

            clauses = ["as_of_date = ?", f"({' OR '.join(flag_clauses)})"]
            params: list[object] = [resolved]
            if args.leg:
                clauses.append("leg = ?")
                params.append(args.leg)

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
        return audit.model_dump(mode="json")

    def _tool_list_diligence_scorecards(
        self, _args: ListDiligenceScorecardsArgs
    ) -> dict[str, Any]:
        scorecards = load_scorecards(self.skills_dir)
        return {
            "count": len(scorecards),
            "scorecards": [card.model_dump(mode="json") for card in scorecards.values()],
        }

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
        req_id = message.get("id")
        params = message.get("params") or {}

        # Notifications carry no id and expect no reply.
        if req_id is None and isinstance(method, str) and method.startswith("notifications/"):
            return None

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
        stdin: TextIO = sys.stdin,
        stdout: TextIO = sys.stdout,
    ) -> None:
        """Serve newline-delimited JSON-RPC 2.0 requests until EOF."""
        for line in stdin:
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
                stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                stdout.flush()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the read-only ARF 2.0 MCP server over stdio"
    )
    parser.add_argument("--db", type=Path, default=Path("data/arf.db"))
    parser.add_argument("--universe", type=Path, default=Path("config/universe.yaml"))
    parser.add_argument("--value-chain", type=Path, default=Path("config/value_chain.yaml"))
    parser.add_argument("--skills", type=Path, default=Path("config/skills"))
    args = parser.parse_args()

    server = ARFMcPServer(
        db_path=args.db,
        universe_path=args.universe,
        value_chain_path=args.value_chain,
        skills_dir=args.skills,
    )
    server.serve_stdio()


if __name__ == "__main__":
    main()

