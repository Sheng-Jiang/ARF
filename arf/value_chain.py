"""双价值链 (dual AI value-chain) market-cap computation.

Aggregates per-layer, per-leg market cap for the constituent companies listed
in config/value_chain.yaml. Constituents already covered by the scored
72-name ARF universe reuse that day's fetched market cap instead of a second
network round-trip; a handful of tickers outside the universe are fetched
directly; private/pre-IPO names use a manually maintained static valuation
(see config/value_chain.yaml for the update convention).
"""
import json
import logging
import math
from datetime import date
from pathlib import Path
from typing import Literal

import networkx as nx
import yaml
from pydantic import BaseModel, ConfigDict, Field

from arf.config import UniverseEntry
from arf.fetchers.base import StockData
from arf.fetchers.china import fetch_china
from arf.fetchers.us import fetch_us

log = logging.getLogger(__name__)
PropagationDirection = Literal["downstream", "upstream"]


class ValueChainEdge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1)
    target: str = Field(min_length=1)
    elasticity: float = Field(ge=-1.0, le=1.0)
    substitution_lag: int = Field(default=0, ge=0)
    region: Literal["US", "China", "EU", "cross-region"]
    chokepoint: str = Field(min_length=1)


def load_value_chain_config(path: Path = Path("config/value_chain.yaml")) -> list[dict]:
    with open(path) as f:
        raw = yaml.safe_load(f)
    return raw["layers"]


def load_value_chain_graph(
    path: Path = Path("config/value_chain.yaml"),
) -> nx.DiGraph:
    """Load and validate the versioned causal value chain."""
    with open(path) as f:
        raw = yaml.safe_load(f) or {}

    graph = nx.DiGraph()
    for region in ("US", "China", "EU"):
        for layer in ("L1", "L2", "L3", "L4", "L5"):
            graph.add_node(f"{region}:{layer}")

    for item in raw.get("edges", []):
        edge = ValueChainEdge.model_validate(item)
        if edge.source not in graph or edge.target not in graph:
            raise ValueError(
                f"Unknown value-chain edge endpoint: {edge.source!r} -> {edge.target!r}"
            )
        source_region = edge.source.split(":", maxsplit=1)[0]
        target_region = edge.target.split(":", maxsplit=1)[0]
        if source_region == target_region:
            if edge.region != source_region:
                raise ValueError(
                    f"Edge region {edge.region!r} must match endpoint region "
                    f"{source_region!r}"
                )
        elif edge.region not in {source_region, "cross-region"}:
            raise ValueError(
                f"Cross-region edge tag {edge.region!r} must match source "
                f"region {source_region!r} or be 'cross-region'"
            )
        if graph.has_edge(edge.source, edge.target):
            raise ValueError(
                f"Duplicate value-chain edge: {edge.source!r} -> {edge.target!r}"
            )
        graph.add_edge(
            edge.source,
            edge.target,
            elasticity=edge.elasticity,
            substitution_lag=edge.substitution_lag,
            region=edge.region,
            chokepoint=edge.chokepoint,
        )

    validate_value_chain_dag(graph)
    return graph


def validate_value_chain_dag(graph: nx.DiGraph) -> None:
    if not nx.is_directed_acyclic_graph(graph):
        cycle = nx.find_cycle(graph)
        raise ValueError(f"Value-chain graph contains a cycle: {cycle}")


def propagate_shock(
    graph: nx.DiGraph,
    shocks: dict[str, float],
    *,
    horizon_months: int = 12,
    direction: PropagationDirection = "downstream",
) -> dict[int, dict[str, float]]:
    """Return monthly impacts, applying each edge's substitution lag."""
    validate_value_chain_dag(graph)
    if horizon_months < 0:
        raise ValueError("horizon_months must be non-negative")
    if direction not in {"downstream", "upstream"}:
        raise ValueError(f"Unsupported shock propagation direction: {direction!r}")

    arrivals: dict[str, dict[int, float]] = {node: {} for node in graph.nodes}
    for node, magnitude in shocks.items():
        if node not in graph:
            raise KeyError(f"Unknown value-chain node: {node}")
        magnitude = float(magnitude)
        if not math.isfinite(magnitude):
            raise ValueError(f"Shock magnitude for {node} must be finite")
        arrivals[node][0] = magnitude

    order = list(nx.topological_sort(graph))
    if direction == "upstream":
        order.reverse()

    timeline: dict[int, dict[str, float]] = {}
    for node in order:
        for month, raw_impact in sorted(arrivals[node].items()):
            impact = max(-1.0, min(1.0, raw_impact))
            if impact == 0:
                continue
            timeline.setdefault(month, {})[node] = round(impact, 6)
            neighbors = graph.predecessors(node) if direction == "upstream" else graph.successors(node)
            for neighbor in neighbors:
                attrs = graph[neighbor][node] if direction == "upstream" else graph[node][neighbor]
                arrival_month = month + int(attrs["substitution_lag"])
                if arrival_month <= horizon_months:
                    arrivals[neighbor][arrival_month] = (
                        arrivals[neighbor].get(arrival_month, 0.0)
                        + impact * float(attrs["elasticity"])
                    )

    return {month: timeline[month] for month in sorted(timeline)}


def simulate_counterfactual(
    source: str,
    magnitude: float,
    path: Path = Path("config/value_chain.yaml"),
    *,
    horizon_months: int = 12,
    direction: PropagationDirection = "downstream",
) -> dict[int, dict[str, float]]:
    """Run one reproducible source-node shock and return its monthly impacts."""
    graph = load_value_chain_graph(path)
    return propagate_shock(
        graph,
        {source: magnitude},
        horizon_months=horizon_months,
        direction=direction,
    )


def _fetch_extra(ticker: str, leg: str, as_of: date) -> float | None:
    """Fetch market cap for a ticker that's outside the scored ARF universe."""
    entry = UniverseEntry(
        ticker=ticker, name=ticker, leg=leg, layer=None,
        pure_play_pct=0.0, primary_exchange="", policy_premium=False,
    )
    try:
        sd: StockData = fetch_us(entry, as_of) if leg == "US" else fetch_china(entry, as_of)
        return sd.market_cap_usd
    except Exception:
        log.warning("value_chain: extra fetch failed for %s", ticker, exc_info=True)
        return None


def compute_value_chain(
    as_of: date,
    universe_market_caps: dict[str, float],
    config_path: Path = Path("config/value_chain.yaml"),
) -> list[dict]:
    """Compute per-layer/leg market-cap totals for the dual value-chain page.

    `universe_market_caps` maps ticker -> market_cap_usd from the day's
    already-fetched scored ARF universe.

    Returns a list of dicts ready for arf.db.upsert_value_chain: one row per
    (leg, layer) with a `market_cap_usd` total and a `constituents_json`
    breakdown (name, market_cap_usd, source) for hover text. A constituent
    whose market cap can't be resolved is logged and excluded from the total
    rather than treated as zero.
    """
    layers = load_value_chain_config(config_path)
    rows: list[dict] = []
    for layer_cfg in layers:
        layer = layer_cfg["layer"]
        layer_name = layer_cfg["name"]
        for leg in ("US", "China"):
            constituents = []
            total = 0.0
            for company in layer_cfg.get(leg, []):
                name = company["name"]
                source = company["source"]
                if source == "static":
                    cap = company["static_usd_b"] * 1e9
                elif source == "universe":
                    cap = universe_market_caps.get(company["ticker"])
                elif source == "extra":
                    cap = _fetch_extra(company["ticker"], leg, as_of)
                else:
                    raise ValueError(f"Unknown source {source!r} for {name} in value_chain.yaml")

                if cap is None:
                    log.warning(
                        "value_chain: no market cap for %s (%s) — excluded from %s/%s total",
                        name, company.get("ticker"), leg, layer,
                    )
                    continue
                total += cap
                constituents.append({"name": name, "market_cap_usd": cap, "source": source})

            rows.append({
                "leg": leg,
                "layer": layer,
                "layer_name": layer_name,
                "market_cap_usd": total,
                "constituents_json": json.dumps(constituents, ensure_ascii=False),
            })
    return rows
