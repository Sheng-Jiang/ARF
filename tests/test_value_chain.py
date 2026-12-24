import json
from datetime import date
from pathlib import Path

import networkx as nx
import pytest
import yaml

from arf.value_chain import (
    compute_value_chain,
    load_value_chain_config,
    load_value_chain_graph,
    propagate_shock,
    validate_value_chain_dag,
)


def test_load_value_chain_config_real_file():
    config_path = Path("config/value_chain.yaml")
    layers = load_value_chain_config(config_path)
    assert len(layers) == 5
    layer_ids = [layer_cfg["layer"] for layer_cfg in layers]
    assert layer_ids == ["L1", "L2", "L3", "L4", "L5"]
    for layer_cfg in layers:
        assert "name" in layer_cfg
        assert "US" in layer_cfg
        assert "China" in layer_cfg


def test_compute_value_chain_offline(tmp_path, monkeypatch):
    test_yaml = {
        "layers": [
            {
                "layer": "L1",
                "name": "L1 Energy",
                "US": [
                    {"name": "CompanyA", "ticker": "COMA", "source": "universe"},
                    {"name": "CompanyB", "ticker": "COMB", "source": "extra"},
                    {"name": "PrivateC", "static_usd_b": 10.0, "source": "static"},
                    {"name": "MissingD", "ticker": "MISS", "source": "universe"},
                ],
                "China": [
                    {"name": "ChinaCo", "ticker": "CHNA", "source": "universe"},
                ],
            }
        ]
    }
    cfg_file = tmp_path / "vc.yaml"
    cfg_file.write_text(yaml.dump(test_yaml), encoding="utf-8")

    # Mock _fetch_extra
    monkeypatch.setattr(
        "arf.value_chain._fetch_extra",
        lambda ticker, leg, as_of: 25.0 * 1e9 if ticker == "COMB" else None,
    )

    universe_market_caps = {
        "COMA": 50.0 * 1e9,
        "CHNA": 30.0 * 1e9,
        # MISS is omitted -> missing market cap
    }

    as_of = date(2026, 7, 19)
    rows = compute_value_chain(as_of, universe_market_caps, config_path=cfg_file)

    assert len(rows) == 2  # 1 layer * 2 legs (US, China)

    us_row = next(r for r in rows if r["leg"] == "US")
    assert us_row["layer"] == "L1"
    assert us_row["layer_name"] == "L1 Energy"
    # COMA (50B) + COMB (25B) + PrivateC (10B) = 85B; MissingD is excluded
    assert us_row["market_cap_usd"] == pytest.approx(85.0 * 1e9)

    constituents = json.loads(us_row["constituents_json"])
    assert len(constituents) == 3
    assert {c["name"] for c in constituents} == {"CompanyA", "CompanyB", "PrivateC"}

    china_row = next(r for r in rows if r["leg"] == "China")
    assert china_row["market_cap_usd"] == pytest.approx(30.0 * 1e9)


def test_compute_value_chain_unknown_source(tmp_path):
    test_yaml = {
        "layers": [
            {
                "layer": "L1",
                "name": "L1 Energy",
                "US": [
                    {"name": "BadCompany", "ticker": "BAD", "source": "invalid_source"},
                ],
                "China": [],
            }
        ]
    }
    cfg_file = tmp_path / "vc_bad.yaml"
    cfg_file.write_text(yaml.dump(test_yaml), encoding="utf-8")

    with pytest.raises(ValueError, match="Unknown source"):
        compute_value_chain(date(2026, 7, 19), {}, config_path=cfg_file)


def test_load_value_chain_graph_real_file():
    graph = load_value_chain_graph()
    assert nx.is_directed_acyclic_graph(graph)
    assert {"US:L1", "US:L2", "China:L3", "EU:L2"} <= set(graph.nodes)
    assert graph["EU:L2"]["US:L2"]["chokepoint"] == "EUV"
    assert graph["EU:L2"]["US:L2"]["substitution_lag"] == 12


def _write_graph_config(tmp_path, edges):
    config_path = tmp_path / "graph.yaml"
    config_path.write_text(yaml.safe_dump({"edges": edges}), encoding="utf-8")
    return config_path


def test_graph_rejects_unknown_or_misspelled_endpoint(tmp_path):
    path = _write_graph_config(
        tmp_path,
        [{
            "source": "US:L1 ",
            "target": "US:L2",
            "elasticity": 0.5,
            "substitution_lag": 1,
            "region": "US",
            "chokepoint": "power",
        }],
    )
    with pytest.raises(ValueError, match="Unknown value-chain edge endpoint"):
        load_value_chain_graph(path)


def test_graph_rejects_duplicate_edges(tmp_path):
    edge = {
        "source": "US:L1",
        "target": "US:L2",
        "elasticity": 0.5,
        "substitution_lag": 1,
        "region": "US",
        "chokepoint": "power",
    }
    with pytest.raises(ValueError, match="Duplicate value-chain edge"):
        load_value_chain_graph(_write_graph_config(tmp_path, [edge, edge]))


def test_value_chain_cycle_rejected():
    graph = nx.DiGraph()
    graph.add_edge("A", "B")
    graph.add_edge("B", "A")
    with pytest.raises(ValueError, match="cycle"):
        validate_value_chain_dag(graph)


def test_multi_hop_shock_is_deterministic_and_bounded():
    graph = load_value_chain_graph()
    first = propagate_shock(graph, {"US:L2": 0.25})
    second = propagate_shock(graph, {"US:L2": 0.25})
    assert first == second
    assert all(
        -1.0 <= value <= 1.0
        for month_impacts in first.values()
        for value in month_impacts.values()
    )
    assert first[0]["US:L2"] == 0.25
    assert first[2]["US:L3"] > 0.0
    assert first[3]["US:L4"] > 0.0
    assert first[5]["US:L5"] > 0.0


def test_upstream_demand_shock_respects_edge_lags():
    graph = load_value_chain_graph()
    impacts = propagate_shock(
        graph,
        {"US:L3": -0.25},
        direction="upstream",
    )
    assert impacts[0]["US:L3"] == -0.25
    assert impacts[2]["US:L2"] == pytest.approx(-0.1375)
    assert impacts[8]["US:L1"] == pytest.approx(-0.048125)
    assert 1 not in impacts or "US:L2" not in impacts[1]


def test_counterfactual_unknown_node_fails():
    with pytest.raises(KeyError, match="Unknown value-chain node"):
        propagate_shock(load_value_chain_graph(), {"NO:SUCH:NODE": 0.10})
