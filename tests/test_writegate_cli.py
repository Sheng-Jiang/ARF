"""Unit and end-to-end tests for ADR-003 Package B: WriteGate CLIs & Portfolio Policy."""

from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from arf import book_cli, diligence_cli, storage
from arf.agent import cio_loop
from arf.cio_book import (
    DEFAULT_CIO_BOOK_PATH,
    evaluate_portfolio_mtm,
    evaluate_portfolio_policy,
    get_portfolio,
    load_cio_book,
)
from arf.db import (
    init_db,
    query_diligence_assessments,
    upsert_daily_prices,
    upsert_snapshot,
)
from arf.diligence import load_scorecards

# ── 1. Portfolio Policy Promotion (evaluate_portfolio_policy) ────────────────


def test_evaluate_portfolio_policy_empty_and_healthy():
    empty_res = evaluate_portfolio_policy(pd.DataFrame())
    assert empty_res["passed"] is True
    assert empty_res["has_veto"] is False
    assert empty_res["l1_l3_weight"] == 0.0
    assert empty_res["l4_l5_weight"] == 0.0
    assert empty_res["max_single_weight"] == 0.0
    assert empty_res["max_cluster_weight"] == 0.0
    assert empty_res["warnings"] == []
    assert empty_res["vetoes"] == []

    healthy = pd.DataFrame([
        {"ticker": "NVDA", "layer": "L2", "weight_pct": 0.18, "froth_flag": False, "solvency_stress_flag": False},
        {"ticker": "MU", "layer": "L2", "weight_pct": 0.16, "froth_flag": False, "solvency_stress_flag": False},
        {"ticker": "AVGO", "layer": "L2", "weight_pct": 0.16, "froth_flag": False, "solvency_stress_flag": False},
        {"ticker": "TSM", "layer": "L2", "weight_pct": 0.10, "froth_flag": False, "solvency_stress_flag": False},
        {"ticker": "VRT", "layer": "L3", "weight_pct": 0.12, "froth_flag": False, "solvency_stress_flag": False},
        {"ticker": "GOOGL", "layer": "L5", "weight_pct": 0.18, "froth_flag": False, "solvency_stress_flag": False},
        {"ticker": "ORCL", "layer": "L5", "weight_pct": 0.06, "froth_flag": False, "solvency_stress_flag": False},
    ])
    res = evaluate_portfolio_policy(healthy)
    assert res["l1_l3_weight"] == pytest.approx(0.72)
    assert res["l4_l5_weight"] == pytest.approx(0.24)
    assert res["max_single_weight"] == pytest.approx(0.18)
    assert res["max_single_ticker"] in {"NVDA", "GOOGL"}
    # GOOGL (0.18) + ORCL (0.06) = 0.24 cloud_hyperscalers <= 0.30
    assert res["max_cluster_name"] == "cloud_hyperscalers"
    assert res["max_cluster_weight"] == pytest.approx(0.24)
    assert res["warnings"] == []
    assert res["vetoes"] == []
    assert res["passed"] is True


def test_evaluate_portfolio_policy_detects_subfactor_cluster_bounds_and_vetoes(tmp_path: Path):
    # Two optical modules (18% + 20% = 38% > 30%) + L4-L5 > 30% + Froth & S-Flag vetoes
    positions = pd.DataFrame([
        {"ticker": "300308.SZ", "layer": "L3", "weight_pct": 0.18, "froth_flag": False, "solvency_stress_flag": False},
        {"ticker": "300502.SZ", "layer": "L3", "weight_pct": 0.20, "froth_flag": False, "solvency_stress_flag": False},
        {"ticker": "688256.SH", "layer": "L2", "weight_pct": 0.10, "froth_flag": True, "solvency_stress_flag": False},
        {"ticker": "CRWV", "layer": "L3", "weight_pct": 0.08, "froth_flag": False, "solvency_stress_flag": True},
        {"ticker": "0700.HK", "layer": "L5", "weight_pct": 0.35, "froth_flag": False, "solvency_stress_flag": False},
    ])
    res = evaluate_portfolio_policy(positions)
    # L1-L3 = 0.18 + 0.20 + 0.10 + 0.08 = 0.56 (< 0.60 -> L1_L3_BAND)
    # L4-L5 = 0.35 (> 0.30 -> L4_L5_CAP)
    # Single = 0700.HK 0.35 (> 0.30 -> SINGLE_POSITION_CAP)
    # Cluster = optical_interconnect 0.38 (> 0.30 -> SUBFACTOR_CLUSTER_CAP)
    assert res["l1_l3_weight"] == pytest.approx(0.56)
    assert res["l4_l5_weight"] == pytest.approx(0.35)
    assert res["max_single_ticker"] == "0700.HK"
    assert res["max_single_weight"] == pytest.approx(0.35)
    assert res["subfactor_clusters"]["optical_interconnect"] == pytest.approx(0.38)
    assert res["max_cluster_name"] == "optical_interconnect"
    assert res["max_cluster_weight"] == pytest.approx(0.38)

    warn_codes = {w["code"] for w in res["warnings"]}
    assert warn_codes == {
        "L1_L3_BAND",
        "L4_L5_CAP",
        "SINGLE_POSITION_CAP",
        "SUBFACTOR_CLUSTER_CAP",
    }
    veto_pairs = {(v["ticker"], v["code"]) for v in res["vetoes"]}
    assert veto_pairs == {
        ("688256.SH", "FROTH_VETO"),
        ("CRWV", "SOLVENCY_VETO"),
    }
    assert res["has_veto"] is True
    assert res["passed"] is False

    # Custom universe.yaml: real theme tags aggregate while umbrella tags (eu_chokepoint, private_watch) are skipped
    custom_universe = tmp_path / "universe.yaml"
    custom_universe.write_text(
        """
- ticker: ALPHA
  name: Alpha Co
  leg: US
  layer: L2
  themes: [silicon_photonics, eu_chokepoint]
- ticker: BETA
  name: Beta Co
  leg: US
  layer: L3
  themes: [silicon_photonics, private_watch]
- ticker: GAMMA
  name: Gamma Co
  leg: US
  layer: L1
  themes: [eu_chokepoint]
""",
        encoding="utf-8",
    )
    themed_pos = pd.DataFrame([
        {"ticker": "ALPHA", "layer": "—", "weight_pct": 0.22, "froth_flag": False, "solvency_stress_flag": False},
        {"ticker": "BETA", "layer": "—", "weight_pct": 0.19, "froth_flag": False, "solvency_stress_flag": False},
        {"ticker": "GAMMA", "layer": "—", "weight_pct": 0.25, "froth_flag": False, "solvency_stress_flag": False},
    ])
    themed_res = evaluate_portfolio_policy(themed_pos, universe_path=custom_universe)
    # Missing "—" layers resolved from custom_universe (L2 + L3 + L1 = 0.66 inside 60-75%)
    assert themed_res["l1_l3_weight"] == pytest.approx(0.66)
    assert "eu_chokepoint" not in themed_res["subfactor_clusters"]
    assert "private_watch" not in themed_res["subfactor_clusters"]
    assert themed_res["max_cluster_name"] == "silicon_photonics"
    assert themed_res["max_cluster_weight"] == pytest.approx(0.41)
    assert [w["code"] for w in themed_res["warnings"]] == ["SUBFACTOR_CLUSTER_CAP"]


# ── 2. arf-book WriteGate CLI (status, plan, apply) ──────────────────────────


def _seed_writegate_db(db_path: Path) -> Path:
    conn = init_db(db_path)
    as_of = date(2026, 12, 30)
    upsert_snapshot(
        conn,
        pd.DataFrame([
            {
                "ticker": "NVDA", "as_of_date": as_of, "leg": "US", "cohort": "core",
                "layer": "L2", "name": "NVIDIA", "price": 150.0, "market_cap_usd": 3.5e12,
                "free_cash_flow": 7e10, "roe": 1.10, "ps_ratio": 22.0, "e_score": 95.0,
                "v_score": 48.0, "arf": 67.5, "decile": 4, "froth_flag": False,
                "solvency_stress_flag": False, "eps_2yr_cagr": 0.35,
                "revenue_yoy_growth": 0.70, "implied_growth": 0.14,
                "currency": "USD", "fx_rate_usd": 1.0,
            },
            {
                "ticker": "TSM", "as_of_date": as_of, "leg": "US", "cohort": "core",
                "layer": "L2", "name": "TSMC", "price": 370.0, "market_cap_usd": 1.1e12,
                "free_cash_flow": 4e10, "roe": 0.42, "ps_ratio": 10.0, "e_score": 85.0,
                "v_score": 38.0, "arf": 56.8, "decile": 5, "froth_flag": False,
                "solvency_stress_flag": False, "eps_2yr_cagr": 0.25,
                "revenue_yoy_growth": 0.32, "implied_growth": 0.10,
                "currency": "USD", "fx_rate_usd": 1.0,
            },
            {
                "ticker": "ORCL", "as_of_date": as_of, "leg": "US", "cohort": "core",
                "layer": "L5", "name": "Oracle", "price": 130.0, "market_cap_usd": 3.6e11,
                "free_cash_flow": 1.2e10, "roe": 0.32, "ps_ratio": 6.5, "e_score": 70.0,
                "v_score": 42.0, "arf": 54.2, "decile": 5, "froth_flag": False,
                "solvency_stress_flag": False, "eps_2yr_cagr": 0.16,
                "revenue_yoy_growth": 0.14, "implied_growth": 0.09,
                "currency": "USD", "fx_rate_usd": 1.0,
            },
            {
                "ticker": "ANET", "as_of_date": as_of, "leg": "US", "cohort": "core",
                "layer": "L3", "name": "Arista", "price": 110.0, "market_cap_usd": 1.3e11,
                "free_cash_flow": 4e9, "roe": 0.34, "ps_ratio": 15.0, "e_score": 82.0,
                "v_score": 46.0, "arf": 61.4, "decile": 4, "froth_flag": False,
                "solvency_stress_flag": False, "eps_2yr_cagr": 0.22,
                "revenue_yoy_growth": 0.24, "implied_growth": 0.11,
                "currency": "USD", "fx_rate_usd": 1.0,
            },
            {
                "ticker": "PLTR", "as_of_date": as_of, "leg": "US", "cohort": "core",
                "layer": "L5", "name": "Palantir", "price": 85.0, "market_cap_usd": 1.9e11,
                "free_cash_flow": 8e8, "roe": 0.06, "ps_ratio": 68.0, "e_score": 90.0,
                "v_score": 96.0, "arf": 93.0, "decile": 1, "froth_flag": True,
                "solvency_stress_flag": False, "eps_2yr_cagr": 0.20,
                "revenue_yoy_growth": 0.28, "implied_growth": 0.42,
                "currency": "USD", "fx_rate_usd": 1.0,
            },
            {
                "ticker": "CRWV", "as_of_date": as_of, "leg": "US", "cohort": "newcomer",
                "layer": "L3", "name": "CoreWeave", "price": 42.0, "market_cap_usd": 2.1e10,
                "free_cash_flow": -2e9, "roe": -0.18, "ps_ratio": 6.0, "e_score": 85.0,
                "v_score": 80.0, "arf": 82.5, "decile": 2, "froth_flag": False,
                "solvency_stress_flag": True, "net_debt_to_ebitda": 11.5,
                "interest_coverage": -0.2, "eps_2yr_cagr": 0.30,
                "revenue_yoy_growth": 0.90, "implied_growth": 0.25,
                "currency": "USD", "fx_rate_usd": 1.0,
            },
            {
                "ticker": "300308.SZ", "as_of_date": as_of, "leg": "China", "cohort": "core",
                "layer": "L3", "name": "InnoLight", "price": 455.0, "market_cap_usd": 2.5e10,
                "free_cash_flow": 8e9, "roe": 0.36, "ps_ratio": 7.2, "e_score": 92.0,
                "v_score": 35.0, "arf": 56.7, "decile": 5, "froth_flag": False,
                "solvency_stress_flag": False, "eps_2yr_cagr": 0.35,
                "revenue_yoy_growth": 0.55, "implied_growth": 0.12,
                "currency": "CNY", "fx_rate_usd": 7.20,
            },
            {
                "ticker": "0700.HK", "as_of_date": as_of, "leg": "China", "cohort": "core",
                "layer": "L5", "name": "Tencent", "price": 395.0, "market_cap_usd": 4.8e11,
                "free_cash_flow": 1.8e11, "roe": 0.24, "ps_ratio": 5.4, "e_score": 72.0,
                "v_score": 30.0, "arf": 46.5, "decile": 6, "froth_flag": False,
                "solvency_stress_flag": False, "eps_2yr_cagr": 0.15,
                "revenue_yoy_growth": 0.11, "implied_growth": 0.08,
                "currency": "HKD", "fx_rate_usd": 7.80,
            },
            {
                "ticker": "1347.HK", "as_of_date": as_of, "leg": "China", "cohort": "core",
                "layer": "L2", "name": "Hua Hong", "price": 24.0, "market_cap_usd": 5.2e9,
                "free_cash_flow": 2e9, "roe": 0.14, "ps_ratio": 2.4, "e_score": 55.0,
                "v_score": 32.0, "arf": 42.0, "decile": 6, "froth_flag": False,
                "solvency_stress_flag": False, "eps_2yr_cagr": 0.14,
                "revenue_yoy_growth": 0.12, "implied_growth": 0.07,
                "currency": "HKD", "fx_rate_usd": 7.80,
            },
        ]),
        as_of,
    )
    conn.execute(
        """
        INSERT INTO daily_prices (ticker, date, open, high, low, close, volume)
        VALUES
            ('ORCL', '2026-12-30', 132.0, 136.0, 131.0, 135.0, 1000000),
            ('ANET', '2026-12-30', 109.0, 113.0, 108.0, 112.0, 800000)
        """
    )
    conn.commit()
    conn.close()
    return db_path


def test_arf_book_status_json_and_missing_db_fallback(tmp_path: Path, capsys):
    book_copy = tmp_path / "cio_book.yaml"
    shutil.copy2(DEFAULT_CIO_BOOK_PATH, book_copy)
    missing_db = tmp_path / "absent.db"

    rc = book_cli.main([
        "status",
        "--book", str(book_copy),
        "--db", str(missing_db),
        "--format", "json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["portfolios"]) == 2
    ids = {p["summary"]["portfolio_id"] for p in payload["portfolios"]}
    assert ids == {"cn_hk_100k", "us_10k"}
    # Even without arf.db, universe.yaml resolves layers & sub-factors accurately!
    cn_entry = next(p for p in payload["portfolios"] if p["summary"]["portfolio_id"] == "cn_hk_100k")
    assert cn_entry["policy"]["max_cluster_name"] == "optical_interconnect"
    assert cn_entry["policy"]["max_cluster_weight"] > 0.30

    # Table output for single portfolio with live DB
    db_path = _seed_writegate_db(tmp_path / "arf.db")
    rc_table = book_cli.main([
        "status",
        "--portfolio", "us_10k",
        "--book", str(book_copy),
        "--db", str(db_path),
        "--format", "table",
    ])
    assert rc_table == 0
    table_out = capsys.readouterr().out
    assert "us_10k" in table_out
    assert "Policy: L1-L3=" in table_out


def test_arf_book_plan_and_apply_same_currency_rotation(tmp_path: Path, monkeypatch):
    book_copy = tmp_path / "cio_book.yaml"
    shutil.copy2(DEFAULT_CIO_BOOK_PATH, book_copy)
    original_bytes = book_copy.read_bytes()
    db_path = _seed_writegate_db(tmp_path / "arf.db")
    plan_path = tmp_path / "proposals" / "us_rot.plan.json"

    # Pass BUY before SELL on CLI: WriteGate must execute SELL first so sale proceeds fund BUY!
    # us_10k starts with cash=371.66, ORCL=5 sh @ cost 120.98, TSM=3 sh @ cost 358.04.
    # SELL 5 ORCL (daily_prices close = 135.00 -> proceeds = 675.00, cost = 604.90, realized = +70.10)
    # Available cash after SELL = 371.66 + 675.00 = 1046.66.
    # BUY 5 ANET (daily_prices close = 112.00 -> cost = 560.00) + BUY 1 TSM @ 380.00 (add to existing!)
    # Remaining cash = 1046.66 - 560.00 - 380.00 = 106.66.
    rc_plan = book_cli.main([
        "plan",
        "--portfolio", "us_10k",
        "--trade", "BUY:ANET:5",
        "--trade", "BUY:TSM:1@380.00",
        "--trade", "SELL:ORCL:5",
        "--as-of", "2026-12-30",
        "--rationale", "Rotate ORCL into ANET Ethernet fabric and add TSM CoWoS.",
        "--book", str(book_copy),
        "--db", str(db_path),
        "--out", str(plan_path),
    ])
    assert rc_plan == 0

    # Stage 4 guarantee: `plan` NEVER mutates cio_book.yaml!
    assert book_copy.read_bytes() == original_bytes
    assert plan_path.exists()
    md_path = plan_path.with_suffix(".md")
    assert md_path.exists()
    md_text = md_path.read_text(encoding="utf-8")
    assert "Before -> After Holdings Diff" in md_text
    assert "Zero-LLM Capital Conservation Proof" in md_text

    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    assert plan["portfolio_id"] == "us_10k"
    assert plan["has_hard_veto"] is False
    assert [t["action"] for t in plan["trades"]] == ["SELL", "BUY", "BUY"]
    assert plan["trades"][0]["realized_pnl"] == pytest.approx(70.10, abs=0.01)
    assert plan["post_summary"]["cash_reserve"] == pytest.approx(106.66, abs=0.02)
    assert plan["post_summary"]["realized_pnl"] == pytest.approx(70.10, abs=0.01)

    # Verify --publish-gcs integration during apply
    uploaded: dict[str, object] = {}

    def _fake_upload_bytes(object_name, data, **kwargs):
        uploaded["object_name"] = object_name
        uploaded["data"] = data
        uploaded["kwargs"] = kwargs
        return 42

    monkeypatch.setattr(storage, "upload_bytes", _fake_upload_bytes)

    rc_apply = book_cli.main([
        "apply",
        str(plan_path),
        "--book", str(book_copy),
        "--publish-gcs",
        "--bucket", "test-arf-bucket",
    ])
    assert rc_apply == 0
    assert uploaded["object_name"] == "config/cio_book.yaml"
    assert uploaded["data"] == book_copy.read_bytes()

    # Round-trip load_cio_book() validation + weighted-average cost basis check
    reloaded = load_cio_book(book_copy)
    assert reloaded is not None
    us_book = get_portfolio(reloaded, "us_10k")
    assert us_book is not None
    assert us_book.cash_reserve == pytest.approx(106.66, abs=0.02)
    assert us_book.realized_pnl == pytest.approx(70.10, abs=0.01)

    by_tk = {h.ticker: h for h in us_book.holdings}
    assert "ORCL" not in by_tk
    assert by_tk["ANET"].shares == pytest.approx(5.0)
    assert by_tk["ANET"].cost_basis == pytest.approx(112.0)
    # TSM weighted average: (3 * 358.04 + 1 * 380.00) / 4 = 1454.12 / 4 = 363.53
    assert by_tk["TSM"].shares == pytest.approx(4.0)
    assert by_tk["TSM"].cost_basis == pytest.approx(363.53, abs=1e-4)

    # Reverse-replay prior to 2026-12-30 restores exact original $10,000 inception book!
    pre_mtm = evaluate_portfolio_mtm(us_book, pd.DataFrame(), as_of=date(2026, 12, 28))
    assert "ORCL" in set(pre_mtm["positions"]["ticker"])
    assert "ANET" not in set(pre_mtm["positions"]["ticker"])
    assert pre_mtm["summary"]["cash_reserve"] == pytest.approx(371.66, abs=0.02)
    assert pre_mtm["summary"]["nav"] == pytest.approx(10_000.00, abs=0.05)


def test_arf_book_cross_currency_hkd_in_cny_book_math_and_replay(tmp_path: Path):
    book_copy = tmp_path / "cio_book.yaml"
    shutil.copy2(DEFAULT_CIO_BOOK_PATH, book_copy)
    db_path = _seed_writegate_db(tmp_path / "arf.db")
    plan_path = tmp_path / "cn_hk_fx.plan.json"

    # cn_hk_100k (base CNY) holds 50 sh 0700.HK @ 349.40 HKD, cost_fx_rate=0.85555,
    # cash_reserve=6031.74 CNY, realized_pnl=-1136.00 CNY.
    # Step 1: SELL 20 sh 0700.HK @ 400.00 HKD at execution FX 0.90000 (HKD->CNY):
    #   proceeds_base = 20 * 400.00 * 0.90000 = 7200.00 CNY
    #   cost_sold_base = 20 * 349.40 * 0.85555 = 5978.5834 CNY
    #   realized_pnl = round(7200.00 - 5978.5834, 2) = +1221.42 CNY
    #   new cumulative realized_pnl = -1136.00 + 1221.42 = +85.42 CNY
    #   cash after SELL = 6031.74 + 7200.00 = 13231.74 CNY
    # Step 2: BUY 10 sh 0700.HK @ 390.00 HKD at FX 0.92000 + BUY 200 sh 1347.HK @ 25.00 HKD at FX 0.92000:
    #   cost_base(0700.HK) = 10 * 390.00 * 0.92 = 3588.00 CNY
    #   cost_base(1347.HK) = 200 * 25.00 * 0.92 = 4600.00 CNY
    #   remaining cash = 13231.74 - 3588.00 - 4600.00 = 5043.74 CNY
    rc_plan = book_cli.main([
        "plan",
        "--portfolio", "cn_hk_100k",
        "--trade", "SELL:0700.HK:20@400.00:0.90",
        "--trade", "BUY:0700.HK:10@390.00:0.92",
        "--trade", "BUY:1347.HK:200@25.00:0.92",
        "--as-of", "2026-12-30",
        "--rationale", "Cross-currency HKD trim/re-entry and Hua Hong foundry add.",
        "--book", str(book_copy),
        "--db", str(db_path),
        "--out", str(plan_path),
    ])
    assert rc_plan == 0

    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    sell_rec = plan["trades"][0]
    assert sell_rec["action"] == "SELL"
    assert sell_rec["currency"] == "HKD"
    assert sell_rec["fx_rate"] == pytest.approx(0.90)
    assert sell_rec["cost_fx_rate"] == pytest.approx(0.85555)
    assert sell_rec["realized_pnl"] == pytest.approx(1221.42, abs=0.01)

    rc_apply = book_cli.main(["apply", str(plan_path), "--book", str(book_copy)])
    assert rc_apply == 0

    reloaded = load_cio_book(book_copy)
    assert reloaded is not None
    cn = get_portfolio(reloaded, "cn_hk_100k")
    assert cn is not None
    assert cn.realized_pnl == pytest.approx(85.42, abs=0.01)
    assert cn.cash_reserve == pytest.approx(5043.74, abs=0.05)

    by_tk = {h.ticker: h for h in cn.holdings}
    assert by_tk["0700.HK"].shares == pytest.approx(40.0)  # 50 - 20 + 10
    # Local HKD cost basis: (30 * 349.40 + 10 * 390.00) / 40 = 14382 / 40 = 359.55 HKD
    assert by_tk["0700.HK"].cost_basis == pytest.approx(359.55, abs=1e-4)
    assert by_tk["1347.HK"].shares == pytest.approx(200.0)
    assert by_tk["1347.HK"].currency == "HKD"
    assert by_tk["1347.HK"].cost_fx_rate == pytest.approx(0.92)

    # Reverse-replay to 2026-12-29 reconstructs exact pre-trade 50 sh 0700.HK @ 349.40 & cash 6031.74!
    pre_mtm = evaluate_portfolio_mtm(cn, pd.DataFrame(), as_of=date(2026, 12, 29))
    pos_map = pre_mtm["positions"].set_index("ticker")
    assert pos_map.loc["0700.HK", "shares"] == pytest.approx(50.0)
    assert pos_map.loc["0700.HK", "cost_basis"] == pytest.approx(349.40, abs=0.01)
    assert pre_mtm["summary"]["cash_reserve"] == pytest.approx(6031.74, abs=0.05)
    assert pre_mtm["summary"]["realized_pnl"] == pytest.approx(-1136.00, abs=0.01)


def test_arf_book_rejects_insufficient_cash_missing_price_and_stale_sha256(
    tmp_path: Path, capsys
):
    book_copy = tmp_path / "cio_book.yaml"
    shutil.copy2(DEFAULT_CIO_BOOK_PATH, book_copy)
    db_path = _seed_writegate_db(tmp_path / "arf.db")

    # 1. Insufficient cash (us_10k has $371.66 cash; buying 10 NVDA @ $150 = $1,500 fails)
    rc_cash = book_cli.main([
        "plan",
        "--portfolio", "us_10k",
        "--trade", "BUY:NVDA:10@150.0",
        "--as-of", "2026-12-30",
        "--book", str(book_copy),
        "--db", str(db_path),
        "--out", str(tmp_path / "bad_cash.plan.json"),
    ])
    assert rc_cash == 1
    assert "insufficient cash_reserve" in capsys.readouterr().err

    # 2. Missing price when @PRICE omitted for ticker absent from daily_prices & snapshots
    rc_px = book_cli.main([
        "plan",
        "--portfolio", "us_10k",
        "--trade", "BUY:UNKNOWN_TK:1",
        "--as-of", "2026-12-30",
        "--book", str(book_copy),
        "--db", str(db_path),
        "--out", str(tmp_path / "bad_px.plan.json"),
    ])
    assert rc_px == 1
    assert "No verified close price" in capsys.readouterr().err

    # 3. Optimistic hash lock: modifying cio_book.yaml after `plan` fails closed during `apply`!
    valid_plan = tmp_path / "lock.plan.json"
    assert (
        book_cli.main([
            "plan",
            "--portfolio", "us_10k",
            "--trade", "BUY:NVDA:2@150.0",
            "--as-of", "2026-12-30",
            "--book", str(book_copy),
            "--db", str(db_path),
            "--out", str(valid_plan),
        ])
        == 0
    )
    capsys.readouterr()

    # Concurrent edit mutates cio_book.yaml
    book_copy.write_text(book_copy.read_text(encoding="utf-8") + "\n# concurrent edit\n", encoding="utf-8")
    mutated_bytes = book_copy.read_bytes()

    rc_stale = book_cli.main(["apply", str(valid_plan), "--book", str(book_copy)])
    assert rc_stale == 1
    assert "optimistic lock conflict" in capsys.readouterr().err
    assert book_copy.read_bytes() == mutated_bytes


def test_arf_book_hard_froth_and_sflag_veto_blocks_apply_until_overridden(
    tmp_path: Path, capsys
):
    book_copy = tmp_path / "cio_book.yaml"
    shutil.copy2(DEFAULT_CIO_BOOK_PATH, book_copy)
    original_bytes = book_copy.read_bytes()
    db_path = _seed_writegate_db(tmp_path / "arf.db")
    plan_path = tmp_path / "veto.plan.json"

    # PLTR has froth_flag=True (BLOCKED_FROTH) and CRWV has solvency_stress_flag=True (BLOCKED_SOLVENCY)
    rc_plan = book_cli.main([
        "plan",
        "--portfolio", "us_10k",
        "--trade", "BUY:PLTR:2@85.0",
        "--trade", "BUY:CRWV:3@42.0",
        "--as-of", "2026-12-30",
        "--rationale", "Test hard circuit breakers.",
        "--book", str(book_copy),
        "--db", str(db_path),
        "--out", str(plan_path),
    ])
    assert rc_plan == 0
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    assert plan["has_hard_veto"] is True
    verdicts = {c["ticker"]: c["gate_verdict"] for c in plan["buy_gate_checks"]}
    assert verdicts == {"PLTR": "BLOCKED_FROTH", "CRWV": "BLOCKED_SOLVENCY"}
    assert "HARD VETO ACTIVE" in plan_path.with_suffix(".md").read_text(encoding="utf-8")
    capsys.readouterr()

    # Apply without override MUST exit with code 2 and leave cio_book.yaml untouched!
    rc_blocked = book_cli.main(["apply", str(plan_path), "--book", str(book_copy)])
    assert rc_blocked == 2
    assert "BLOCKED by hard outside-model veto" in capsys.readouterr().err
    assert book_copy.read_bytes() == original_bytes

    # Apply WITH explicit --override-veto-reason unlocks and records audit trail
    rc_override = book_cli.main([
        "apply",
        str(plan_path),
        "--book", str(book_copy),
        "--override-veto-reason", "IC tactical 1% canary test approved 2026-12-30",
    ])
    assert rc_override == 0
    reloaded = load_cio_book(book_copy)
    assert reloaded is not None
    us_book = get_portfolio(reloaded, "us_10k")
    assert us_book is not None
    tail_trades = us_book.trade_log[-2:]
    assert all("[VETO OVERRIDE: IC tactical 1% canary test approved 2026-12-30]" in t.rationale for t in tail_trades)


# ── 3. arf-diligence WriteGate CLI (list, plan, apply) ───────────────────────


def test_arf_diligence_list_plan_and_apply_end_to_end(tmp_path: Path, monkeypatch, capsys):
    # 1. list (--format json and --format table)
    assert diligence_cli.main(["list", "--format", "json"]) == 0
    list_payload = json.loads(capsys.readouterr().out)
    card_ids = {c["id"] for c in list_payload["scorecards"]}
    assert card_ids == {"ai_biopharma_wetlab_diligence", "wrapper_red_flag_audit"}
    for entry in list_payload["scorecards"]:
        assert len(entry["criteria"]) == 10

    assert diligence_cli.main(["list", "--format", "table"]) == 0
    assert "wrapper_red_flag_audit" in capsys.readouterr().out

    # 2. plan with @file.json scores + read-only arf.db quant_context lookup
    db_path = _seed_writegate_db(tmp_path / "arf.db")
    cards = load_scorecards()
    wrapper_card = cards["wrapper_red_flag_audit"]
    scores = {c.id: 8.5 for c in wrapper_card.criteria}
    scores["frontier_2x_survival"] = 2.5  # weight 0.15 <= 3.0 -> 1 critical veto -> CONDITIONAL
    scores_file = tmp_path / "scores.json"
    scores_file.write_text(json.dumps(scores), encoding="utf-8")

    dd_json = tmp_path / "proposals" / "nvda_audit.dd.json"
    rc_plan = diligence_cli.main([
        "plan",
        "--scorecard", "wrapper_red_flag_audit",
        "--target", "NVIDIA Enterprise Wrapper",
        "--ticker", "NVDA",
        "--scores", f"@{scores_file}",
        "--notes", json.dumps({"frontier_2x_survival": "Dependent on base model routing."}),
        "--summary", "Strong infra moat with one wrapper red-flag veto.",
        "--as-of", "2026-12-30",
        "--db", str(db_path),
        "--out", str(dd_json),
    ])
    assert rc_plan == 0
    capsys.readouterr()

    assert dd_json.exists()
    dd_md = dd_json.with_suffix(".md")
    assert dd_md.exists()
    assert "🟡 CONDITIONAL" in dd_md.read_text(encoding="utf-8")
    assert "ARF 2.0 Quantitative Context" in dd_md.read_text(encoding="utf-8")

    envelope = json.loads(dd_json.read_text(encoding="utf-8"))
    assert len(envelope["assessment_sha256"]) == 64
    assert envelope["assessment"]["verdict"] == "CONDITIONAL"
    assert envelope["assessment"]["quant_context"]["arf"] == pytest.approx(67.5)

    # Verify `plan` did NOT write anything to diligence_assessments in arf.db!
    ro_conn = duckdb.connect(str(db_path), read_only=True)
    assert len(query_diligence_assessments(ro_conn)) == 0
    ro_conn.close()

    # Tampering with .dd.json score without re-planning MUST fail SHA-256 verification!
    tampered_path = tmp_path / "tampered.dd.json"
    tampered = json.loads(dd_json.read_text(encoding="utf-8"))
    tampered["assessment"]["verdict"] = "GO"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    assert diligence_cli.main(["apply", str(tampered_path), "--db", str(db_path)]) == 1
    assert "assessment_sha256 mismatch" in capsys.readouterr().err

    # 3. apply persists into diligence_assessments & uploads DB when --upload-gcs in GCS mode
    uploaded_dbs: list[Path] = []
    monkeypatch.setattr(storage, "is_gcs_mode", lambda: True)
    monkeypatch.setattr(storage, "upload_db", lambda p: uploaded_dbs.append(p))

    rc_apply = diligence_cli.main([
        "apply",
        str(dd_json),
        "--db", str(db_path),
        "--upload-gcs",
    ])
    assert rc_apply == 0
    assert uploaded_dbs == [db_path]

    check_conn = duckdb.connect(str(db_path), read_only=True)
    archived = query_diligence_assessments(check_conn, ticker="NVDA")
    check_conn.close()
    assert len(archived) == 1
    assert archived.iloc[0]["verdict"] == "CONDITIONAL"
    assert archived.iloc[0]["scorecard_id"] == "wrapper_red_flag_audit"
    assert json.loads(archived.iloc[0]["quant_context_json"])["arf"] == pytest.approx(67.5)


# ── 4. arf-cio Read-Only & AX JSON Execution ─────────────────────────────────


def test_arf_cio_format_json_and_strict_readonly_execution(tmp_path: Path, capsys):
    db_path = _seed_writegate_db(tmp_path / "arf.db")
    book_copy = tmp_path / "cio_book.yaml"
    shutil.copy2(DEFAULT_CIO_BOOK_PATH, book_copy)

    # Verify build_cio_decision_packet succeeds directly on a read_only=True connection
    # even when BOTH supply_chain_links and forecasts tables are completely empty!
    ro_conn = duckdb.connect(str(db_path), read_only=True)
    try:
        assert ro_conn.execute("SELECT COUNT(*) FROM supply_chain_links").fetchone()[0] == 0
        assert ro_conn.execute("SELECT COUNT(*) FROM forecasts").fetchone()[0] == 0
        pkt = cio_loop.build_cio_decision_packet(
            ro_conn,
            as_of=date(2026, 12, 30),
            book_path=book_copy,
            lang="en",
        )
        assert pkt.as_of_date == "2026-12-30"
        assert len(pkt.proposals) > 0
    finally:
        ro_conn.close()

    # Verify CLI `arf-cio --format json` outputs clean AX JSON excluding markdown_brief
    rc = cio_loop.main([
        "--db", str(db_path),
        "--book", str(book_copy),
        "--as-of", "2026-12-30",
        "--format", "json",
        "--lang", "en",
    ])
    assert rc == 0
    ax_json = json.loads(capsys.readouterr().out)
    assert ax_json["as_of_date"] == "2026-12-30"
    assert "markdown_brief" not in ax_json
    assert "proposals" in ax_json
    assert "watchdog_alerts" in ax_json


def test_webapp_book_views_renders_promoted_portfolio_policy_in_apptest(tmp_path: Path):
    from streamlit.testing.v1 import AppTest

    db_path = _seed_writegate_db(tmp_path / "arf.db")
    app_code = f"""
from datetime import date
from pathlib import Path
import pandas as pd
from webapp import book_views

book_views.data.load_snapshot = lambda as_of: pd.DataFrame([
    {{"ticker": "300308.SZ", "name": "InnoLight", "layer": "L3", "currency": "CNY",
      "fx_rate_usd": 7.20, "price": 455.0, "arf": 56.7, "decile": 5,
      "froth_flag": False, "solvency_stress_flag": False, "as_of_date": date(2026, 12, 30)}},
    {{"ticker": "300502.SZ", "name": "Eoptolink", "layer": "L3", "currency": "CNY",
      "fx_rate_usd": 7.20, "price": 200.0, "arf": 48.0, "decile": 6,
      "froth_flag": False, "solvency_stress_flag": False, "as_of_date": date(2026, 12, 30)}},
])
book_views.data.load_price_history = lambda tickers, s, e: {{}}
book_views.data.load_portfolio_mtm_history = lambda pid, end_date=None: pd.DataFrame()
book_views.data.get_db_version = lambda: {str(db_path)!r}
book_views._cached_operational_book_mtms.clear()
book_views.render_operational_book("cn_hk_100k", date(2026, 12, 30))
"""
    at = AppTest.from_string(app_code, default_timeout=30).run()
    assert not at.exception
    metric_labels = [m.label for m in at.metric]
    assert "L1-L3 Weight" in metric_labels
    assert "L4-L5 Weight" in metric_labels
    assert "Largest Single Exposure" in metric_labels
    assert "Largest Sub-Factor Cluster" in metric_labels
    warnings_text = " ".join(w.value for w in at.warning)
    assert "optical_interconnect" in warnings_text


def test_arf_book_plan_prefers_fresher_snapshot_over_stale_daily_price(tmp_path: Path):
    """_lookup_verified_price must ignore daily_prices bars older than the snapshot date."""
    db_path = _seed_writegate_db(tmp_path / "arf.db")
    conn = init_db(db_path)
    # Insert a stale 2026-12-20 daily bar (close=140) while snapshot is 2026-12-30 (price=150).
    conn.execute("DELETE FROM daily_prices WHERE UPPER(ticker) = 'NVDA'")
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
    conn.execute(
        "UPDATE snapshot_revisions SET price = 150.0 WHERE UPPER(ticker) = 'NVDA' AND as_of_date = '2026-12-30'"
    )
    conn.close()

    book_copy = tmp_path / "cio_book.yaml"
    shutil.copy2(DEFAULT_CIO_BOOK_PATH, book_copy)
    plan_path = tmp_path / "stale_px.plan.json"

    rc = book_cli.main([
        "plan",
        "--portfolio", "us_10k",
        "--trade", "BUY:NVDA:1",
        "--as-of", "2026-12-30",
        "--book", str(book_copy),
        "--db", str(db_path),
        "--out", str(plan_path),
    ])
    assert rc == 0
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    assert plan["trades"][0]["price"] == pytest.approx(150.0)
    assert plan["trades"][0]["price_source"] == "snapshots(2026-12-30)"


def test_arf_book_apply_preserves_yaml_header_comments(tmp_path: Path):
    """arf-book apply must preserve leading comment preamble in cio_book.yaml."""
    db_path = _seed_writegate_db(tmp_path / "arf.db")
    book_copy = tmp_path / "cio_book.yaml"
    header = "# Custom Book Header\n# Keep this documentation intact\n\n"
    book_copy.write_text(header + DEFAULT_CIO_BOOK_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    plan_path = tmp_path / "header_keep.plan.json"

    assert book_cli.main([
        "plan",
        "--portfolio", "us_10k",
        "--trade", "BUY:NVDA:1@150.0",
        "--as-of", "2026-12-30",
        "--book", str(book_copy),
        "--db", str(db_path),
        "--out", str(plan_path),
    ]) == 0
    assert book_cli.main(["apply", str(plan_path), "--book", str(book_copy)]) == 0

    updated_text = book_copy.read_text(encoding="utf-8")
    assert updated_text.startswith("# Custom Book Header\n# Keep this documentation intact\n")


def test_arf_diligence_apply_requires_digest_and_envelope(tmp_path: Path, capsys):
    """Deleting assessment_sha256 or passing a bare assessment JSON must fail closed."""
    db_path = _seed_writegate_db(tmp_path / "arf.db")
    scores = {c.id: 7.0 for c in load_scorecards()["wrapper_red_flag_audit"].criteria}
    dd_json = tmp_path / "valid.dd.json"
    assert diligence_cli.main([
        "plan",
        "--scorecard", "wrapper_red_flag_audit",
        "--target", "Digest Test Target",
        "--ticker", "NVDA",
        "--scores", json.dumps(scores),
        "--as-of", "2026-12-30",
        "--db", str(db_path),
        "--out", str(dd_json),
    ]) == 0

    envelope = json.loads(dd_json.read_text(encoding="utf-8"))

    # 1. Deleted assessment_sha256 key MUST be rejected
    no_digest_path = tmp_path / "no_digest.dd.json"
    no_digest = {k: v for k, v in envelope.items() if k != "assessment_sha256"}
    no_digest_path.write_text(json.dumps(no_digest), encoding="utf-8")
    assert diligence_cli.main(["apply", str(no_digest_path), "--db", str(db_path)]) == 1
    assert "assessment_sha256" in capsys.readouterr().err

    # 2. Bare unwrapped DiligenceAssessment JSON MUST be rejected
    bare_path = tmp_path / "bare.dd.json"
    bare_path.write_text(json.dumps(envelope["assessment"]), encoding="utf-8")
    assert diligence_cli.main(["apply", str(bare_path), "--db", str(db_path)]) == 1
    assert "envelope" in capsys.readouterr().err


