from datetime import date
from pathlib import Path
from typing import Any, Literal

import pandas as pd
import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

Leg = Literal["US", "China", "Europe-ref", "Pre-IPO"]
Layer = Literal["L1", "L2", "L3", "L4", "L5"]
Cohort = Literal["core", "newcomer", "hotspot", "watch"]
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


def _safe_str(value: object, default: str = "") -> str:
    if value is None or pd.isna(value):
        return default
    return str(value).strip()


def _safe_date(value: object) -> date | None:
    if value is None or pd.isna(value):
        return None
    if isinstance(value, date):
        return value.date() if isinstance(value, pd.Timestamp) else value
    text = str(value).strip()
    if not text:
        return None
    return pd.Timestamp(text).date()


def load_universe(
    path: Path = Path("config/universe.yaml"),
    *,
    conn: Any = None,
    as_of: date | None = None,
) -> list[UniverseEntry]:
    """Load seed universe YAML and optionally merge active ``universe_dynamic`` rows.

    When *conn* is provided:
    - Any base entry referenced by ``replaces_ticker`` of an active dynamic row
      (e.g. a ``Pre-IPO`` stub graduated to a public listing) is removed.
    - Existing tickers are overlaid with dynamic ``cohort``, ``pool``,
      ``listed_at``, ``layer``, ``pure_play_pct``, ``primary_exchange``,
      ``policy_premium``, and appended ``rationale`` notes.
    - Newly discovered tickers are appended as validated ``UniverseEntry`` items.
    """
    with open(path) as f:
        raw = yaml.safe_load(f) or []
    entries = [UniverseEntry.model_validate(item) for item in raw]
    if conn is None:
        return entries

    from arf.db import query_universe_dynamic

    dyn_df = query_universe_dynamic(conn, as_of=as_of, active_only=True)
    if dyn_df.empty:
        return entries

    replaced = {
        _safe_str(v).upper()
        for v in dyn_df.get("replaces_ticker", pd.Series(dtype=object)).tolist()
        if _safe_str(v)
    }
    by_ticker: dict[str, UniverseEntry] = {}
    order: list[str] = []
    for entry in entries:
        tk = entry.ticker.strip().upper()
        # Defense-in-depth: only Pre-IPO stubs may be dropped by replaces_ticker.
        if entry.leg == "Pre-IPO" and tk in replaced:
            continue
        if tk not in by_ticker:
            by_ticker[tk] = entry
            order.append(tk)

    for _, row in dyn_df.iterrows():
        tk = _safe_str(row.get("ticker")).upper()
        if not tk:
            continue
        cohort = _safe_str(row.get("cohort"), "hotspot")
        pool_val = _safe_str(row.get("pool")) or None
        listed_val = _safe_date(row.get("listed_at"))
        layer_val = _safe_str(row.get("layer")) or None
        exchange_val = _safe_str(row.get("primary_exchange"))
        rationale = _safe_str(row.get("rationale"))
        pure_play_raw = row.get("pure_play_pct")
        pure_play_val = (
            float(pure_play_raw)
            if pure_play_raw is not None and pd.notna(pure_play_raw)
            else 50.0
        )
        policy_raw = row.get("policy_premium")
        policy_val = bool(policy_raw) if pd.notna(policy_raw) else False

        if tk in by_ticker:
            base = by_ticker[tk]
            merged_notes = base.notes
            if rationale and rationale not in merged_notes:
                merged_notes = f"{merged_notes}; {rationale}" if merged_notes else rationale
            update: dict[str, Any] = {
                "cohort": cohort,
                "pool": pool_val,
                "policy_premium": policy_val,
                "notes": merged_notes,
            }
            if listed_val is not None:
                update["listed_at"] = listed_val
            if layer_val is not None:
                update["layer"] = layer_val
            if pure_play_raw is not None and pd.notna(pure_play_raw):
                update["pure_play_pct"] = max(0.0, min(100.0, pure_play_val))
            if exchange_val:
                update["primary_exchange"] = exchange_val
            by_ticker[tk] = UniverseEntry.model_validate({**base.model_dump(), **update})
        else:
            name_val = _safe_str(row.get("name"), tk)
            leg_val = _safe_str(row.get("leg"), "US")
            new_entry = UniverseEntry.model_validate({
                "ticker": tk,
                "name": name_val,
                "leg": leg_val,
                "layer": layer_val,
                "pure_play_pct": max(0.0, min(100.0, pure_play_val)),
                "primary_exchange": exchange_val,
                "policy_premium": policy_val,
                "cohort": cohort,
                "pool": pool_val,
                "listed_at": listed_val,
                "themes": [],
                "notes": rationale,
            })
            by_ticker[tk] = new_entry
            order.append(tk)

    return [by_ticker[tk] for tk in order]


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
