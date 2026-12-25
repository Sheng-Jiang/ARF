"""Tests for the zero-dependency read-only ARF 2.0 MCP server."""

from __future__ import annotations

import io
import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from arf.db import init_db, upsert_daily_prices, upsert_snapshot
from arf.mcp_server import (
    JSONRPC_INVALID_PARAMS,
    JSONRPC_METHOD_NOT_FOUND,
    PROTOCOL_VERSION,
    ARFMcPServer,
)

REPO_ROOT = Path(__file__).parent.parent


@pytest.fixture
def server(tmp_path) -> ARFMcPServer:
    db_path = tmp_path / "mcp_test.db"
    conn = init_db(db_path)

    d1 = date(2026, 11, 1)
    d2 = date(2026, 12, 1)
    rows_d1 = [
        {
            "ticker": "NVDA", "name": "NVIDIA", "as_of_date": d1, "leg": "US",
            "cohort": "core", "layer": "L2", "arf": 60.0, "e_score": 85.0,
            "v_score": 42.0, "decile": 5, "froth_flag": False,
            "solvency_stress_flag": False, "roe": 0.90, "ps_ratio": 20.0,
            "free_cash_flow": 5e10, "financial_fx_usd": 1.0, "fx_rate_usd": 1.0,
            "policy_premium": False, "data_source": "test", "currency": "USD",
        },
        {
            "ticker": "CRWV", "name": "CoreWeave", "as_of_date": d1, "leg": "US",
            "cohort": "core", "layer": "L3", "arf": 95.0, "e_score": 90.0,
            "v_score": 98.0, "decile": 1, "froth_flag": True,
            "solvency_stress_flag": True, "net_debt_to_ebitda": 6.2,
            "interest_coverage": 0.8, "roe": -0.05, "ps_ratio": 30.0,
            "free_cash_flow": -2e9, "financial_fx_usd": 1.0, "fx_rate_usd": 1.0,
            "policy_premium": False, "data_source": "test", "currency": "USD",
        },
        {
            "ticker": "2228.HK", "name": "XtalPi", "as_of_date": d1, "leg": "China",
            "cohort": "core", "layer": "L4", "arf": 70.0, "e_score": 80.0,
            "v_score": 60.0, "decile": 3, "froth_flag": False,
            "solvency_stress_flag": False, "roe": 0.05, "ps_ratio": 15.0,
            "free_cash_flow": 7.8e8, "financial_fx_usd": 7.8, "fx_rate_usd": 7.8,
            "policy_premium": False, "data_source": "test", "currency": "HKD",
        },
    ]
    rows_d2 = [
        {**r, "as_of_date": d2, "arf": r["arf"] + 1.0} for r in rows_d1
    ]
    upsert_snapshot(conn, pd.DataFrame(rows_d1), d1)
    upsert_snapshot(conn, pd.DataFrame(rows_d2), d2)
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-11-01 20:00:00' "
        "WHERE as_of_date = '2026-11-01'"
    )
    conn.execute(
        "UPDATE snapshot_revisions SET fetched_at = TIMESTAMP '2026-12-01 20:00:00' "
        "WHERE as_of_date = '2026-12-01'"
    )
    upsert_daily_prices(
        conn,
        pd.DataFrame([
            {"ticker": "NVDA", "date": d1, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000},
            {"ticker": "CRWV", "date": d1, "open": 50.0, "high": 51.0, "low": 49.0, "close": 50.0, "volume": 1000},
            {"ticker": "NVDA", "date": d2, "open": 110.0, "high": 111.0, "low": 109.0, "close": 110.0, "volume": 1000},
            {"ticker": "CRWV", "date": d2, "open": 40.0, "high": 41.0, "low": 39.0, "close": 40.0, "volume": 1000},
        ]),
    )
    conn.close()

    return ARFMcPServer(
        db_path=db_path,
        universe_path=REPO_ROOT / "config" / "universe.yaml",
        value_chain_path=REPO_ROOT / "config" / "value_chain.yaml",
        skills_dir=REPO_ROOT / "config" / "skills",
    )


def _call_tool(server: ARFMcPServer, name: str, arguments: dict | None = None) -> dict:
    resp = server.handle_message({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
    })
    assert resp is not None
    return resp["result"]


def test_mcp_protocol_lifecycle_and_errors(server):
    init_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init_resp is not None
    assert init_resp["result"]["protocolVersion"] == PROTOCOL_VERSION

    assert server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    ping_resp = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert ping_resp == {"jsonrpc": "2.0", "id": 2, "result": {}}

    list_resp = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert list_resp is not None
    tool_names = {t["name"] for t in list_resp["result"]["tools"]}
    assert tool_names == {
        "get_arf_snapshot",
        "screen_solvency_and_froth",
        "simulate_causal_shock",
        "get_memo_pack_summary",
        "get_replay_audit",
        "list_diligence_scorecards",
        "get_diligence_assessments",
        "get_weekly_delta",
    }

    bad_method = server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "bogus/call"})
    assert bad_method is not None
    assert bad_method["error"]["code"] == JSONRPC_METHOD_NOT_FOUND

    bad_tool = server.handle_message({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "nope"},
    })
    assert bad_tool is not None
    assert bad_tool["error"]["code"] == JSONRPC_INVALID_PARAMS


def test_mcp_extra_fields_rejected(server):
    res = _call_tool(server, "get_arf_snapshot", {"unexpected_key": 123})
    assert res["isError"] is True
    assert "unexpected_key" in res["content"][0]["text"]


def test_mcp_all_six_tools_return_deterministic_json(server):
    # 1. get_arf_snapshot
    snap = _call_tool(server, "get_arf_snapshot", {"ticker": "NVDA"})
    assert snap["isError"] is False
    snap_data = json.loads(snap["content"][0]["text"])
    assert snap_data["as_of_date"] == "2026-12-01"
    assert snap_data["count"] == 1
    assert snap_data["rows"][0]["arf"] == pytest.approx(61.0)

    # 2. screen_solvency_and_froth
    screen = _call_tool(server, "screen_solvency_and_froth", {"leg": "US"})
    assert screen["isError"] is False
    screen_data = json.loads(screen["content"][0]["text"])
    assert screen_data["count"] == 1
    assert screen_data["flagged"][0]["ticker"] == "CRWV"
    assert screen_data["flagged"][0]["solvency_stress_flag"] is True

    # 3. simulate_causal_shock
    shock = _call_tool(
        server,
        "simulate_causal_shock",
        {"source": "EU:L2", "magnitude": -0.4, "horizon_months": 18, "direction": "downstream"},
    )
    assert shock["isError"] is False
    shock_data = json.loads(shock["content"][0]["text"])
    assert shock_data["peak_impacts"]["EU:L2"] == pytest.approx(-0.4)
    assert "US:L3" in shock_data["peak_impacts"]

    # 4. get_memo_pack_summary (USD-normalized FCF check)
    memo = _call_tool(server, "get_memo_pack_summary", {})
    assert memo["isError"] is False
    memo_data = json.loads(memo["content"][0]["text"])
    cn_scurve = next(r for r in memo_data["vertical_scurves"] if r["leg"] == "China")
    assert cn_scurve["median_free_cash_flow_usd"] == pytest.approx(1.0e8)

    # 5. get_replay_audit
    audit = _call_tool(
        server,
        "get_replay_audit",
        {"as_of_date": "2026-12-01", "horizons_days": [30], "min_common_tickers": 2},
    )
    assert audit["isError"] is False
    audit_data = json.loads(audit["content"][0]["text"])
    assert audit_data["snapshot_count"] == 2
    assert len(audit_data["stability"]) >= 1

    # 6. list_diligence_scorecards
    cards = _call_tool(server, "list_diligence_scorecards", {})
    assert cards["isError"] is False
    cards_data = json.loads(cards["content"][0]["text"])
    assert {c["id"] for c in cards_data["scorecards"]} == {
        "ai_biopharma_wetlab_diligence",
        "wrapper_red_flag_audit",
    }


def test_mcp_serve_stdio_roundtrip(server):
    stdin = io.StringIO(
        "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "initialize"}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 11, "method": "ping"}),
        ])
        + "\n"
    )
    stdout = io.StringIO()
    server.serve_stdio(stdin=stdin, stdout=stdout)

    lines = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
    assert len(lines) == 2
    assert lines[0]["id"] == 10
    assert lines[1]["id"] == 11
    assert lines[1]["result"] == {}


def test_mcp_strict_jsonrpc_and_input_validation(server):
    from arf.mcp_server import JSONRPC_INVALID_REQUEST, _sanitize_json

    # Non-finite values sanitize to None (valid RFC 8259 JSON).
    assert _sanitize_json({"a": float("inf"), "b": float("nan"), "c": -0.0}) == {
        "a": None, "b": None, "c": 0.0,
    }

    # Any message without `id` is a notification and receives no reply.
    assert server.handle_message({"jsonrpc": "2.0", "method": "ping"}) is None

    # Explicit null id or missing/non-string method -> -32600.
    null_id = server.handle_message({"jsonrpc": "2.0", "id": None, "method": "ping"})
    assert null_id is not None and null_id["error"]["code"] == JSONRPC_INVALID_REQUEST

    bad_method = server.handle_message({"jsonrpc": "2.0", "id": 1})
    assert bad_method is not None and bad_method["error"]["code"] == JSONRPC_INVALID_REQUEST

    # Falsy non-dict params -> -32602 (not coerced to {}).
    bad_params = server.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": [],
    })
    assert bad_params is not None and bad_params["error"]["code"] == JSONRPC_INVALID_PARAMS

    # Invalid replay horizon <= 0 rejected.
    bad_h = _call_tool(server, "get_replay_audit", {"horizons_days": [0]})
    assert bad_h["isError"] is True

    # Both flags false rejected.
    bad_screen = _call_tool(
        server,
        "screen_solvency_and_froth",
        {"include_froth": False, "include_solvency": False},
    )
    assert bad_screen["isError"] is True

    # Invalid causal node rejected.
    bad_node = _call_tool(
        server,
        "simulate_causal_shock",
        {"source": "ASML", "magnitude": -0.2},
    )
    assert bad_node["isError"] is True


def test_mcp_snapshot_treats_whitespace_filters_as_unfiltered(server):
    res = _call_tool(
        server,
        "get_arf_snapshot",
        {"ticker": "   ", "cohort": "   ", "theme": " "},
    )
    assert res["isError"] is False
    data = json.loads(res["content"][0]["text"])
    assert data["as_of_date"] == "2026-12-01"
    assert data["count"] == 3
    assert {row["ticker"] for row in data["rows"]} == {"NVDA", "CRWV", "2228.HK"}


def test_mcp_screen_errors_when_requested_flag_column_missing(tmp_path):
    import duckdb

    db_path = tmp_path / "partial_flags.db"
    conn = duckdb.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE snapshots (
            ticker VARCHAR,
            as_of_date DATE,
            leg VARCHAR,
            arf DOUBLE,
            froth_flag BOOLEAN
        )
        """
    )
    conn.execute(
        "INSERT INTO snapshots VALUES ('CRWV', DATE '2026-12-01', 'US', 95.0, TRUE)"
    )
    conn.close()

    server = ARFMcPServer(
        db_path=db_path,
        universe_path=REPO_ROOT / "config" / "universe.yaml",
        value_chain_path=REPO_ROOT / "config" / "value_chain.yaml",
        skills_dir=REPO_ROOT / "config" / "skills",
    )
    res = _call_tool(
        server,
        "screen_solvency_and_froth",
        {"include_froth": True, "include_solvency": True},
    )
    assert res["isError"] is True
    assert "solvency_stress_flag" in res["content"][0]["text"]
    assert "arf.db.init_db()" in res["content"][0]["text"]


def test_mcp_diligence_assessments_and_weekly_delta(server):
    from datetime import datetime

    from arf.db import save_diligence_assessment
    from arf.diligence import CriterionResult, DiligenceAssessment

    conn = init_db(server.db_path)
    save_diligence_assessment(
        conn,
        DiligenceAssessment(
            scorecard_id="wrapper_red_flag_audit",
            scorecard_name="48-Hour Red-Flag Wrapper Audit",
            target_name="CoreWeave",
            ticker="CRWV",
            as_of_date=date(2026, 12, 1),
            evaluator="ARF Desk",
            weighted_score=4.2,
            verdict="NO_GO",
            critical_vetoes=["Unit Economics Fragility"],
            results=[
                CriterionResult(
                    id="c1",
                    criterion="Unit Economics Fragility",
                    weight=0.15,
                    score=2.0,
                    weighted_contribution=0.3,
                    is_critical_veto=True,
                    note="Negative FCF",
                )
            ],
            quant_context={"arf": 96.0, "solvency_stress_flag": True},
            executive_summary="High leverage risk.",
        ),
        assessment_id="dd_test_crwv",
        created_at=datetime(2026, 12, 1, 12, 0, 0),
    )
    conn.close()

    # Tool #7: filtered & parsed JSON fields
    res = _call_tool(
        server,
        "get_diligence_assessments",
        {"ticker": "crwv", "scorecard_id": "   ", "verdict": "NO_GO"},
    )
    assert res["isError"] is False
    data = json.loads(res["content"][0]["text"])
    assert data["count"] == 1
    item = data["assessments"][0]
    assert item["assessment_id"] == "dd_test_crwv"
    assert item["critical_vetoes"] == ["Unit Economics Fragility"]
    assert item["results"][0]["is_critical_veto"] is True
    assert item["quant_context"] == {"arf": 96.0, "solvency_stress_flag": True}
    assert "results_json" not in item

    # Extra field rejected
    bad_dd = _call_tool(server, "get_diligence_assessments", {"bogus": 1})
    assert bad_dd["isError"] is True

    # Tool #8: get_weekly_delta
    delta_res = _call_tool(
        server,
        "get_weekly_delta",
        {"min_arf_move": 0.5, "min_decile_move": 2},
    )
    assert delta_res["isError"] is False
    delta_data = json.loads(delta_res["content"][0]["text"])
    assert delta_data["previous_as_of_date"] == "2026-11-01"
    assert delta_data["as_of_date"] == "2026-12-01"
    assert {m["ticker"] for m in delta_data["movers"]} == {"NVDA", "CRWV", "2228.HK"}

    bad_delta = _call_tool(server, "get_weekly_delta", {"extra": True})
    assert bad_delta["isError"] is True


def test_mcp_diligence_assessments_legacy_missing_table(tmp_path):
    import duckdb

    db_path = tmp_path / "legacy_no_dd.db"
    conn = duckdb.connect(str(db_path))
    conn.execute("CREATE TABLE snapshots (ticker VARCHAR, as_of_date DATE, leg VARCHAR)")
    conn.close()

    server = ARFMcPServer(
        db_path=db_path,
        universe_path=REPO_ROOT / "config" / "universe.yaml",
        value_chain_path=REPO_ROOT / "config" / "value_chain.yaml",
        skills_dir=REPO_ROOT / "config" / "skills",
    )
    res = _call_tool(server, "get_diligence_assessments", {})
    assert res["isError"] is False
    assert json.loads(res["content"][0]["text"]) == {"assessments": [], "count": 0}

