"""Session calendar, intraday bar grid, and pricing clocks.

Carved out from `hedge_fund/data/{sessions,bars}.py` and
`hedge_fund/pipeline/clock.py` at commit `0b0f366`.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date as _date
from datetime import datetime, time, timedelta
from math import isfinite
from typing import TYPE_CHECKING, Protocol
from zoneinfo import ZoneInfo

from arf.fund.models import Price, PriceClient, PriceSnapshot

if TYPE_CHECKING:
    from arf.fund.spec import FundSpec, TradingWindow

NEW_YORK = ZoneInfo("America/New_York")
_FORMAT = "%Y-%m-%dT%H:%M:%S"


# ---------------------------------------------------------------------------
# Completed daily sessions
# ---------------------------------------------------------------------------


def completed_through() -> str:
    """Exclude the current New York date, even after market close."""
    return (datetime.now(NEW_YORK).date() - timedelta(days=1)).isoformat()


def previous_day(day: str) -> str:
    return (_date.fromisoformat(day) - timedelta(days=1)).isoformat()


def session_closes(
    data: PriceClient,
    benchmark: str,
    start: str,
    end: str,
) -> dict[str, float]:
    end = min(end, completed_through())
    if start > end:
        return {}
    bars = data.get_prices(benchmark, start, end)
    closes = {bar.time[:10]: bar.close for bar in bars if start <= bar.time[:10] <= end}
    for day, close in closes.items():
        if not isfinite(close) or close <= 0:
            raise ValueError(f"{benchmark}: close on {day} must be finite and positive")
    return dict(sorted(closes.items()))


# ---------------------------------------------------------------------------
# Intraday session grid
# ---------------------------------------------------------------------------


def is_intraday(session: str) -> bool:
    """A bar key carries a time; a daily key is a bare date."""
    return len(session) > 10


def session_date(session: str) -> str:
    """The New York date a session (daily or bar) belongs to."""
    return session[:10]


def bar_grid(day: str, interval_seconds: int, window: TradingWindow) -> list[str]:
    """Every bar in *day*'s window, in order. The last bar is the window's end."""
    return [_key(day, s) for s in _grid_seconds(interval_seconds, window)]


def current_bar(now: datetime, interval_seconds: int, window: TradingWindow) -> str | None:
    """The most recent bar boundary at or before *now* on *now*'s New York
    day, or None before the day's first bar."""
    local = now.astimezone(NEW_YORK)
    day = local.date().isoformat()
    elapsed = local.hour * 3600 + local.minute * 60 + local.second
    start, end = window.start_seconds, window.end_seconds
    if elapsed < start:
        return None
    if elapsed >= end:
        return _key(day, end)
    return _key(day, start + ((elapsed - start) // interval_seconds) * interval_seconds)


def next_bar(now: datetime, interval_seconds: int, window: TradingWindow) -> datetime:
    """The first bar boundary strictly after *now*, as an aware New York datetime."""
    local = now.astimezone(NEW_YORK)
    day = local.date()
    elapsed = local.hour * 3600 + local.minute * 60 + local.second
    for second in _grid_seconds(interval_seconds, window):
        if second > elapsed:
            return _at(day, second)
    day += timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return _at(day, window.start_seconds)


def previous_bar(session: str, interval_seconds: int, window: TradingWindow) -> str:
    """The bar before *session* on the grid; the prior weekday's last bar
    when *session* opens its day."""
    day, elapsed = _split(session)
    seconds = _grid_seconds(interval_seconds, window)
    earlier = [s for s in seconds if s < elapsed]
    if earlier:
        return _key(day.isoformat(), earlier[-1])
    day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return _key(day.isoformat(), seconds[-1])


def bars_per_day(interval_seconds: int, window: TradingWindow) -> int:
    return len(_grid_seconds(interval_seconds, window))


def bars_between(after: str, before: str, interval_seconds: int, window: TradingWindow) -> int:
    """How many grid bars on weekdays fall strictly between two sessions."""
    seconds = _grid_seconds(interval_seconds, window)
    start_day = _date.fromisoformat(after[:10])
    end_day, end_elapsed = _split(before)
    start_elapsed = _split(after)[1] if is_intraday(after) else window.end_seconds
    count = 0
    day = start_day
    while day <= end_day:
        if day.weekday() < 5:
            for second in seconds:
                if (day > start_day or second > start_elapsed) and (
                    day < end_day or second < end_elapsed
                ):
                    count += 1
        day += timedelta(days=1)
    return count


def to_key(moment: datetime) -> str:
    """An aware datetime as a bar key, in New York."""
    return moment.astimezone(NEW_YORK).strftime(_FORMAT)


def is_last_bar(session: str, window: TradingWindow) -> bool:
    """Whether *session* is its day's closing bar (the window's end)."""
    return _split(session)[1] == window.end_seconds


def bar_time(session: str) -> datetime:
    """A bar key as an aware New York datetime."""
    return datetime.strptime(session, _FORMAT).replace(tzinfo=NEW_YORK)


def _grid_seconds(interval_seconds: int, window: TradingWindow) -> list[int]:
    if interval_seconds <= 0:
        raise ValueError(f"interval must be positive, got {interval_seconds}")
    start, end = window.start_seconds, window.end_seconds
    seconds = list(range(start, end, interval_seconds))
    if seconds[-1] != end:
        seconds.append(end)
    return seconds


def _key(day: str, seconds: int) -> str:
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{day}T{hours:02d}:{minutes:02d}:{secs:02d}"


def _split(session: str) -> tuple[_date, int]:
    moment = datetime.strptime(session, _FORMAT)
    return moment.date(), moment.hour * 3600 + moment.minute * 60 + moment.second


def _at(day: _date, seconds: int) -> datetime:
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return datetime.combine(day, time(hours, minutes, secs), tzinfo=NEW_YORK)


# ---------------------------------------------------------------------------
# Pricing clocks
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Marked:
    """Prices at a session, and — when from live prints — each print's timestamp."""

    prices: dict[str, float]
    times: dict[str, str] | None = None


class MissingPriceError(ValueError):
    """Raised when a requested session has no bar or live quote."""


class Clock(Protocol):
    def is_complete(self, session: str) -> bool:
        """May the engine look at *session* yet?"""
        ...

    def previous(self, session: str) -> str:
        """The information cutoff for a decision executing at *session*."""
        ...

    def marks(self, tickers: list[str], session: str) -> Marked:
        """A finite, positive price for every name at exactly *session*; raises otherwise."""
        ...

    def session_date(self, session: str) -> str:
        """The New York date *session* falls on."""
        ...


class DailyClock:
    """Sessions are completed NY dates marked at daily closes."""

    def __init__(self, data: PriceClient) -> None:
        self._data = data

    def is_complete(self, session: str) -> bool:
        return session <= completed_through()

    def previous(self, session: str) -> str:
        return previous_day(session)

    def marks(self, tickers: list[str], session: str) -> Marked:
        return Marked(prices=exact_marks(tickers, session, self._data))

    def session_date(self, session: str) -> str:
        return session


def exact_marks(tickers: list[str], session: str, data_client: PriceClient) -> dict[str, float]:
    """Require a finite, positive close for every name on the exact session."""
    if session > completed_through():
        raise ValueError(f"{session}: daily prices are not yet complete")
    marks: dict[str, float] = {}
    for ticker in sorted(set(tickers)):
        bars = data_client.get_prices(ticker, session, session)
        matches = [bar for bar in bars if bar.time[:10] == session]
        if not matches:
            raise ValueError(f"{ticker}: missing close on {session}; cannot value the book or execute")
        close = max(matches, key=lambda bar: bar.time).close
        _positive(ticker, session, close)
        marks[ticker] = close
    return marks


class BarClock:
    """A minute fund over history: marks come from 1-minute bars."""

    def __init__(self, data: PriceClient, interval_seconds: int, window: TradingWindow) -> None:
        self._data = data
        self._interval = interval_seconds
        self._window = window
        self._days: dict[tuple[str, str], list[tuple[str, Price]]] = {}

    def is_complete(self, session: str) -> bool:
        return session_date(session) <= completed_through()

    def previous(self, session: str) -> str:
        return previous_bar(session, self._interval, self._window)

    def session_date(self, session: str) -> str:
        return session_date(session)

    def marks(self, tickers: list[str], session: str) -> Marked:
        if not self.is_complete(session):
            raise ValueError(f"{session}: minute bars are not yet complete")
        prices: dict[str, float] = {}
        for ticker in sorted(set(tickers)):
            price = self._price_at(ticker, session)
            _positive(ticker, session, price)
            prices[ticker] = price
        return Marked(prices=prices)

    def _price_at(self, ticker: str, session: str) -> float:
        day = session_date(session)
        bars = self._day(ticker, day)
        before = [bar for key, bar in bars if key < session]
        if before:
            return before[-1].close
        at = [bar for key, bar in bars if key == session]
        if at:
            return at[0].open
        raise MissingPriceError(
            f"{ticker}: no minute bar at or before {session}; cannot value the book or execute"
        )

    def _day(self, ticker: str, day: str) -> list[tuple[str, Price]]:
        key = (ticker, day)
        if key not in self._days:
            bars = self._data.get_prices(
                ticker, day, day, interval="minute", interval_multiplier=1
            )
            keyed = sorted((bar_key(bar.time), bar) for bar in bars)
            self._days[key] = [(k, bar) for k, bar in keyed if k[:10] == day]
        return self._days[key]


def bar_key(time_str: str) -> str:
    """A bar's timestamp as a NY-local session key, whatever zone it came in."""
    moment = datetime.fromisoformat(time_str.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=NEW_YORK)
    return moment.astimezone(NEW_YORK).strftime(_FORMAT)


class LiveClock:
    """A minute fund in the present: marks are the latest prints."""

    def __init__(
        self,
        data: PriceClient,
        interval_seconds: int,
        window: TradingWindow,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(NEW_YORK),
    ) -> None:
        self._data = data
        self._interval = interval_seconds
        self._window = window
        self._now = now
        self._session: str | None = None
        self._prints: dict[str, PriceSnapshot] = {}

    def is_complete(self, session: str) -> bool:
        return bar_time(session) <= self._now()

    def previous(self, session: str) -> str:
        return previous_bar(session, self._interval, self._window)

    def session_date(self, session: str) -> str:
        return session_date(session)

    def current(self) -> str | None:
        return current_bar(self._now(), self._interval, self._window)

    def observe(self, tickers: list[str], session: str) -> dict[str, PriceSnapshot]:
        """Take the prints for *session*: all names together, now."""
        if session != self._session:
            self._session, self._prints = session, {}
        missing = sorted(set(tickers) - set(self._prints))
        no_quote: list[str] = []
        if missing:
            with ThreadPoolExecutor(max_workers=min(8, len(missing))) as pool:
                for ticker, snapshot in zip(
                    missing, pool.map(self._data.get_snapshot, missing), strict=True
                ):
                    if snapshot is None:
                        no_quote.append(ticker)
                    else:
                        self._prints[ticker] = snapshot
        if no_quote:
            raise MissingPriceError(f"{no_quote[0]}: no quote; cannot value the book or execute")
        return {t: self._prints[t] for t in tickers}

    def marks(self, tickers: list[str], session: str) -> Marked:
        if not self.is_complete(session):
            raise ValueError(f"{session}: that bar has not closed yet")
        prints = self.observe(sorted(set(tickers)), session)
        for ticker, snapshot in prints.items():
            _positive(ticker, session, snapshot.price)
        return Marked(
            prices={t: s.price for t, s in prints.items()},
            times={t: s.time for t, s in prints.items()},
        )


def clock_for(spec: FundSpec, data: PriceClient, *, live: bool = False) -> Clock:
    """The clock a mandate runs on: daily closes, or bars."""
    if not spec.is_intraday:
        return DailyClock(data)
    if live:
        return LiveClock(data, spec.interval_seconds, spec.window)
    return BarClock(data, spec.interval_seconds, spec.window)


def execution_policy(session: str) -> str:
    return "next_bar" if is_intraday(session) else "next_close"


def _positive(ticker: str, session: str, price: float) -> None:
    if not isfinite(price) or price <= 0:
        raise ValueError(f"{ticker}: price at {session} must be finite and positive, got {price}")
