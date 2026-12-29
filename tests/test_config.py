import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from arf.config import (
    UniverseEntry,
    get_leg,
    get_pool_entries,
    get_theme,
    load_universe,
)
from scripts.build_pool_universe import (
    OFF_BALANCE_SHEET_STRESS_TICKERS,
    _base_entry,
    build_universe,
)

UNIVERSE_PATH = Path(__file__).parent.parent / "config" / "universe.yaml"

# The active monthly pool — keep in sync with scripts/build_pool_universe.py.
ACTIVE_POOL = "2027-01"


@pytest.fixture(scope="module")
def universe() -> list[UniverseEntry]:
    return load_universe(UNIVERSE_PATH)


def test_load_universe_returns_all_entries(universe):
    assert len(universe) == 155
    tickers = [e.ticker for e in universe]
    assert len(tickers) == len(set(tickers)), "Duplicate tickers in universe.yaml"


def test_us_leg_count(universe):
    # US leg: 45 core + 8 newcomer (incl. ANT, SPCX, CBRS) + 4 rotation watch + 15 v2 watch.
    us = get_leg(universe, "US")
    assert len(us) == 72
    us_pool = get_pool_entries(us, ACTIVE_POOL)
    assert len(us_pool) == 53


def test_china_leg_count(universe):
    # China leg: 45 core + 11 newcomer (incl. CXMT/Unitree/Moore/MetaX/Enflame/Biren) + 4 rotation + 6 v2 watch.
    china = get_leg(universe, "China")
    assert len(china) == 66
    china_pool = get_pool_entries(china, ACTIVE_POOL)
    assert len(china_pool) == 56


def test_both_legs_have_rotation_candidates(universe):
    """A leg with no watchlist candidates can never rotate — the plan pairs 1:1."""
    for leg_name in ("US", "China"):
        candidates = [
            e for e in get_leg(universe, leg_name)
            if e.cohort == "watch" and e.pool is None
        ]
        assert candidates, f"{leg_name} has no rotation candidates"


def test_get_pool_entries_defaults_to_active_pool(universe):
    """The bare call must return the pool, not everything outside it."""
    assert get_pool_entries(universe) == get_pool_entries(universe, ACTIVE_POOL)
    assert all(e.pool == ACTIVE_POOL for e in get_pool_entries(universe))
    assert len(get_pool_entries(universe)) == 109


def test_pool_has_45_core_and_expanded_mega_ipo_newcomers(universe):
    us_pool = get_pool_entries(get_leg(universe, "US"), ACTIVE_POOL)
    assert len([e for e in us_pool if e.cohort == "core"]) == 45
    assert len([e for e in us_pool if e.cohort == "newcomer"]) == 8
    us_tickers = {e.ticker for e in us_pool}
    assert {"ANT", "SPCX", "CBRS"} <= us_tickers

    cn_pool = get_pool_entries(get_leg(universe, "China"), ACTIVE_POOL)
    assert len([e for e in cn_pool if e.cohort == "core"]) == 45
    assert len([e for e in cn_pool if e.cohort == "newcomer"]) == 11
    cn_tickers = {e.ticker for e in cn_pool}
    assert {"688825.SH", "688836.SH", "688795.SH", "688802.SH", "688801.SH", "6082.HK"} <= cn_tickers


def test_europe_adrs_moved_into_us_leg(universe):
    us_tickers = {e.ticker for e in get_pool_entries(get_leg(universe, "US"), ACTIVE_POOL)}
    assert {"ASML", "ARM", "SAP", "ABBNY", "SMEGF", "SBGSF", "STM", "IFNNY"} <= us_tickers
    eu_ref = get_leg(universe, "Europe-ref")
    assert len(eu_ref) == 7
    assert all(e.cohort == "watch" and e.pool is None for e in eu_ref)


def test_watchlist_not_scored(universe):
    watch = [e for e in universe if e.cohort == "watch" and e.pool is None]
    assert len(watch) == 46
    assert all(e.pool is None for e in watch)


def test_preipo_observation_tier_graduated_public_ipos(universe):
    preipo = get_leg(universe, "Pre-IPO")
    assert len(preipo) == 10
    tickers = {e.ticker for e in preipo}
    assert {"OPENAI", "DATABRICKS", "COGNITION", "METHOD_SEC", "ISOMORPHIC", "INSILICO", "BLUENOTE"} <= tickers
    assert not ({"ANTHROPIC", "SPACEX", "CXMT", "UNITREE"} & tickers)


def test_thematic_baskets_and_cross_tags(universe):
    biopharma = get_theme(universe, "ai_biopharma")
    assert len(biopharma) == 19  # 16 public + 3 private watch (incl. 1801.HK)
    assert {"LLY", "NVO", "RXRX", "2228.HK", "1801.HK", "2359.HK", "ISOMORPHIC"} <= {
        e.ticker for e in biopharma
    }

    eu_choke = get_theme(universe, "eu_chokepoint")
    assert len(eu_choke) == 15  # 8 US ADRs + NVO + 6 EU watch
    assert {"ASML", "SAP", "NVO", "SIE.DE", "SU.PA", "ABBN.SW"} <= {
        e.ticker for e in eu_choke
    }

    cyber = get_theme(universe, "agentic_cyber")
    assert len(cyber) == 11  # 3 existing + 6 net-new public + 2 private watch
    assert {"CRWD", "PANW", "PLTR", "NET", "DDOG", "ZS", "COGNITION"} <= {
        e.ticker for e in cyber
    }

    private_watch = get_theme(universe, "private_watch")
    assert len(private_watch) == 5
    assert all(e.leg == "Pre-IPO" and e.pool is None for e in private_watch)


def test_extra_forbid_and_validation(tmp_path: Path):
    with pytest.raises(ValidationError):
        UniverseEntry(
            ticker="BAD",
            name="Bad Entry",
            leg="US",
            layer="L2",
            pure_play_pct=50.0,
            primary_exchange="NASDAQ",
            policy_premium=False,
            unexpected_field="boom",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        UniverseEntry(
            ticker="BAD",
            name="Bad Pct",
            leg="US",
            pure_play_pct=150.0,
        )

    with pytest.raises(ValidationError):
        UniverseEntry(
            ticker="BAD",
            name="Bad Theme",
            leg="US",
            themes=["not_a_theme"],  # type: ignore[list-item]
        )

    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text(
        "- ticker: X\n  name: X\n  leg: US\n  bogus_key: 1\n",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        load_universe(bad_yaml)


def test_newcomer_listed_dates_parse(universe):
    newcomers = [e for e in universe if e.cohort == "newcomer"]
    assert len(newcomers) == 19
    for e in newcomers:
        assert e.listed_at is not None, f"{e.ticker} missing listed_at"
        assert e.pool == ACTIVE_POOL


def test_pure_play_pct_range(universe):
    for entry in universe:
        if entry.pure_play_pct is not None:
            assert 0 <= entry.pure_play_pct <= 100, f"{entry.ticker} pure_play_pct out of range"


def test_layer_values(universe):
    valid_layers = {"L1", "L2", "L3", "L4", "L5"}
    for entry in universe:
        if entry.layer is not None:
            assert entry.layer in valid_layers, f"{entry.ticker} has invalid layer {entry.layer}"


def test_policy_premium_flag_on_cambricon_and_smic(universe):
    tickers = {e.ticker: e for e in universe}
    assert tickers["688256.SH"].policy_premium is True
    assert tickers["688981.SH"].policy_premium is True


def test_manual_off_balance_sheet_stress_is_curated(universe):
    tickers = {e.ticker: e for e in universe}
    assert tickers["CRWV"].off_balance_sheet_stress is True
    assert tickers["NBIS"].off_balance_sheet_stress is True
    assert tickers["NVDA"].off_balance_sheet_stress is False


def test_universe_builder_preserves_manual_stress(tmp_path: Path):
    copied = tmp_path / "universe.yaml"
    shutil.copyfile(UNIVERSE_PATH, copied)

    entries = build_universe(ACTIVE_POOL, copied)
    by_ticker = {str(entry["ticker"]): entry for entry in entries}

    assert by_ticker["CRWV"]["off_balance_sheet_stress"] is True
    assert by_ticker["NBIS"]["off_balance_sheet_stress"] is True
    assert "off_balance_sheet_stress" not in by_ticker["NVDA"]


def test_universe_builder_emits_stress_field_for_new_entries():
    base_data = (
        "Nebius",
        "US",
        "L4",
        80,
        "NASDAQ",
        "2024-10-21",
        "AI cloud infrastructure",
    )

    nbis = _base_entry("NBIS", base_data)
    nvda = _base_entry(
        "NVDA",
        ("NVIDIA", "US", "L2", 90, "NASDAQ", "1999-01-22", "GPU"),
    )

    assert nbis["off_balance_sheet_stress"] is True
    assert "off_balance_sheet_stress" not in nvda
    assert {"CRWV", "NBIS"} == OFF_BALANCE_SHEET_STRESS_TICKERS


def test_preipo_entries_have_no_required_numeric_arf(universe):
    preipo = get_leg(universe, "Pre-IPO")
    assert len(preipo) >= 5
    for entry in preipo:
        assert entry.leg == "Pre-IPO"


def test_all_entries_have_ticker_and_name(universe):
    for entry in universe:
        assert entry.ticker, "Entry missing ticker"
        assert entry.name, f"{entry.ticker} missing name"


def test_get_leg_unknown_returns_empty(universe):
    result = get_leg(universe, "NonExistent")
    assert result == []


def test_load_universe_merges_dynamic_overlays_and_replaces_preipo(tmp_path: Path):
    from datetime import date

    from arf.db import init_db, upsert_universe_dynamic

    conn = init_db(tmp_path / "dyn.db")
    try:
        upsert_universe_dynamic(conn, [
            {
                "ticker": "OAI",
                "name": "OpenAI Inc.",
                "leg": "US",
                "layer": "L4",
                "pure_play_pct": 100.0,
                "primary_exchange": "NASDAQ",
                "cohort": "newcomer",
                "pool": "2027-01",
                "listed_at": date(2027, 2, 1),
                "replaces_ticker": "OPENAI",
                "source": "ipo_graduation",
                "rationale": "IPO graduated from Pre-IPO",
                "expires_at": None,
                "active": True,
            },
            {
                "ticker": "300999.SZ",
                "name": "HotAI",
                "leg": "China",
                "layer": "L2",
                "pure_play_pct": 80.0,
                "primary_exchange": "SZ",
                "cohort": "hotspot",
                "pool": "2027-01",
                "source": "market_hotspot",
                "rationale": "Surging turnover",
                "expires_at": date(2027, 1, 10),
                "active": True,
            },
        ])
        merged = load_universe(UNIVERSE_PATH, conn=conn, as_of=date(2027, 1, 5))
        tickers = {e.ticker: e for e in merged}
        assert "OPENAI" not in tickers
        assert "OAI" in tickers and tickers["OAI"].cohort == "newcomer"
        assert "300999.SZ" in tickers and tickers["300999.SZ"].cohort == "hotspot"

        # After hotspot expiry date, hotspot is filtered out while IPO graduation remains.
        after = load_universe(UNIVERSE_PATH, conn=conn, as_of=date(2027, 2, 1))
        after_tickers = {e.ticker for e in after}
        assert "OAI" in after_tickers
        assert "300999.SZ" not in after_tickers

        # Defense-in-depth: replaces_ticker may NEVER remove a public core stock.
        upsert_universe_dynamic(conn, [
            {
                "ticker": "FAKE",
                "name": "Fake Co",
                "leg": "US",
                "cohort": "hotspot",
                "pool": "2027-01",
                "replaces_ticker": "NVDA",
                "source": "market_hotspot",
                "active": True,
            }
        ])
        safe_merged = {e.ticker for e in load_universe(UNIVERSE_PATH, conn=conn, as_of=date(2027, 1, 5))}
        assert "NVDA" in safe_merged
    finally:
        conn.close()
