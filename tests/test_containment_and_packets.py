"""Security containment, headless decapitation, and Exception Packet tests (ADR-003).

Every test here is designed so "guards must bite" against:
1. Reverse imports from ``arf/`` into ``webapp/``.
2. Raw HTML / ``javascript:`` XSS injection in ``arf.oneclick`` report synthesis.
3. Multi-statement / external file / DDL-DML SQL escapes in ``query_quant_database``.
4. Unintended DuckDB judgment-record mutations during open-web ``GoogleSearch`` runs.
5. ``ALL_CLEAR`` vs ``CRITICAL_BREACH`` / ``[DECISION REQUIRED]`` Exception Packets.
"""
from __future__ import annotations

import ast
import inspect
import json
import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import duckdb
import pandas as pd
import pytest

from arf.agent.radar import discover_supply_chain_candidates
from arf.agent.thesis import (
    compile_investment_decision_record,
    generate_opportunity_card,
)
from arf.agent.tools import _connect_db, query_quant_database
from arf.db import (
    init_db,
    query_candidates,
    query_idrs,
    query_opportunity_states,
    query_theses,
    upsert_daily_prices,
    upsert_snapshot,
)
from arf.oneclick import ReportData, generate_report_html, render_safe_synthesis_html
from arf.packets import build_exception_packet, emit_exception_packet

REPO_ROOT = Path(__file__).resolve().parents[1]


# ── 1. Headless Decapitation: Zero arf -> webapp AST imports ─────────────────


def test_zero_webapp_imports_anywhere_in_arf():
    """AST scan over every arf/**/*.py asserting zero imports targeting webapp."""
    arf_root = REPO_ROOT / "arf"
    py_files = sorted(arf_root.rglob("*.py"))
    assert py_files, "Expected Python modules under arf/"

    violations: list[str] = []
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(REPO_ROOT)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "webapp" or alias.name.startswith("webapp."):
                        violations.append(f"{rel}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "webapp" or mod.startswith("webapp."):
                    violations.append(f"{rel}:{node.lineno} from {mod} import ...")

    assert violations == [], f"Reverse arf -> webapp imports found: {violations}"


def test_webapp_backward_compatible_shims_and_monkeypatch_parity(monkeypatch):
    """webapp.{gemini,backtest,schemas} remain backward-compatible shims."""
    from arf import backtest_runner
    from arf import gemini as arf_gemini
    from webapp import backtest as web_backtest
    from webapp import gemini as web_gemini
    from webapp import schemas as web_schemas

    assert web_schemas.BacktraderParams is backtest_runner.BacktraderParams
    assert web_schemas.StrategyBase is backtest_runner.StrategyBase
    assert web_schemas.AkshareParams is backtest_runner.AkshareParams
    assert web_backtest.run_backtrader is backtest_runner.run_backtrader
    assert web_gemini is arf_gemini

    monkeypatch.setattr(web_gemini, "is_enabled", lambda: True)
    assert arf_gemini.is_enabled() is True


# ── 2. XSS & HTML Injection Containment in One-Click Reports ─────────────────


def test_render_safe_synthesis_html_escapes_xss_and_renders_markdown():
    malicious_md = (
        "### 1. Market Temperature Overview\n\n"
        "Strong **optical** demand.\n\n"
        "| Ticker | P/S |\n"
        "|---|---|\n"
        "| 300308.SZ | 18.2 |\n\n"
        "<script>alert('xss')</script>\n\n"
        "<img src=x onerror=\"alert(1)\">\n\n"
        "<iframe src=\"https://evil.example\"></iframe>\n\n"
        "[click](javascript:alert(1)) and [encoded](&#106;avascript:alert(2)) "
        "and [legit](https://reuters.com/tech)"
    )

    rendered = render_safe_synthesis_html(malicious_md)

    # Valid Markdown renders cleanly
    assert "<h3>1. Market Temperature Overview</h3>" in rendered
    assert "<strong>optical</strong>" in rendered
    assert "<table>" in rendered
    assert "<td>300308.SZ</td>" in rendered
    assert 'href="https://reuters.com/tech"' in rendered

    # Raw HTML tags and javascript: links are neutralized
    assert "<script" not in rendered.lower()
    assert "<iframe" not in rendered.lower()
    assert "<img" not in rendered.lower()
    assert "&lt;script&gt;alert(" in rendered
    assert "javascript:" not in rendered.lower() or 'href="javascript:' not in rendered.lower()
    assert 'href="javascript:' not in rendered.lower()


def test_generate_report_html_blocks_script_and_javascript_links(monkeypatch):
    template_text = (REPO_ROOT / "arf" / "templates" / "report_template.html").read_text(
        encoding="utf-8"
    )
    assert "gemini_synthesis|safe" not in template_text

    report = ReportData(as_of=date(2026, 12, 27))
    report.gemini_synthesis = (
        "### 1. Synthesis\n\n"
        "| Col | Val |\n|---|---|\n| ARF | 61.0 |\n\n"
        "<script>alert('xss')</script>\n\n"
        "[click](javascript:alert(1))"
    )
    report.gemini_citations = [
        {"title": "Evil Link", "uri": "javascript:alert(1)"},
        {"title": "Reuters", "uri": "https://www.reuters.com/markets"},
    ]

    full_html = generate_report_html(report, lang="en")
    assert "<script>alert('xss')</script>" not in full_html
    assert "&lt;script&gt;" in full_html
    assert 'href="javascript:' not in full_html.lower()
    assert "<h3>1. Synthesis</h3>" in full_html
    assert "<table>" in full_html
    assert 'href="https://www.reuters.com/markets"' in full_html

    # Also test fallback path if markdown_it is unavailable
    monkeypatch.setitem(sys.modules, "markdown_it", None)
    fallback_html = render_safe_synthesis_html("Hello\n\n<script>alert('xss')</script>")
    assert "<script>" not in fallback_html
    assert "&lt;script&gt;" in fallback_html
    assert "<p>Hello</p>" in fallback_html


# ── 3. DuckDB SQL Containment & Read-Only Enforcement ────────────────────────


@pytest.fixture
def containment_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "containment.db"
    conn = init_db(db_path)
    as_of = date(2026, 12, 21)
    upsert_snapshot(
        conn,
        pd.DataFrame([
            {
                "ticker": "NVDA",
                "as_of_date": as_of,
                "leg": "US",
                "cohort": "core",
                "layer": "L2",
                "name": "NVIDIA",
                "price": 141.44,
                "market_cap_usd": 3.4e12,
                "roe": 0.90,
                "forward_pe": 24.0,
                "ps_ratio": 21.0,
                "e_score": 95.0,
                "v_score": 45.0,
                "arf": 65.4,
                "decile": 4,
                "froth_flag": False,
                "solvency_stress_flag": False,
                "currency": "USD",
                "fx_rate_usd": 1.0,
            }
        ]),
        as_of,
    )
    conn.close()
    return db_path


def test_query_quant_database_blocks_multistatement_external_and_mutations(
    containment_db: Path,
):
    # Legitimate SELECT and WITH queries succeed
    rows = query_quant_database(
        "WITH base AS (SELECT ticker, arf FROM snapshots) SELECT * FROM base;",
        db_path=containment_db,
    )
    assert rows == [{"ticker": "NVDA", "arf": 65.4}]

    forbidden_queries = [
        "SELECT ticker FROM snapshots; SELECT 1",
        "SELECT ticker FROM snapshots; -- trailing comment",
        "SELECT /* hidden */ ticker FROM snapshots",
        "COPY snapshots TO '/tmp/leak.csv'",
        "SELECT * FROM snapshots WHERE ticker IN (SELECT * FROM read_csv_auto('/etc/hosts'))",
        "SELECT * FROM read_parquet('/tmp/test.parquet')",
        "SELECT * FROM read_json('/tmp/test.json')",
        "SELECT * FROM glob('/etc/*')",
        "ATTACH '/tmp/other.db' AS other",
        "DETACH main",
        "INSTALL httpfs",
        "LOAD httpfs",
        "PRAGMA database_list",
        "SET enable_external_access = true",
        "CALL duckdb_tables()",
        "EXPORT DATABASE '/tmp/dump'",
        "IMPORT DATABASE '/tmp/dump'",
        "SELECT * FROM '/etc/hosts'",
    ]
    for bad_sql in forbidden_queries:
        with pytest.raises(ValueError), patch("arf.agent.tools.init_db") as mock_init:
            query_quant_database(bad_sql, db_path=containment_db)
            mock_init.assert_not_called()

    # Engine-level read-only enforcement on standalone _connect_db
    ro_conn = _connect_db(containment_db)
    try:
        with pytest.raises(duckdb.Error):
            ro_conn.execute("CREATE TABLE should_fail (x INT)")
    finally:
        ro_conn.close()


# ── 4. Default persist=False / stage_to_db=False Judgment Record Fidelity ────


def test_open_web_agent_functions_default_to_zero_db_writes(containment_db: Path):
    assert (
        inspect.signature(discover_supply_chain_candidates).parameters["stage_to_db"].default
        is False
    )
    assert (
        inspect.signature(compile_investment_decision_record).parameters["persist"].default
        is False
    )
    assert (
        inspect.signature(generate_opportunity_card).parameters["persist"].default
        is False
    )

    discovery_resp = MagicMock()
    discovery_resp.text = json.dumps({
        "theme": "liquid cooling",
        "candidates": [
            {
                "ticker": "VRT",
                "name": "Vertiv",
                "leg": "US",
                "layer": "L1",
                "pure_play_est": 55.0,
                "supply_role": "CDU and cold plates",
                "key_customers": ["NVIDIA"],
                "notes": "Thermal leader (reuters.com)",
            }
        ],
    })
    discovery_resp.candidates = []

    thesis_resp = MagicMock()
    thesis_resp.text = json.dumps({
        "thesis_type": "garp_value",
        "title": "NVIDIA: Core AI Compute Monopoly",
        "bull_case": "90% ROE and CUDA lock-in (reuters.com).",
        "bear_case": "Custom ASIC competition (bloomberg.com).",
        "synthesis": "Compelling D4 valuation vs capital return.",
        "valuation_entry_zone": "Forward P/E < 28",
        "invalidation_criteria": "Gross margin drops below 70%",
        "confidence_score": 86.0,
        "catalysts": ["Next earnings print"],
    })
    thesis_resp.candidates = []

    with patch("google.genai.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client

        mock_client.models.generate_content.return_value = discovery_resp
        cands = discover_supply_chain_candidates(
            "liquid cooling",
            api_key="fake_key",
            db_path=containment_db,
        )
        assert len(cands) == 1
        assert cands[0].ticker == "VRT"

        mock_client.models.generate_content.return_value = thesis_resp
        card = generate_opportunity_card(
            "NVDA",
            date(2026, 12, 21),
            api_key="fake_key",
            db_path=containment_db,
        )
        assert card.ticker == "NVDA"

    conn = duckdb.connect(str(containment_db), read_only=True)
    try:
        assert query_candidates(conn).empty
        assert query_idrs(conn).empty
        assert query_theses(conn).empty
        assert query_opportunity_states(conn).empty
    finally:
        conn.close()


# ── 5. Deterministic Exception Packet Emitter (ALL_CLEAR & CRITICAL_BREACH) ──


def _write_test_cio_book(path: Path) -> Path:
    path.write_text(
        "schema_version: 1\n"
        "portfolios:\n"
        "  - id: cn_hk_100k\n"
        "    name: 中国组合\n"
        "    name_en: China Compounders\n"
        "    leg: China\n"
        "    currency: CNY\n"
        "    inception_date: 2026-12-21\n"
        "    initial_capital: 100000.0\n"
        "    cash_reserve: 60000.0\n"
        "    benchmark: 510300.SH\n"
        "    holdings:\n"
        "      - ticker: 300308.SZ\n"
        "        leg: China\n"
        "        shares: 100\n"
        "        cost_basis: 400.0\n"
        "        currency: CNY\n"
        "        cost_fx_rate: 1.0\n"
        "  - id: us_10k\n"
        "    name: 美股组合\n"
        "    name_en: US Compounders\n"
        "    leg: US\n"
        "    currency: USD\n"
        "    inception_date: 2026-12-21\n"
        "    initial_capital: 10000.0\n"
        "    cash_reserve: 5000.0\n"
        "    benchmark: SPY\n"
        "    holdings:\n"
        "      - ticker: NVDA\n"
        "        leg: US\n"
        "        shares: 50\n"
        "        cost_basis: 100.0\n"
        "        currency: USD\n"
        "        cost_fx_rate: 1.0\n",
        encoding="utf-8",
    )
    return path


def test_exception_packet_all_clear_and_readonly_safety(tmp_path: Path):
    db_path = tmp_path / "packets_ok.db"
    book_path = _write_test_cio_book(tmp_path / "cio_book.yaml")
    as_of = date(2026, 12, 24)

    conn = init_db(db_path)
    upsert_snapshot(
        conn,
        pd.DataFrame([
            {
                "ticker": "300308.SZ",
                "as_of_date": as_of,
                "leg": "China",
                "cohort": "core",
                "layer": "L3",
                "name": "Innolight",
                "price": 420.0,
                "market_cap_usd": 4e10,
                "roe": 0.35,
                "ps_ratio": 12.0,
                "e_score": 88.0,
                "v_score": 45.0,
                "arf": 62.9,
                "decile": 4,
                "froth_flag": False,
                "solvency_stress_flag": False,
                "implied_growth": 0.14,
                "currency": "CNY",
                "fx_rate_usd": 7.2,
            },
            {
                "ticker": "NVDA",
                "as_of_date": as_of,
                "leg": "US",
                "cohort": "core",
                "layer": "L2",
                "name": "NVIDIA",
                "price": 110.0,
                "market_cap_usd": 3e12,
                "roe": 0.90,
                "ps_ratio": 20.0,
                "e_score": 95.0,
                "v_score": 42.0,
                "arf": 63.2,
                "decile": 4,
                "froth_flag": False,
                "solvency_stress_flag": False,
                "implied_growth": 0.12,
                "currency": "USD",
                "fx_rate_usd": 1.0,
            },
        ]),
        as_of,
    )
    upsert_daily_prices(
        conn,
        pd.DataFrame([
            {"ticker": "300308.SZ", "date": as_of, "open": 415.0, "high": 432.0, "low": 412.0, "close": 430.0, "volume": 1000.0},
            {"ticker": "NVDA", "date": as_of, "open": 108.0, "high": 116.0, "low": 107.0, "close": 115.0, "volume": 2000.0},
        ]),
    )
    conn.close()

    ro_conn = duckdb.connect(str(db_path), read_only=True)
    try:
        packet, md = build_exception_packet(ro_conn, as_of=as_of, book_path=book_path, lang="en")
        assert packet["status"] == "ALL_CLEAR"
        assert packet["decision_required"] is False
        assert packet["watchdog_alerts"]["count"] == 0
        assert len(packet["portfolios"]) == 2
        by_id = {p["id"]: p for p in packet["portfolios"]}
        assert by_id["cn_hk_100k"]["nav"] == pytest.approx(103_000.0)
        assert by_id["us_10k"]["nav"] == pytest.approx(10_750.0)
        assert all(p["decision_required"] is False for p in packet["portfolios"])
        assert len(json.dumps(packet)) < 4800  # <1.2K token budget
        assert "🟢 ALL CLEAR" in md
        assert "`cn_hk_100k`" in md
        assert "`us_10k`" in md
    finally:
        ro_conn.close()


def test_exception_packet_critical_breach_and_gcs_emit(tmp_path: Path):
    db_path = tmp_path / "packets_breach.db"
    book_path = _write_test_cio_book(tmp_path / "cio_book.yaml")
    d1, d2 = date(2026, 12, 21), date(2026, 12, 28)

    conn = init_db(db_path)
    upsert_snapshot(
        conn,
        pd.DataFrame([
            {
                "ticker": "300308.SZ",
                "as_of_date": d1,
                "leg": "China",
                "cohort": "core",
                "layer": "L3",
                "name": "Innolight",
                "price": 400.0,
                "market_cap_usd": 4e10,
                "roe": 0.35,
                "ps_ratio": 12.0,
                "arf": 60.0,
                "decile": 4,
                "froth_flag": False,
                "solvency_stress_flag": False,
                "currency": "CNY",
                "fx_rate_usd": 7.2,
            },
            {
                "ticker": "NVDA",
                "as_of_date": d1,
                "leg": "US",
                "cohort": "core",
                "layer": "L2",
                "name": "NVIDIA",
                "price": 100.0,
                "market_cap_usd": 3e12,
                "roe": 0.90,
                "ps_ratio": 20.0,
                "arf": 62.0,
                "decile": 4,
                "froth_flag": False,
                "solvency_stress_flag": False,
                "currency": "USD",
                "fx_rate_usd": 1.0,
            },
        ]),
        d1,
    )
    # On d2, held NVDA suffers solvency stress + ROE collapse -> CRITICAL breach
    upsert_snapshot(
        conn,
        pd.DataFrame([
            {
                "ticker": "300308.SZ",
                "as_of_date": d2,
                "leg": "China",
                "cohort": "core",
                "layer": "L3",
                "name": "Innolight",
                "price": 410.0,
                "market_cap_usd": 4e10,
                "roe": 0.35,
                "ps_ratio": 12.0,
                "arf": 61.0,
                "decile": 4,
                "froth_flag": False,
                "solvency_stress_flag": False,
                "currency": "CNY",
                "fx_rate_usd": 7.2,
            },
            {
                "ticker": "NVDA",
                "as_of_date": d2,
                "leg": "US",
                "cohort": "core",
                "layer": "L2",
                "name": "NVIDIA",
                "price": 85.0,
                "market_cap_usd": 2.5e12,
                "roe": 0.02,
                "ps_ratio": 30.0,
                "arf": 92.0,
                "decile": 1,
                "froth_flag": True,
                "solvency_stress_flag": True,
                "currency": "USD",
                "fx_rate_usd": 1.0,
            },
        ]),
        d2,
    )

    uploaded: list[tuple[str, str]] = []

    def _fake_upload(object_name: str, data: bytes, *, content_type: str = "", cache_control: str = "", bucket_name: str | None = None):
        uploaded.append((object_name, cache_control))
        return 1

    data_dir = tmp_path / "data"
    with patch("arf.packets.storage.upload_bytes", side_effect=_fake_upload):
        emitted = emit_exception_packet(
            conn,
            as_of=d2,
            data_dir=data_dir,
            book_path=book_path,
            upload_gcs=True,
            lang="en",
        )
    conn.close()

    assert emitted["status"] == "CRITICAL_BREACH"
    latest_json_path = Path(emitted["latest_json"])
    latest_md_path = Path(emitted["latest_md"])
    dated_json_path = Path(emitted["dated_json"])
    dated_md_path = Path(emitted["dated_md"])
    assert latest_json_path.is_file()
    assert latest_md_path.is_file()
    assert dated_json_path.is_file()
    assert dated_md_path.is_file()

    payload = json.loads(latest_json_path.read_text(encoding="utf-8"))
    assert payload["status"] == "CRITICAL_BREACH"
    assert payload["decision_required"] is True
    assert payload["watchdog_alerts"]["critical_count"] >= 1
    assert any(t["ticker"] == "NVDA" for t in payload["flag_transitions"]["solvency_entered"])
    assert any(t["ticker"] == "NVDA" for t in payload["flag_transitions"]["froth_entered"])
    us_book = next(p for p in payload["portfolios"] if p["id"] == "us_10k")
    cn_book = next(p for p in payload["portfolios"] if p["id"] == "cn_hk_100k")
    assert us_book["decision_required"] is True
    assert cn_book["decision_required"] is False

    md_text = latest_md_path.read_text(encoding="utf-8")
    assert "🔴 [DECISION REQUIRED]" in md_text
    assert "`NVDA`" in md_text
    assert "INVALIDATE" in md_text
    assert "S-Flag Entered" in md_text
    assert "Froth Entered" in md_text

    assert uploaded == [
        ("packets/latest_brief.json", "no-store"),
        ("packets/latest_brief.md", "no-store"),
        (f"packets/brief_{d2.isoformat()}.json", "no-store"),
        (f"packets/brief_{d2.isoformat()}.md", "no-store"),
    ]


def test_exception_packet_attention_required_on_watchlist_warning(tmp_path: Path):
    """Watchlist canary S-Flag triggers ATTENTION_REQUIRED / [REVIEW REQUIRED]."""
    db_path = tmp_path / "packets_warn.db"
    book_path = tmp_path / "cio_book.yaml"
    book_path.write_text(
        "schema_version: 1\n"
        "portfolios: []\n"
        "watchlist:\n"
        "  - ticker: CRWV\n"
        "    leg: US\n"
        "    thesis: Leveraged neocloud canary\n",
        encoding="utf-8",
    )
    as_of = date(2026, 12, 28)
    conn = init_db(db_path)
    upsert_snapshot(
        conn,
        pd.DataFrame([
            {
                "ticker": "CRWV",
                "as_of_date": as_of,
                "leg": "US",
                "cohort": "watch",
                "layer": "L3",
                "name": "CoreWeave",
                "price": 45.0,
                "market_cap_usd": 2e10,
                "roe": 0.08,
                "ps_ratio": 12.0,
                "arf": 55.0,
                "decile": 5,
                "froth_flag": False,
                "solvency_stress_flag": True,
                "net_debt_to_ebitda": 6.5,
                "interest_coverage": 1.1,
                "currency": "USD",
                "fx_rate_usd": 1.0,
            }
        ]),
        as_of,
    )
    packet, md = build_exception_packet(conn, as_of=as_of, book_path=book_path, lang="en")
    conn.close()

    assert packet["status"] == "ATTENTION_REQUIRED"
    assert packet["decision_required"] is False
    assert packet["watchdog_alerts"]["warning_count"] == 1
    assert "🟡 [REVIEW REQUIRED]" in md
    assert "`CRWV`" in md


def test_query_quant_database_blocks_duckdb_query_and_introspection_bypass(tmp_path: Path):
    """DuckDB query()/query_table()/duckdb_*/current_setting() must be blocked before execution."""
    from arf.agent.tools import query_quant_database

    db_path = tmp_path / "guard.db"
    conn = init_db(db_path)
    conn.close()

    for bad_sql in [
        "SELECT * FROM query('SELECT * FROM read_csv_auto(''/etc/hosts'')')",
        "SELECT * FROM query_table('snapshots')",
        "SELECT * FROM duckdb_settings()",
        "SELECT current_setting('enable_external_access')",
        "SELECT getenv('PATH')",
    ]:
        with pytest.raises(ValueError, match="Disallowed"):
            query_quant_database(bad_sql, db_path=db_path)


def test_query_quant_database_shared_rw_fallback_keeps_external_access_enabled(tmp_path: Path):
    """Fallback onto a shared same-process RW conn must NOT set instance-global enable_external_access=false."""
    from arf.agent.tools import query_quant_database

    db_path = tmp_path / "shared_rw.db"
    other_db_path = tmp_path / "other.db"
    other_conn = duckdb.connect(str(other_db_path))
    other_conn.execute("CREATE TABLE ext_t AS SELECT 42 AS v")
    other_conn.close()

    rw_conn = init_db(db_path)
    try:
        rows = query_quant_database("SELECT ticker FROM snapshots LIMIT 1", db_path=db_path)
        assert isinstance(rows, list)
        # Verify ATTACH still works on the shared RW connection afterward.
        rw_conn.execute(f"ATTACH '{other_db_path}' AS ext_check (READ_ONLY)")
        assert rw_conn.execute("SELECT v FROM ext_check.ext_t").fetchone()[0] == 42
        rw_conn.execute("DETACH ext_check")
    finally:
        rw_conn.close()


def test_connect_db_auto_migrates_standalone_legacy_schema(tmp_path: Path):
    """Standalone legacy DB missing required snapshot columns auto-migrates instead of raising lock error."""
    from arf.agent.tools import _connect_db, query_quant_database

    db_path = tmp_path / "legacy_schema.db"
    conn = duckdb.connect(str(db_path))
    conn.execute("CREATE TABLE snapshots (ticker VARCHAR, as_of_date DATE, leg VARCHAR, arf DOUBLE)")
    conn.execute("INSERT INTO snapshots VALUES ('NVDA', DATE '2026-12-01', 'US', 60.0)")
    conn.close()

    migrated = _connect_db(db_path)
    try:
        cols = {row[0] for row in migrated.execute("DESCRIBE snapshots").fetchall()}
        assert "solvency_stress_flag" in cols
        assert "cohort" in cols
    finally:
        migrated.close()

    rows = query_quant_database("SELECT ticker FROM snapshots LIMIT 1", db_path=db_path)
    assert isinstance(rows, list)


def test_exception_packet_ignores_stale_daily_price_older_than_snapshot(tmp_path: Path):
    """Stale daily_prices bar older than snapshots.as_of_date must not override snapshot price."""
    db_path = tmp_path / "packets_stale_px.db"
    book_path = tmp_path / "cio_book.yaml"
    book_path.write_text(
        "schema_version: 1\n"
        "portfolios:\n"
        "  - id: us_test\n"
        "    name: US Test\n"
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
    snap_date = date(2026, 12, 30)
    conn = init_db(db_path)
    upsert_snapshot(
        conn,
        pd.DataFrame([
            {
                "ticker": "NVDA",
                "as_of_date": snap_date,
                "leg": "US",
                "cohort": "core",
                "layer": "L2",
                "name": "NVIDIA",
                "price": 150.0,
                "market_cap_usd": 3e12,
                "roe": 1.1,
                "ps_ratio": 20.0,
                "arf": 60.0,
                "decile": 5,
                "froth_flag": False,
                "solvency_stress_flag": False,
                "currency": "USD",
                "fx_rate_usd": 1.0,
            }
        ]),
        snap_date,
    )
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
    packet, _ = build_exception_packet(conn, as_of=snap_date, book_path=book_path, lang="en")
    conn.close()

    us_book = next(p for p in packet["portfolios"] if p["id"] == "us_test")
    assert us_book["nav"] == pytest.approx(1000.0)


