"""Strict loader for the CIO's actual holdings and watchlist (config/cio_book.yaml)."""
from __future__ import annotations

from datetime import date
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from arf.agent.schemas import KillCondition

DEFAULT_CIO_BOOK_PATH = Path(__file__).resolve().parents[1] / "config" / "cio_book.yaml"


class BookHolding(BaseModel):
    """A single real or model portfolio holding monitored by the CIO Watchdog."""

    model_config = ConfigDict(extra="forbid")

    ticker: str = Field(min_length=1)
    leg: str | None = None
    weight_target: float | None = Field(default=None, ge=0.0, le=1.0)
    shares: float | None = Field(default=None, ge=0.0)
    cost_basis: float | None = Field(default=None, gt=0.0)
    currency: str | None = None
    thesis: str = ""
    kill_conditions: list[KillCondition] = Field(default_factory=list)

    @field_validator("ticker")
    @classmethod
    def _normalize_ticker(cls, value: str) -> str:
        return value.strip().upper()


class BookWatchItem(BaseModel):
    """A high-conviction watchlist candidate tracked for entry or solvency alerts."""

    model_config = ConfigDict(extra="forbid")

    ticker: str = Field(min_length=1)
    leg: str | None = None
    thesis: str = ""

    @field_validator("ticker")
    @classmethod
    def _normalize_ticker(cls, value: str) -> str:
        return value.strip().upper()


class CIOBook(BaseModel):
    """Versioned single-source-of-truth CIO book for Watchdog and weekly packets."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    updated_at: date | None = None
    holdings: list[BookHolding] = Field(default_factory=list)
    watchlist: list[BookWatchItem] = Field(default_factory=list)
    default_shocks: dict[str, float] = Field(default_factory=dict)

    @field_validator("updated_at", mode="before")
    @classmethod
    def _parse_updated_at(cls, value: object) -> date | None:
        if value is None or value == "":
            return None
        if isinstance(value, date):
            return value
        return date.fromisoformat(str(value))


def load_cio_book(path: Path | None = None) -> CIOBook | None:
    """Load and strictly validate a CIO book YAML file.

    Returns ``None`` when the file does not exist so callers can fall back cleanly.
    """
    target = path if path is not None else DEFAULT_CIO_BOOK_PATH
    if not target.exists():
        return None
    with target.open(encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{target}: CIO book must be a YAML mapping")
    return CIOBook.model_validate(raw)


def book_held_tickers(book: CIOBook | None) -> list[str]:
    """Deduplicated uppercased tickers held in the CIO book."""
    if book is None:
        return []
    return list(dict.fromkeys(h.ticker.strip().upper() for h in book.holdings if h.ticker.strip()))


def book_watch_tickers(book: CIOBook | None) -> list[str]:
    """Deduplicated uppercased tickers on the CIO watchlist."""
    if book is None:
        return []
    return list(dict.fromkeys(w.ticker.strip().upper() for w in book.watchlist if w.ticker.strip()))


def book_custom_kills(book: CIOBook | None) -> dict[str, list[KillCondition]]:
    """Map of uppercased holding ticker -> custom KillCondition list."""
    if book is None:
        return {}
    out: dict[str, list[KillCondition]] = {}
    for holding in book.holdings:
        if holding.kill_conditions:
            key = holding.ticker.strip().upper()
            out.setdefault(key, []).extend(holding.kill_conditions)
    return out

