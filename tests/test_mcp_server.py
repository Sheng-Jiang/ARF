"""Tests for the zero-dependency read-only ARF 2.0 MCP server (ADR-003 AX-5)."""

from __future__ import annotations

import io
import json
from datetime import date
from pathlib import Path

import duckdb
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
        cio_book_path=REPO_ROOT / "config" / "cio_book.yaml",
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
    tools = list_resp["result"]["tools"]
    tool_names = {t["name"] for t in tools}
    assert tool_names == {
        "get_arf_snapshot",
        "screen_solvency_and_froth",
        "simulate_causal_shock",
        "get_memo_pack_summary",
        "get_replay_audit",
        "list_diligence_scorecards",
        "get_diligence_assessments",
        "get_weekly_delta",
        "get_operational_books",
        "get_cio_decision_packet",
    }

    bad_method = server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "bogus/call"})
    assert bad_method is not None
    assert bad_method["error"]["code"] == JSONRPC_METHOD_NOT_FOUND

    bad_tool = server.handle_message({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "nope"},
    })
    assert bad_tool is not None
    assert bad_tool["error"]["code"] == JSONRPC_INVALID_PARAMS


def test_mcp_annotations_and_flat_schema_budget(server):
    tools = server.list_tools()
    assert len(tools) == 10

    for tool in tools:
        ann = tool.get("annotations")
        assert isinstance(ann, dict), f"Missing annotations on {tool['name']}"
        assert isinstance(ann.get("title"), str) and ann["title"].strip()
        assert ann["readOnlyHint"] is True
        assert ann["destructiveHint"] is False
        assert ann["idempotentHint"] is True
        assert ann["openWorldHint"] is False

        schema = tool["inputSchema"]
        assert schema.get("additionalProperties") is False
        props = schema.get("properties", {})
        assert len(props) <= 8, f"Tool {tool['name']} exceeds AX-5 <= 8 flat param budget"
        for prop_name, prop_schema in props.items():
            assert prop_schema.get("type") != "object", (
                f"Tool {tool['name']}.{prop_name} violates AX-5 flat schema rule"
            )


def test_mcp_extra_fields_rejected(server):
    res = _call_tool(server, "get_arf_snapshot", {"unexpected_key": 123})
    assert res["isError"] is True
    text = res["content"][0]["text"]
    assert "unexpected_key" in text
    assert "Valid parameters for 'get_arf_snapshot'" in text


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

    # Invalid causal node rejected with directive enum hint.
    bad_node = _call_tool(
        server,
        "simulate_causal_shock",
        {"source": "ASML", "magnitude": -0.2},
    )
    assert bad_node["isError"] is True
    assert "EU:L2" in bad_node["content"][0]["text"]

    # Invalid cohort enum rejected with directive enum values.
    bad_cohort = _call_tool(server, "get_arf_snapshot", {"cohort": "invalid_tier"})
    assert bad_cohort["isError"] is True
    cohort_err = bad_cohort["content"][0]["text"]
    assert "cohort" in cohort_err
    assert "newcomer" in cohort_err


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


def test_mcp_detail_summary_cuts_response_budget(server):
    # 1. get_arf_snapshot: summary projects exact 14 high-signal columns
    snap_full = _call_tool(server, "get_arf_snapshot", {"detail": "full"})
    snap_sum = _call_tool(server, "get_arf_snapshot", {"detail": "summary"})
    assert snap_full["isError"] is False and snap_sum["isError"] is False
    full_text = snap_full["content"][0]["text"]
    sum_text = snap_sum["content"][0]["text"]
    assert len(sum_text) < len(full_text) * 0.65

    sum_rows = json.loads(sum_text)["rows"]
    assert len(sum_rows) == 3
    assert set(sum_rows[0].keys()) == {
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
    }

    # 2. get_memo_pack_summary: summary cuts tokens by >= 55% vs full
    memo_full = _call_tool(server, "get_memo_pack_summary", {"detail": "full"})
    memo_sum = _call_tool(server, "get_memo_pack_summary", {"detail": "summary"})
    assert memo_full["isError"] is False and memo_sum["isError"] is False
    memo_full_text = memo_full["content"][0]["text"]
    memo_sum_text = memo_sum["content"][0]["text"]
    assert len(memo_sum_text) <= len(memo_full_text) * 0.45

    memo_sum_data = json.loads(memo_sum_text)
    assert memo_sum_data["as_of_date"] == "2026-12-01"
    assert memo_sum_data["totals"]["companies"] == 3
    assert memo_sum_data["totals"]["froth_count"] == 1
    assert memo_sum_data["totals"]["s_flag_count"] == 1
    assert memo_sum_data["scurve_fcf_usd"]["China:L4"] == pytest.approx(1.0e8)


def test_mcp_empty_result_recovery_hints(server):
    # Unknown theme on get_arf_snapshot -> count == 0 + directive hint with valid themes & latest date
    empty_theme = _call_tool(
        server,
        "get_arf_snapshot",
        {"theme": "nonexistent_quantum_theme"},
    )
    assert empty_theme["isError"] is False
    theme_data = json.loads(empty_theme["content"][0]["text"])
    assert theme_data["count"] == 0
    assert theme_data["rows"] == []
    assert "2026-12-01" in theme_data["hint"]
    assert "ai_biopharma" in theme_data["hint"]

    # Unknown ticker on get_arf_snapshot -> count == 0 + latest date hint
    empty_tk = _call_tool(server, "get_arf_snapshot", {"ticker": "ZZZZ"})
    assert empty_tk["isError"] is False
    tk_data = json.loads(empty_tk["content"][0]["text"])
    assert tk_data["count"] == 0
    assert "2026-12-01" in tk_data["hint"]

    # Unknown scorecard_id on get_diligence_assessments -> count == 0 + valid scorecard IDs hint
    empty_dd = _call_tool(
        server,
        "get_diligence_assessments",
        {"scorecard_id": "bogus_scorecard"},
    )
    assert empty_dd["isError"] is False
    dd_data = json.loads(empty_dd["content"][0]["text"])
    assert dd_data["count"] == 0
    assert dd_data["assessments"] == []
    assert "wrapper_red_flag_audit" in dd_data["hint"]
    assert "ai_biopharma_wetlab_diligence" in dd_data["hint"]

    # Known scorecard_id yielding 0 rows does not emit an unknown-scorecard hint
    valid_empty_dd = _call_tool(
        server,
        "get_diligence_assessments",
        {"scorecard_id": "wrapper_red_flag_audit"},
    )
    assert valid_empty_dd["isError"] is False
    assert json.loads(valid_empty_dd["content"][0]["text"]) == {
        "assessments": [],
        "count": 0,
    }


def test_mcp_screen_errors_when_requested_flag_column_missing(tmp_path):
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


def test_mcp_operational_books_mtm_allocation_and_detail_tiers(tmp_path):
    db_path = tmp_path / "ops_book.db"
    conn = init_db(db_path)
    as_of = date(2026, 12, 29)

    us_rows = [
        {
            "ticker": tk,
            "name": tk,
            "as_of_date": as_of,
            "leg": "US",
            "cohort": "core",
            "layer": layer,
            "price": px,
            "market_cap_usd": 2e11,
            "arf": 45.0,
            "e_score": 85.0,
            "v_score": 24.0,
            "decile": 6,
            "froth_flag": False,
            "solvency_stress_flag": False,
            "roe": 0.45,
            "ps_ratio": 10.0,
            "free_cash_flow": 1e10,
            "financial_fx_usd": 1.0,
            "fx_rate_usd": 1.0,
            "policy_premium": False,
            "data_source": "test",
            "currency": "USD",
        }
        for tk, layer, px in [
            ("MU", "L2", 820.0),
            ("GOOGL", "L5", 300.0),
            ("NVDA", "L2", 150.0),
            ("AVGO", "L2", 410.0),
            ("TSM", "L2", 360.0),
            ("VRT", "L1", 200.0),
            ("ORCL", "L5", 125.0),
        ]
    ]
    upsert_snapshot(conn, pd.DataFrame(us_rows), as_of)
    upsert_daily_prices(
        conn,
        pd.DataFrame([
            {
                "ticker": "NVDA",
                "date": as_of,
                "open": 155.0,
                "high": 160.0,
                "low": 154.0,
                "close": 160.0,
                "volume": 5000,
            }
        ]),
    )
    conn.close()

    srv = ARFMcPServer(
        db_path=db_path,
        universe_path=REPO_ROOT / "config" / "universe.yaml",
        value_chain_path=REPO_ROOT / "config" / "value_chain.yaml",
        skills_dir=REPO_ROOT / "config" / "skills",
        cio_book_path=REPO_ROOT / "config" / "cio_book.yaml",
    )

    # Default detail="summary"
    sum_res = _call_tool(srv, "get_operational_books", {"portfolio_id": "us_10k"})
    assert sum_res["isError"] is False
    sum_text = sum_res["content"][0]["text"]
    sum_data = json.loads(sum_text)
    assert sum_data["as_of_date"] == "2026-12-29"
    assert sum_data["detail"] == "summary"
    assert sum_data["portfolio_count"] == 1

    us_book = sum_data["portfolios"][0]
    assert us_book["portfolio_id"] == "us_10k"
    assert us_book["position_count"] == 7
    assert "positions" not in us_book
    assert "trade_log" not in us_book
    assert us_book["summary"]["nav"] > 10000.0
    assert 0.60 <= us_book["allocation"]["l1_l3_weight"] <= 0.78
    assert us_book["allocation"]["l4_l5_weight"] > 0.20
    assert set(us_book["top_holdings"][0].keys()) == {
        "ticker",
        "weight_pct",
        "return_pct",
        "pnl_base",
        "arf",
        "decile",
        "froth_flag",
        "solvency_stress_flag",
    }

    # detail="full" includes full positions and trade_log across both books
    full_res = _call_tool(srv, "get_operational_books", {"detail": "full"})
    assert full_res["isError"] is False
    full_text = full_res["content"][0]["text"]
    full_data = json.loads(full_text)
    assert full_data["portfolio_count"] == 2
    cn_full = next(p for p in full_data["portfolios"] if p["portfolio_id"] == "cn_hk_100k")
    assert len(cn_full["positions"]) == 6
    assert len(cn_full["trade_log"]) == 2

    # Summary vs full single-book token reduction
    full_us_res = _call_tool(
        srv, "get_operational_books", {"portfolio_id": "us_10k", "detail": "full"}
    )
    assert len(sum_text) < len(full_us_res["content"][0]["text"]) * 0.65

    # Missing CIO book file produces directive error
    missing_book_srv = ARFMcPServer(
        db_path=db_path,
        cio_book_path=tmp_path / "missing_cio_book.yaml",
    )
    err_res = _call_tool(missing_book_srv, "get_operational_books", {})
    assert err_res["isError"] is True
    assert "missing_cio_book.yaml" in err_res["content"][0]["text"]


def test_mcp_cio_decision_packet_strictly_readonly_minimal_db(tmp_path):
    """Verify Tools #9 & #10 execute strictly read-only without forecasts/daily_prices/links tables."""
    db_path = tmp_path / "minimal_readonly.db"
    conn = duckdb.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE snapshots (
            ticker VARCHAR,
            name VARCHAR,
            as_of_date DATE,
            leg VARCHAR,
            layer VARCHAR,
            price DOUBLE,
            market_cap_usd DOUBLE,
            free_cash_flow DOUBLE,
            eps_2yr_cagr DOUBLE,
            revenue_yoy_growth DOUBLE,
            roe DOUBLE,
            ps_ratio DOUBLE,
            implied_growth DOUBLE,
            arf DOUBLE,
            e_score DOUBLE,
            v_score DOUBLE,
            decile INTEGER,
            froth_flag BOOLEAN,
            solvency_stress_flag BOOLEAN,
            financial_fx_usd DOUBLE,
            fx_rate_usd DOUBLE,
            currency VARCHAR
        )
        """
    )
    conn.execute(
        """
        INSERT INTO snapshots VALUES
        ('NVDA', 'NVIDIA', DATE '2026-12-29', 'US', 'L2', 150.0, 3.6e12, 7.5e10, 0.20, 0.55, 0.95, 22.0, 0.22, 58.0, 95.0, 35.0, 5, FALSE, FALSE, 1.0, 1.0, 'USD'),
        ('MSFT', 'Microsoft', DATE '2026-12-29', 'US', 'L3', 440.0, 3.2e12, 8.0e10, 0.35, 0.32, 0.38, 12.0, 0.16, 48.0, 82.0, 28.0, 6, FALSE, FALSE, 1.0, 1.0, 'USD'),
        ('300308.SZ', 'Innolight', DATE '2026-12-29', 'China', 'L3', 460.0, 7.0e10, 1.2e10, 0.12, 0.65, 0.36, 9.5, 0.18, 42.0, 88.0, 20.0, 6, FALSE, FALSE, 7.2, 7.2, 'CNY'),
        ('CRWV', 'CoreWeave', DATE '2026-12-29', 'US', 'L3', 40.0, 2.5e10, -2.0e9, 0.30, 0.80, -0.08, 32.0, 0.45, 96.0, 90.0, 99.0, 1, TRUE, TRUE, 1.0, 1.0, 'USD')
        """
    )
    before_tables = {
        r[0]
        for r in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
        ).fetchall()
    }
    conn.close()
    assert before_tables == {"snapshots"}

    srv = ARFMcPServer(
        db_path=db_path,
        universe_path=REPO_ROOT / "config" / "universe.yaml",
        value_chain_path=REPO_ROOT / "config" / "value_chain.yaml",
        skills_dir=REPO_ROOT / "config" / "skills",
        cio_book_path=REPO_ROOT / "config" / "cio_book.yaml",
    )

    # Tool #9 works gracefully on minimal DB without daily_prices table
    books_res = _call_tool(srv, "get_operational_books", {"portfolio_id": "us_10k"})
    assert books_res["isError"] is False
    books_data = json.loads(books_res["content"][0]["text"])
    assert books_data["portfolio_count"] == 1

    # Tool #10 default detail="summary": structured JSON, NO markdown_brief, NO kill_conditions
    pkt_sum_res = _call_tool(srv, "get_cio_decision_packet", {"max_proposals": 6})
    assert pkt_sum_res["isError"] is False
    pkt_sum_text = pkt_sum_res["content"][0]["text"]
    pkt_sum = json.loads(pkt_sum_text)
    assert pkt_sum["as_of_date"] == "2026-12-29"
    assert pkt_sum["detail"] == "summary"
    assert "markdown_brief" not in pkt_sum
    assert "Market Median ARF=" in pkt_sum["regime_summary"]
    assert any(a["ticker"] == "CRWV" for a in pkt_sum["watchdog_alerts"])
    assert pkt_sum["proposal_count"] >= 2
    for prop in pkt_sum["proposals"]:
        assert "kill_conditions" not in prop

    actions_by_ticker = {p["ticker"]: p["action"] for p in pkt_sum["proposals"]}
    assert actions_by_ticker["CRWV"] == "SHORT_FROTH"
    assert actions_by_ticker.get("300308.SZ") == "ADD_LONG"

    # Tool #10 detail="full": includes markdown_brief and full kill_conditions
    pkt_full_res = _call_tool(
        srv, "get_cio_decision_packet", {"max_proposals": 6, "detail": "full"}
    )
    assert pkt_full_res["isError"] is False
    pkt_full_text = pkt_full_res["content"][0]["text"]
    pkt_full = json.loads(pkt_full_text)
    assert pkt_full["detail"] == "full"
    assert "# AI-CIO Autonomous Decision Packet" in pkt_full["markdown_brief"]
    assert len(pkt_full["proposals"][0]["kill_conditions"]) >= 5
    assert len(pkt_sum_text) < len(pkt_full_text) * 0.55

    # Verify zero tables were created or mutated in DuckDB
    verify_conn = duckdb.connect(str(db_path), read_only=True)
    after_tables = {
        r[0]
        for r in verify_conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
        ).fetchall()
    }
    verify_conn.close()
    assert after_tables == {"snapshots"}


def test_mcp_cio_packet_with_empty_initialized_tables_and_cli_cio_book(server, monkeypatch):
    """Ensure empty initialized forecast/link tables never trigger read-only writes and --cio-book parses."""
    import sys

    from arf.mcp_server import main

    pkt_res = _call_tool(server, "get_cio_decision_packet", {"detail": "summary"})
    assert pkt_res["isError"] is False
    pkt = json.loads(pkt_res["content"][0]["text"])
    assert pkt["as_of_date"] == "2026-12-01"
    assert "markdown_brief" not in pkt

    conn = duckdb.connect(str(server.db_path), read_only=True)
    assert conn.execute("SELECT COUNT(*) FROM supply_chain_links").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM forecasts").fetchone()[0] == 0
    conn.close()

    # Verify CLI --cio-book wiring over stdio
    fake_in = io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 99, "method": "tools/list"}) + "\n")
    fake_out = io.StringIO()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "arf-mcp",
            "--db",
            str(server.db_path),
            "--universe",
            str(server.universe_path),
            "--value-chain",
            str(server.value_chain_path),
            "--skills",
            str(server.skills_dir),
            "--cio-book",
            str(server.cio_book_path),
        ],
    )
    monkeypatch.setattr(sys, "stdin", fake_in)
    monkeypatch.setattr(sys, "stdout", fake_out)
    main()

    cli_resp = json.loads(fake_out.getvalue().strip())
    assert cli_resp["id"] == 99
    assert len(cli_resp["result"]["tools"]) == 10


def test_mcp_hotspot_cohort_dynamic_portfolio_and_stale_daily_price(tmp_path):
    """Verify cohort='hotspot', custom portfolio IDs, and stale daily_prices rejection."""
    db_path = tmp_path / "hotspot_and_book.db"
    as_of = date(2026, 12, 30)
    conn = init_db(db_path)
    upsert_snapshot(
        conn,
        pd.DataFrame([
            {
                "ticker": "NVDA",
                "name": "NVIDIA",
                "as_of_date": as_of,
                "leg": "US",
                "cohort": "core",
                "layer": "L2",
                "price": 150.0,
                "market_cap_usd": 3e12,
                "arf": 60.0,
                "e_score": 85.0,
                "v_score": 40.0,
                "decile": 5,
                "froth_flag": False,
                "solvency_stress_flag": False,
                "roe": 0.90,
                "ps_ratio": 20.0,
                "free_cash_flow": 5e10,
                "financial_fx_usd": 1.0,
                "fx_rate_usd": 1.0,
                "policy_premium": False,
                "data_source": "test",
                "currency": "USD",
            },
            {
                "ticker": "APP",
                "name": "AppLovin",
                "as_of_date": as_of,
                "leg": "US",
                "cohort": "hotspot",
                "layer": "L5",
                "price": 320.0,
                "market_cap_usd": 1e11,
                "arf": 88.0,
                "e_score": 82.0,
                "v_score": 94.0,
                "decile": 2,
                "froth_flag": False,
                "solvency_stress_flag": False,
                "roe": 0.70,
                "ps_ratio": 22.0,
                "free_cash_flow": 2e9,
                "financial_fx_usd": 1.0,
                "fx_rate_usd": 1.0,
                "policy_premium": False,
                "data_source": "test",
                "currency": "USD",
            },
        ]),
        as_of,
    )
    # Stale 2026-12-20 daily bar (close=140) must NOT override 2026-12-30 snapshot price=150.
    upsert_daily_prices(
        conn,
        pd.DataFrame([
            {
                "ticker": "NVDA",
                "date": date(2026, 12, 20),
                "open": 140.0,
                "high": 140.0,
                "low": 140.0,
                "close": 140.0,
                "volume": 1000,
            }
        ]),
    )
    conn.close()

    custom_book = tmp_path / "custom_cio_book.yaml"
    custom_book.write_text(
        "schema_version: 1\n"
        "portfolios:\n"
        "  - id: eu_pilot\n"
        "    name: EU Pilot\n"
        "    leg: US\n"
        "    currency: USD\n"
        "    inception_date: '2026-12-01'\n"
        "    initial_capital: 1000.0\n"
        "    cash_reserve: 850.0\n"
        "    realized_pnl: 0.0\n"
        "    benchmark: SPY\n"
        "    holdings:\n"
        "      - ticker: NVDA\n"
        "        leg: US\n"
        "        shares: 1\n"
        "        cost_basis: 150.0\n"
        "        currency: USD\n"
        "        cost_fx_rate: 1.0\n",
        encoding="utf-8",
    )

    srv = ARFMcPServer(
        db_path=db_path,
        universe_path=REPO_ROOT / "config" / "universe.yaml",
        value_chain_path=REPO_ROOT / "config" / "value_chain.yaml",
        skills_dir=REPO_ROOT / "config" / "skills",
        cio_book_path=custom_book,
    )

    # 1. cohort="hotspot" accepted and returns APP
    hs_res = _call_tool(srv, "get_arf_snapshot", {"cohort": "hotspot"})
    assert hs_res["isError"] is False
    hs_data = json.loads(hs_res["content"][0]["text"])
    assert hs_data["count"] == 1
    assert hs_data["rows"][0]["ticker"] == "APP"

    # 2. Custom portfolio_id accepted and uses snapshot price=150 (ignores stale 140 daily bar)
    ok_book = _call_tool(srv, "get_operational_books", {"portfolio_id": "eu_pilot", "detail": "full"})
    assert ok_book["isError"] is False
    ok_data = json.loads(ok_book["content"][0]["text"])
    assert ok_data["portfolio_count"] == 1
    assert ok_data["portfolios"][0]["summary"]["nav"] == pytest.approx(1000.0)
    assert ok_data["portfolios"][0]["positions"][0]["live_price"] == pytest.approx(150.0)

    # 3. Unknown portfolio_id returns directive error listing valid IDs
    bad_book = _call_tool(srv, "get_operational_books", {"portfolio_id": "does_not_exist"})
    assert bad_book["isError"] is True
    assert "eu_pilot" in bad_book["content"][0]["text"]


