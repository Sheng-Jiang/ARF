"""Unit tests for the ARF Autonomous Investment Agent."""
from datetime import date
from unittest.mock import MagicMock, patch

import duckdb
import pandas as pd
import pytest
from pydantic import ValidationError

from arf.agent.radar import (
    _extract_json_payload,
    discover_supply_chain_candidates,
    scan_valuation_anomalies,
)
from arf.agent.schemas import (
    CandidateCompany,
    CIODecisionPacket,
    DecisionAction,
    GateVerdict,
    InvestmentDecisionRecord,
    KillCondition,
    OpportunityCard,
    OpportunityStage,
    ProposalTicket,
    QuantFactorSnapshot,
    WatchdogAlert,
)
from arf.agent.thesis import (
    _confidence_score,
    _has_quantitative_invalidation,
    _text_arguments,
    _text_field,
    compile_investment_decision_record,
    generate_opportunity_card,
)
from arf.agent.tools import (
    _connect_db,
    get_stock_quant_profile,
    query_quant_database,
    search_value_chain_layer,
)
from arf.db import (
    init_db,
    query_candidates,
    query_idrs,
    query_opportunity_states,
    query_theses,
    upsert_snapshot,
)


@pytest.fixture
def agent_test_db(tmp_path):
    db_path = tmp_path / "test_agent_arf.db"
    conn = init_db(db_path)

    # Insert sample snapshot
    as_of = date(2026, 6, 1)
    sample_snapshot = pd.DataFrame([
        {
            "ticker": "NVDA", "as_of_date": as_of, "leg": "US", "layer": "L2",
            "name": "NVIDIA", "price": 120.0, "market_cap_usd": 3e12, "ev_usd": 3e12,
            "revenue_ttm": 1e11, "revenue_yoy_growth": 0.80, "gross_margin": 0.75,
            "roe": 0.90, "free_cash_flow": 5e10, "forward_pe": 28.0, "eps_2yr_cagr": 0.35,
            "revenue_3yr_cagr": 0.30, "ps_ratio": 22.0, "ev_sales": 23.0,
            "ev_sales_5yr_percentile": 55.0, "e_score": 90.0, "v_score": 48.0,
            "arf": 65.7, "decile": 4, "froth_flag": False, "implied_growth": 0.12,
            "implied_growth_gap": -0.05, "policy_premium": False, "data_source": "test",
            "currency": "USD", "fx_rate_usd": 1.0,
        },
        {
            "ticker": "FROTH_CO", "as_of_date": as_of, "leg": "US", "layer": "L4",
            "name": "Froth Corp", "price": 50.0, "market_cap_usd": 2e10, "ev_usd": 2e10,
            "revenue_ttm": 1e8, "revenue_yoy_growth": 0.20, "gross_margin": 0.30,
            "roe": -0.05, "free_cash_flow": -1e7, "forward_pe": 150.0, "eps_2yr_cagr": 0.05,
            "revenue_3yr_cagr": 0.10, "ps_ratio": 45.0, "ev_sales": 46.0,
            "ev_sales_5yr_percentile": 99.0, "e_score": 92.0, "v_score": 95.0,
            "arf": 93.5, "decile": 1, "froth_flag": True, "implied_growth": 0.45,
            "implied_growth_gap": 0.35, "policy_premium": False, "data_source": "test",
            "currency": "USD", "fx_rate_usd": 1.0,
        },
    ])
    upsert_snapshot(conn, sample_snapshot, as_of)

    # Insert technical metrics
    conn.execute("""
        INSERT INTO technical_metrics (
            ticker, as_of_date, technical_score, chip_profit_ratio,
            chip_avg_cost, ma_bullish_alignment, rsi
        ) VALUES 
        ('NVDA', '2026-06-01', 82.0, 0.88, 105.0, TRUE, 62.0),
        ('FROTH_CO', '2026-06-01', 35.0, 0.15, 68.0, FALSE, 41.0)
    """)
    conn.commit()
    conn.close()
    return db_path


def test_get_stock_quant_profile(agent_test_db):
    profile = get_stock_quant_profile("NVDA", date(2026, 6, 1), db_path=agent_test_db)
    assert profile is not None
    assert profile["ticker"] == "NVDA"
    assert profile["decile"] == 4
    assert profile["roe"] == 0.90
    assert profile["technical_score"] == 82.0
    assert profile["chip_profit_ratio"] == 0.88
    assert profile["ma_bullish"] is True


def test_query_quant_database_security_guards(agent_test_db):
    # Valid query
    rows = query_quant_database("SELECT ticker, arf FROM snapshots ORDER BY arf DESC", db_path=agent_test_db)
    assert len(rows) == 2
    assert rows[0]["ticker"] == "FROTH_CO"

    # Block non-SELECT
    with pytest.raises(ValueError, match="Only SELECT queries are permitted"):
        query_quant_database("INSERT INTO snapshots (ticker) VALUES ('FAIL')", db_path=agent_test_db)

    with pytest.raises(ValueError, match="Disallowed DDL/DML keyword"):
        query_quant_database("SELECT * FROM snapshots; DROP TABLE snapshots;", db_path=agent_test_db)


def test_search_value_chain_layer(agent_test_db):
    l2_rows = search_value_chain_layer("L2", db_path=agent_test_db)
    assert len(l2_rows) == 1
    assert l2_rows[0]["ticker"] == "NVDA"

    l4_rows = search_value_chain_layer("L4", leg="US", db_path=agent_test_db)
    assert len(l4_rows) == 1
    assert l4_rows[0]["ticker"] == "FROTH_CO"


def test_scan_valuation_anomalies(agent_test_db):
    anomalies = scan_valuation_anomalies(date(2026, 6, 1), db_path=agent_test_db)
    
    # NVDA: E_score=90, V_score=48, decile=4, ROE=0.90 -> GARP Opportunity
    garp = anomalies["garp_opportunities"]
    assert len(garp) == 1
    assert garp[0]["ticker"] == "NVDA"

    # FROTH_CO: froth_flag=True -> Froth Warning
    froth = anomalies["froth_warnings"]
    assert len(froth) == 1
    assert froth[0]["ticker"] == "FROTH_CO"

    # NVDA: ma_bullish=True, chip_profit_ratio=0.88, technical_score=82 -> Technical Breakout
    breakouts = anomalies["technical_breakouts"]
    assert len(breakouts) == 1
    assert breakouts[0]["ticker"] == "NVDA"


def test_thesis_text_and_invalidation_normalization():
    text, parts = _text_arguments([" Demand stays strong. ", "", "Margin support."], "fallback")
    assert text == "Demand stays strong.\n\nMargin support."
    assert parts == ["Demand stays strong.", "Margin support."]
    assert _text_arguments(None, "No bull case provided.") == (
        "No bull case provided.",
        ["No bull case provided."],
    )
    assert _has_quantitative_invalidation("Gross margin compresses below 70%")
    assert not _has_quantitative_invalidation("no invalidation set")
    assert not _has_quantitative_invalidation("Risks exist")
    assert not _has_quantitative_invalidation("Sentiment drops ahead of the 2027 guide")
    assert _has_quantitative_invalidation("Gross margin compression is below 70 percent")
    assert _text_arguments(["Moat", None, ["bad"]], "fallback")[1] == ["Moat"]
    assert _text_field(["Forward P/E < 26", "ARF D4-D6"]) == "Forward P/E < 26\n\nARF D4-D6"
    assert _confidence_score(None) == 50.0
    assert _confidence_score("82.5") == 82.5
    assert _extract_json_payload('[{"thesis_type":"garp_value"}]') == {}


def test_generate_opportunity_card_mock(agent_test_db):
    mock_response = MagicMock()
    mock_response.text = """
    {
      "thesis_type": "garp_value",
      "title": "NVIDIA: Blackwell Ramp and Superior Capital Returns",
      "bull_case": "Unmatched 90% ROE and software moat with CUDA ecosystem.",
      "bear_case": "ASIC alternatives and potential hyperscaler capex moderation.",
      "synthesis": "Compelling risk/reward in decile D4 with multiple de-rating.",
      "valuation_entry_zone": "Forward P/E < 30",
      "invalidation_criteria": "Gross margin compresses below 70%",
      "confidence_score": 88.0,
      "catalysts": ["Q2 Earnings Report", "Blackwell shipment inflection"]
    }
    """
    mock_response.candidates = []

    with patch("google.genai.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.models.generate_content.return_value = mock_response

        card = generate_opportunity_card(
            "NVDA",
            date(2026, 6, 1),
            api_key="fake_test_key",
            db_path=agent_test_db,
            persist=True,
        )

        assert card.ticker == "NVDA"
        assert card.thesis_type == "garp_value"
        assert card.confidence_score == 88.0
        assert card.quant_profile.roe == 0.90
        assert card.idr_id is not None
        assert card.idr_id.startswith("idr_nvda_")
        assert card.model == "gemini-3.8-flash"

        # Verify client called with model
        call_kwargs = mock_client.models.generate_content.call_args[1]
        assert "gemini" in call_kwargs["model"]

        # Verify DuckDB has both thesis, IDR, and opportunity state
        conn = init_db(agent_test_db)
        try:
            idr_df = query_idrs(conn, ticker="NVDA")
            assert len(idr_df) == 1
            assert idr_df.iloc[0]["idr_id"] == card.idr_id
            assert idr_df.iloc[0]["gate_verdict"] == "PASSED"
            assert idr_df.iloc[0]["recommended_action"] == "BUY_ZONE"

            thesis_df = query_theses(conn, ticker="NVDA")
            assert len(thesis_df) == 1
            assert thesis_df.iloc[0]["idr_id"] == card.idr_id
            assert thesis_df.iloc[0]["gate_verdict"] == "PASSED"

            st_df = query_opportunity_states(conn, stage="thesis_formulated")
            assert len(st_df) == 1
            assert st_df.iloc[0]["ticker"] == "NVDA"
            assert st_df.iloc[0]["latest_idr_id"] == card.idr_id
        finally:
            conn.close()


def test_compile_investment_decision_record_g3_gates(agent_test_db):
    """Test outside-model G3 risk gate verdicts on various scenarios."""
    mock_response = MagicMock()
    mock_response.candidates = []

    with patch("google.genai.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.models.generate_content.return_value = mock_response

        # Scenario 1: Froth bubble block
        mock_response.text = """
        {
          "thesis_type": "long_opportunity",
          "title": "PLTR: AI Growth Acceleration",
          "bull_case": "High momentum and government enterprise contracts.",
          "bear_case": "Extreme multiple stretch.",
          "synthesis": "High valuation risk.",
          "valuation_entry_zone": "Forward P/E < 50",
          "invalidation_criteria": "Gross margin compresses below 70%",
          "confidence_score": 70.0,
          "catalysts": ["Earnings"]
        }
        """
        # FROTH_CO has froth_flag=True in agent_test_db fixture!
        card, idr = compile_investment_decision_record(
            "FROTH_CO",
            date(2026, 6, 1),
            api_key="fake_test_key",
            db_path=agent_test_db,
            persist=False,
        )
        assert idr.froth_flag is True
        assert idr.gate_verdict == GateVerdict.BLOCKED_FROTH
        assert idr.recommended_action == DecisionAction.AVOID_FROTH
        assert "froth-flagged" in idr.gate_details

        # Scenario 2: Missing / insufficient invalidation criteria
        mock_response.text = """
        {
          "thesis_type": "long_opportunity",
          "title": "NVDA: Good stock",
          "bull_case": "GPU demand.",
          "bear_case": "Risks.",
          "synthesis": "Good.",
          "valuation_entry_zone": "Any",
          "invalidation_criteria": "none",
          "confidence_score": 60.0,
          "catalysts": []
        }
        """
        card, idr = compile_investment_decision_record(
            "NVDA",
            date(2026, 6, 1),
            api_key="fake_test_key",
            db_path=agent_test_db,
            persist=False,
        )
        assert idr.gate_verdict == GateVerdict.BLOCKED_INSUFFICIENT_CRITERIA
        assert idr.recommended_action == DecisionAction.MONITOR

        # Scenario 3: Passed GARP with strong ROE
        mock_response.text = """
        {
          "thesis_type": "garp_value",
          "title": "NVDA: Blackwell Inflection",
          "bull_case": "Moat and 90% ROE.",
          "bear_case": "Hyperscaler capex.",
          "synthesis": "Asymmetric upside.",
          "valuation_entry_zone": "Forward P/E < 30",
          "invalidation_criteria": "Gross margin compresses below 70%",
          "confidence_score": 90.0,
          "catalysts": ["Blackwell launch"]
        }
        """
        card, idr = compile_investment_decision_record(
            "NVDA",
            date(2026, 6, 1),
            api_key="fake_test_key",
            db_path=agent_test_db,
            persist=False,
        )
        assert idr.gate_verdict == GateVerdict.PASSED
        assert idr.recommended_action == DecisionAction.BUY_ZONE
        assert idr.stage == OpportunityStage.THESIS_FORMULATED



def test_compile_investment_decision_record_blocks_solvency_stress(agent_test_db):
    """A solvency-stressed high-ROE name must be blocked under G3b and must
    not receive BUY_ZONE (the S-Flag lives on the quant profile)."""
    conn = init_db(agent_test_db)
    conn.execute(
        "UPDATE snapshot_revisions SET solvency_stress_flag = TRUE "
        "WHERE ticker = 'NVDA'"
    )
    conn.commit()
    conn.close()

    profile = get_stock_quant_profile("NVDA", date(2026, 6, 1), db_path=agent_test_db)
    assert profile is not None
    assert profile["solvency_stress_flag"] is True

    mock_response = MagicMock()
    mock_response.candidates = []
    mock_response.text = """
    {
      "thesis_type": "garp_value",
      "title": "NVIDIA: Blackwell Inflection",
      "bull_case": "Moat and 90% ROE.",
      "bear_case": "Hyperscaler capex.",
      "synthesis": "Asymmetric upside.",
      "valuation_entry_zone": "Forward P/E < 30",
      "invalidation_criteria": "Gross margin compresses below 70%",
      "confidence_score": 90.0,
      "catalysts": ["Blackwell launch"]
    }
    """

    with patch("google.genai.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.models.generate_content.return_value = mock_response

        card, idr = compile_investment_decision_record(
            "NVDA",
            date(2026, 6, 1),
            api_key="fake_test_key",
            db_path=agent_test_db,
            persist=False,
        )

    assert idr.gate_verdict == GateVerdict.BLOCKED_SOLVENCY
    assert idr.recommended_action == DecisionAction.MONITOR
    assert idr.observed_metrics is not None
    assert idr.observed_metrics.solvency_stress_flag is True
    assert card.quant_profile.solvency_stress_flag is True


def test_compile_idr_without_technical_metrics(agent_test_db):
    """A ticker with no technical_metrics row must still compile an IDR.

    get_stock_quant_profile LEFT JOINs technical_metrics, so ma_bullish comes
    back NULL for names without technical coverage (e.g. new HK IPOs).
    """
    conn = init_db(agent_test_db)
    conn.execute("DELETE FROM technical_metrics WHERE ticker = 'NVDA'")
    conn.commit()
    conn.close()

    mock_response = MagicMock()
    mock_response.candidates = []
    mock_response.text = """
    {
      "thesis_type": "garp_value",
      "title": "NVIDIA: Blackwell Ramp",
      "bull_case": "Unmatched 90% ROE and software moat.",
      "bear_case": "Hyperscaler capex moderation.",
      "synthesis": "Asymmetric risk/reward.",
      "valuation_entry_zone": "Forward P/E < 30",
      "invalidation_criteria": "Gross margin compresses below 70%",
      "confidence_score": 80.0,
      "catalysts": []
    }
    """

    with patch("google.genai.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.models.generate_content.return_value = mock_response

        card, idr = compile_investment_decision_record(
            "NVDA",
            date(2026, 6, 1),
            api_key="fake_test_key",
            db_path=agent_test_db,
            persist=False,
        )

    assert card.quant_profile is not None
    assert card.quant_profile.ma_bullish is False
    assert card.quant_profile.technical_score is None
    assert idr.observed_metrics is not None
    assert idr.observed_metrics.ma_bullish is False


def test_discover_supply_chain_candidates_mock(agent_test_db):
    mock_response = MagicMock()
    mock_response.text = """
    {
      "theme": "liquid cooling",
      "candidates": [
        {
          "ticker": "VRT",
          "name": "Vertiv Holdings",
          "leg": "US",
          "layer": "L1",
          "pure_play_est": 45.0,
          "supply_role": "Liquid cooling cold plates and CDI units",
          "key_customers": ["NVIDIA", "Microsoft"],
          "notes": "Leading thermal provider for GB200 racks"
        }
      ]
    }
    """

    with patch("google.genai.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.models.generate_content.return_value = mock_response

        cands = discover_supply_chain_candidates(
            "liquid cooling",
            api_key="fake_key",
            db_path=agent_test_db,
            stage_to_db=True,
        )

        assert len(cands) == 1
        assert cands[0].ticker == "VRT"
        assert cands[0].layer == "L1"

        # Verify GenerateContentConfig did not pass response_mime_type with tools
        # (Gemini API forbids response_mime_type="application/json" when tools are present)
        call_kwargs = mock_client.models.generate_content.call_args.kwargs
        config = call_kwargs["config"]
        assert getattr(config, "response_mime_type", None) is None
        assert len(config.tools) == 1

        # Verify staged in candidate_pool
        conn = init_db(agent_test_db)
        staged_df = query_candidates(conn)
        conn.close()
        assert len(staged_df) == 1
        assert staged_df.iloc[0]["ticker"] == "VRT"


def test_extract_json_payload_formats():
    from arf.agent.radar import _extract_json_payload

    # Direct JSON
    assert _extract_json_payload('{"key": "val"}') == {"key": "val"}

    # Markdown fenced
    assert _extract_json_payload('```json\n{"candidates": [1, 2]}\n```') == {"candidates": [1, 2]}

    # Markdown with conversational intro and outro
    chat_resp = "Here are the top companies:\n```json\n{\"candidates\": [{\"ticker\": \"COHR\"}]}\n```\nEnjoy!"
    assert _extract_json_payload(chat_resp) == {"candidates": [{"ticker": "COHR"}]}

    # Invalid / empty string
    assert _extract_json_payload("") == {}
    assert _extract_json_payload("not json at all") == {}


def test_connect_db_concurrency_with_open_app_connection(agent_test_db):
    """Simulate Streamlit holding a cached read-write connection while agent tools connect.
    
    Verifies that _connect_db avoids DuckDB configuration conflict exceptions.
    """
    app_conn = duckdb.connect(str(agent_test_db), read_only=False)
    try:
        # Direct _connect_db call
        c = _connect_db(agent_test_db)
        c.close()

        # Tool call while app connection is active in the same process
        profile = get_stock_quant_profile("NVDA", date(2026, 6, 1), db_path=agent_test_db)
        assert profile is not None
        assert profile["ticker"] == "NVDA"

        # Safe SQL query call
        rows = query_quant_database("SELECT COUNT(*) AS cnt FROM snapshots", db_path=agent_test_db)
        assert len(rows) == 1
        assert rows[0]["cnt"] == 2
    finally:
        app_conn.close()


def test_agent_schema_models_preserve_docstrings_and_forbid_extra_fields():
    models = (
        KillCondition,
        CandidateCompany,
        QuantFactorSnapshot,
        InvestmentDecisionRecord,
        OpportunityCard,
        WatchdogAlert,
        ProposalTicket,
        CIODecisionPacket,
    )
    assert all(model.__doc__ for model in models)

    with pytest.raises(ValidationError):
        CandidateCompany(ticker="TEST", unexpected_field=True)


def test_connect_db_does_not_migrate_read_only_legacy_database(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.duckdb"
    connection = MagicMock()

    def connect(_path, read_only=False):
        if not read_only:
            raise duckdb.ConnectionException("database is locked")
        return connection

    monkeypatch.setattr("arf.agent.tools.duckdb.connect", connect)
    monkeypatch.setattr(
        "arf.agent.tools.init_db",
        lambda _path: pytest.fail("must not attempt read-write migration"),
    )

    with pytest.raises(RuntimeError, match="opened read-only"):
        _connect_db(db_path)
    connection.close.assert_called_once()
