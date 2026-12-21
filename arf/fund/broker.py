"""Broker protocol and deterministic simulated broker for backtests."""

from __future__ import annotations

from math import isfinite
from typing import Protocol, runtime_checkable

from arf.fund.models import Fill, Order, Position


@runtime_checkable
class Broker(Protocol):
    """Protocol that all brokers must satisfy.

    Contract: place_order either fills the order COMPLETELY and returns a
    Fill, or raises — no partial fills, no silent drops.
    """

    def positions(self) -> dict[str, Position]:
        """Current holdings keyed by ticker. A copy; no zero-share rows."""
        ...

    def cash(self) -> float: ...

    def place_order(self, order: Order) -> Fill: ...


class SimBroker:
    """In-memory broker: signed positions plus a cash balance.

    Fills every order completely, exactly at the order's reference price.
    Margin is not modeled: cash may go negative and stays visible.
    """

    def __init__(self, cash: float) -> None:
        self._cash = cash
        self._shares: dict[str, int] = {}

    def positions(self) -> dict[str, Position]:
        return {
            t: Position(ticker=t, shares=s)
            for t, s in self._shares.items()
            if s != 0
        }

    def cash(self) -> float:
        return self._cash

    def place_order(self, order: Order) -> Fill:
        if not isfinite(order.price) or order.price <= 0:
            raise ValueError(
                f"cannot fill {order.ticker} at price {order.price} — "
                "the caller must price every order"
            )

        if order.side == "buy":
            self._shares[order.ticker] = self._shares.get(order.ticker, 0) + order.quantity
            self._cash -= order.quantity * order.price
        else:
            self._shares[order.ticker] = self._shares.get(order.ticker, 0) - order.quantity
            self._cash += order.quantity * order.price

        if self._shares[order.ticker] == 0:
            del self._shares[order.ticker]

        return Fill(
            ticker=order.ticker,
            side=order.side,
            quantity=order.quantity,
            price=order.price,
        )
