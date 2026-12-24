"""Core data models and minimal price-client protocol for the ARF fund kernel.

Carved out from `hedge_fund/models.py`, `hedge_fund/data/models.py`,
`hedge_fund/data/protocol.py`, and `hedge_fund/brokers/models.py` at commit
`0b0f366`. Unused fundamental, insider-trade, news, earnings, and filing models
have been removed.
"""

from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

# ---------------------------------------------------------------------------
# Signals
# ---------------------------------------------------------------------------


class Signal(BaseModel):
    """A view from an alpha model — conviction on a ticker at a point in time.

    This is the output of any AlphaModel. The generator is the AlphaModel;
    the thing it generates is a Signal.
    """
    model_config = ConfigDict(extra="forbid")

    model_name: str = Field(description="which alpha model produced it, e.g. 'arf'")
    ticker: str
    date: str = Field(description="as-of date the view was formed (YYYY-MM-DD)")
    value: float = Field(description="conviction from -1.0 (bearish) to +1.0 (bullish)")
    reasoning: str | None = None
    components: dict[str, float] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class QuantSignals(BaseModel):
    """All signals for a single ticker on a single date."""
    model_config = ConfigDict(extra="forbid")

    ticker: str
    date: str
    signals: dict[str, Signal] = Field(default_factory=dict)
    composite_score: float | None = None


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------


class Price(BaseModel):
    """Single OHLCV bar."""

    model_config = ConfigDict(extra="ignore")

    open: float
    close: float
    high: float
    low: float
    volume: int
    time: str


class PriceSnapshot(BaseModel):
    """Single observation of the last trade."""

    model_config = ConfigDict(extra="ignore")

    ticker: str
    price: float
    time: str
    day_change: float | None = None
    day_change_percent: float | None = None


@runtime_checkable
class PriceClient(Protocol):
    """Minimal price-only data provider protocol required by the fund kernel.

    Contract: empty list / None means the data genuinely doesn't exist.
    Infrastructure failures must raise so missing data is never confused with
    "no signal".
    """

    def get_prices(
        self,
        ticker: str,
        start_date: str,
        end_date: str,
        interval: str = "day",
        interval_multiplier: int = 1,
        **kwargs: Any,
    ) -> list[Price]: ...

    def get_snapshot(self, ticker: str) -> PriceSnapshot | None: ...


# ---------------------------------------------------------------------------
# Broker models
# ---------------------------------------------------------------------------


class Position(BaseModel):
    """Signed share count in one ticker. Negative = short."""
    model_config = ConfigDict(extra="forbid")

    ticker: str
    shares: int


class Order(BaseModel):
    """An instruction to trade. `price` is the caller's reference price."""
    model_config = ConfigDict(extra="forbid")

    ticker: str
    side: Literal["buy", "sell"]
    quantity: int = Field(gt=0)
    price: float


class Fill(BaseModel):
    """An executed order at its actual fill price."""
    model_config = ConfigDict(extra="forbid")

    ticker: str
    side: Literal["buy", "sell"]
    quantity: int
    price: float
