from datetime import date
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

Leg = Literal["US", "China", "Europe-ref", "Pre-IPO"]
Layer = Literal["L1", "L2", "L3", "L4", "L5"]
Cohort = Literal["core", "newcomer", "watch"]
Theme = Literal["ai_biopharma", "eu_chokepoint", "agentic_cyber", "private_watch"]


class UniverseEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticker: str = Field(min_length=1)
    name: str = Field(min_length=1)
    leg: Leg
    layer: Layer | None = None
    pure_play_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    primary_exchange: str = ""
    policy_premium: bool = False
    notes: str = ""
    # Quarterly-pool fields (see scripts/build_pool_universe.py).
    cohort: Cohort = "watch"          # core | newcomer | watch
    pool: str | None = None           # active quarter id, e.g. "2026Q3"
    listed_at: date | None = None     # first public listing date
    themes: list[Theme] = Field(default_factory=list)
    # Manual S-Flag input: material off-balance-sheet SPV/RVG guarantees that
    # are not captured by the statement-based solvency ratios.
    off_balance_sheet_stress: bool = False

    @field_validator("listed_at", mode="before")
    @classmethod
    def _parse_listed_at(cls, value: object) -> date | None:
        if value is None or value == "":
            return None
        if isinstance(value, date):
            return value
        return date.fromisoformat(str(value))

    @field_validator("notes", "primary_exchange", mode="before")
    @classmethod
    def _coerce_none_to_empty(cls, value: object) -> str:
        return "" if value is None else str(value)

    @field_validator("themes", mode="before")
    @classmethod
    def _coerce_none_themes(cls, value: object) -> object:
        return [] if value is None else value


def load_universe(path: Path = Path("config/universe.yaml")) -> list[UniverseEntry]:
    with open(path) as f:
        raw = yaml.safe_load(f) or []
    return [UniverseEntry.model_validate(item) for item in raw]


def get_leg(universe: list[UniverseEntry], leg: str) -> list[UniverseEntry]:
    return [e for e in universe if e.leg == leg]


def active_pool_id(universe: list[UniverseEntry]) -> str | None:
    """The pool id the universe is currently assigned to, if any.

    Every member of a quarter's roster carries the same id, so the highest one
    present is the active quarter (ids sort lexicographically: 2026Q3 < 2026Q4).
    """
    pools = {e.pool for e in universe if e.pool}
    return max(pools) if pools else None


def get_pool_entries(
    universe: list[UniverseEntry], pool: str | None = None
) -> list[UniverseEntry]:
    """Entries in a quarterly pool; excludes the watchlist and Pre-IPO tier.

    ``pool`` defaults to the active pool. Filtering on ``pool is None`` — which
    a literal ``e.pool == pool`` default would do — returns the exact opposite:
    every entry *outside* the pool.
    """
    pool = pool or active_pool_id(universe)
    if pool is None:
        return []
    return [e for e in universe if e.pool == pool]


def get_cohort(universe: list[UniverseEntry], cohort: str) -> list[UniverseEntry]:
    return [e for e in universe if e.cohort == cohort]


def get_theme(universe: list[UniverseEntry], theme: str) -> list[UniverseEntry]:
    return [e for e in universe if theme in e.themes]
