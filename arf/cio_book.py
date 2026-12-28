"""Strict loader and MTM evaluator for dual operational CIO portfolios (config/cio_book.yaml)."""
from __future__ import annotations

import logging
import os
import tempfile
import threading
from datetime import date
from pathlib import Path
from typing import Any, Literal

import pandas as pd
import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from arf import storage
from arf.agent.schemas import KillCondition
from arf.fetchers.fx import (
    DEFAULT_CHF,
    DEFAULT_CNY,
    DEFAULT_DKK,
    DEFAULT_EUR,
    DEFAULT_GBP,
    DEFAULT_HKD,
)

log = logging.getLogger(__name__)

DEFAULT_CIO_BOOK_PATH = Path(__file__).resolve().parents[1] / "config" / "cio_book.yaml"

# Live copy published to GCS so rotations ship without rebuilding the images.
# Override the object key with CIO_BOOK_GCS_OBJECT if needed.
DEFAULT_CIO_BOOK_GCS_OBJECT = "config/cio_book.yaml"

# (bucket, object_name) -> (generation, parsed book, materialized local path)
_GCS_BOOK_CACHE: dict[tuple[str, str], tuple[int | None, CIOBook, Path]] = {}
# Streamlit serves concurrent sessions from one process; serialize refreshes.
_GCS_BOOK_LOCK = threading.Lock()

CURRENCY_SYMBOLS: dict[str, str] = {
    "USD": "$",
    "CNY": "¥",
    "HKD": "HK$",
    "EUR": "€",
    "CHF": "CHF ",
    "DKK": "DKK ",
    "GBP": "£",
}

_FALLBACK_FX_PER_USD: dict[str, float] = {
    "USD": 1.0,
    "CNY": DEFAULT_CNY,
    "HKD": DEFAULT_HKD,
    "EUR": DEFAULT_EUR,
    "CHF": DEFAULT_CHF,
    "DKK": DEFAULT_DKK,
    "GBP": DEFAULT_GBP,
}


class BookHolding(BaseModel):
    """A single real or model portfolio holding monitored by the CIO Watchdog."""

    model_config = ConfigDict(extra="forbid")

    ticker: str = Field(min_length=1)
    leg: str | None = None
    weight_target: float | None = Field(default=None, ge=0.0, le=1.0)
    shares: float | None = Field(default=None, ge=0.0)
    cost_basis: float | None = Field(default=None, gt=0.0)
    currency: str | None = None
    cost_fx_rate: float | None = Field(
        default=None,
        gt=0.0,
        description="Inception multiplier converting holding trading currency -> portfolio base currency.",
    )
    thesis: str = ""
    kill_conditions: list[KillCondition] = Field(default_factory=list)

    @field_validator("ticker")
    @classmethod
    def _normalize_ticker(cls, value: str) -> str:
        return value.strip().upper()


class BookTrade(BaseModel):
    """One executed trade entry in an operational portfolio ledger.

    Currency basis:
    - ``price`` is quoted in ``currency`` (the trade's trading currency).
    - ``fx_rate`` converts ``currency`` -> portfolio base currency (required
      when cross-currency; defaults to ``1.0`` when same currency).
    - ``cost_fx_rate`` optionally captures the original holding's cost FX
      multiplier for cross-currency SELL trades so pre-trade reverse-replay
      reconstructs exact local cost basis.
    - ``realized_pnl`` is denominated in the **portfolio base currency**
      (required on SELL, forbidden on BUY).
    """

    model_config = ConfigDict(extra="forbid")

    trade_date: date
    action: Literal["BUY", "SELL"]
    ticker: str = Field(min_length=1)
    shares: float = Field(gt=0.0)
    price: float = Field(gt=0.0)
    currency: str = "USD"
    fx_rate: float | None = Field(
        default=None,
        gt=0.0,
        description="Execution multiplier converting trade currency -> portfolio base currency.",
    )
    cost_fx_rate: float | None = Field(
        default=None,
        gt=0.0,
        description="Original holding cost FX multiplier for cross-currency SELL reverse-replay.",
    )
    realized_pnl: float | None = Field(
        default=None,
        description="Realized P&L in portfolio base currency (required on SELL, forbidden on BUY).",
    )
    rationale: str = ""

    @field_validator("trade_date", mode="before")
    @classmethod
    def _parse_trade_date(cls, value: object) -> date:
        if isinstance(value, date):
            return value
        return date.fromisoformat(str(value))

    @field_validator("ticker", "currency")
    @classmethod
    def _normalize_upper(cls, value: str) -> str:
        return value.strip().upper()

    @model_validator(mode="after")
    def _validate_trade_semantics(self) -> BookTrade:
        if self.action == "SELL" and self.realized_pnl is None:
            raise ValueError("SELL trade must specify realized_pnl (in portfolio base currency)")
        if self.action == "BUY" and self.realized_pnl is not None:
            raise ValueError("BUY trade must not specify realized_pnl")
        return self


class PortfolioBook(BaseModel):
    """One operational portfolio ledger (e.g. China A+HK ¥100K, US $10K)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    name_en: str | None = None
    leg: Literal["US", "China", "Global"]
    currency: Literal["USD", "CNY", "HKD"]
    inception_date: date
    initial_capital: float = Field(gt=0.0)
    cash_reserve: float = Field(default=0.0, ge=0.0)
    realized_pnl: float = 0.0
    benchmark: str = Field(min_length=1)
    mandate_path: str | None = None
    holdings: list[BookHolding] = Field(default_factory=list)
    trade_log: list[BookTrade] = Field(default_factory=list)

    @field_validator("inception_date", mode="before")
    @classmethod
    def _parse_inception_date(cls, value: object) -> date:
        if isinstance(value, date):
            return value
        return date.fromisoformat(str(value))

    @model_validator(mode="after")
    def _validate_holdings_for_ledger(self) -> PortfolioBook:
        base_ccy = self.currency.strip().upper()
        total_cost_base = 0.0
        for h in self.holdings:
            if h.shares is None or h.shares <= 0:
                raise ValueError(
                    f"portfolio {self.id!r} holding {h.ticker}: shares must be > 0"
                )
            if h.cost_basis is None or h.cost_basis <= 0:
                raise ValueError(
                    f"portfolio {self.id!r} holding {h.ticker}: cost_basis must be > 0"
                )
            holding_ccy = _infer_currency(h.ticker, h.currency)
            if holding_ccy != base_ccy and (h.cost_fx_rate is None or h.cost_fx_rate <= 0):
                raise ValueError(
                    f"portfolio {self.id!r} holding {h.ticker} ({holding_ccy}->{base_ccy}): "
                    "cost_fx_rate is required for cross-currency holdings"
                )
            entry_fx = 1.0 if holding_ccy == base_ccy else float(h.cost_fx_rate)
            total_cost_base += float(h.shares) * float(h.cost_basis) * entry_fx

        for t in self.trade_log:
            if t.trade_date < self.inception_date:
                raise ValueError(
                    f"portfolio {self.id!r} trade {t.ticker} ({t.trade_date}): "
                    f"trade_date cannot precede inception_date ({self.inception_date})"
                )
            trade_ccy = _infer_currency(t.ticker, t.currency)
            if trade_ccy != base_ccy and (t.fx_rate is None or t.fx_rate <= 0):
                raise ValueError(
                    f"portfolio {self.id!r} trade {t.ticker} ({trade_ccy}->{base_ccy}): "
                    "fx_rate is required for cross-currency trades"
                )
            if trade_ccy == base_ccy and t.fx_rate is not None and abs(t.fx_rate - 1.0) > 1e-6:
                raise ValueError(
                    f"portfolio {self.id!r} trade {t.ticker}: "
                    "same-currency trade fx_rate must be 1.0"
                )

        logged_realized = sum(
            float(t.realized_pnl)
            for t in self.trade_log
            if t.action == "SELL" and t.realized_pnl is not None
        )
        if abs(self.realized_pnl - logged_realized) > 0.05:
            raise ValueError(
                f"portfolio {self.id!r}: realized_pnl ({self.realized_pnl:.2f}) "
                f"does not match sum of SELL trade_log entries ({logged_realized:.2f})"
            )

        expected_capital = self.initial_capital + self.realized_pnl
        actual_capital = total_cost_base + self.cash_reserve
        if abs(actual_capital - expected_capital) > 0.10:
            raise ValueError(
                f"portfolio {self.id!r}: cost_invested ({total_cost_base:.2f}) + "
                f"cash_reserve ({self.cash_reserve:.2f}) = {actual_capital:.2f} != "
                f"initial_capital + realized_pnl ({expected_capital:.2f})"
            )
        return self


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
    portfolios: list[PortfolioBook] = Field(default_factory=list)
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


def reset_cio_book_cache() -> None:
    """Clear the in-process GCS CIO book cache (used by tests)."""
    with _GCS_BOOK_LOCK:
        _GCS_BOOK_CACHE.clear()


def _cio_book_gcs_object() -> str:
    return (
        os.getenv("CIO_BOOK_GCS_OBJECT", "").strip() or DEFAULT_CIO_BOOK_GCS_OBJECT
    )


def _cio_book_gcs_bucket() -> str:
    return os.getenv("GCS_BUCKET", "").strip()


def _materialized_book_path(bucket: str, object_name: str, generation: int | None) -> Path:
    """Local cache file where the GCS book bytes are materialized for path consumers.

    The path embeds bucket, object, and generation so that downstream caches
    keyed on the path (e.g. Streamlit's ``_cached_decision_packet``) invalidate
    automatically when a new rotation is published, and two buckets never share
    a materialized file.
    """
    safe_bucket = bucket.replace("/", "_") or "default-bucket"
    safe_name = object_name.strip("/").replace("/", "_")
    gen_tag = f"gen{generation}" if generation is not None else "genunknown"
    return Path(tempfile.gettempdir()) / f"arf-gcs-cio-book-{safe_bucket}-{safe_name}-{gen_tag}"


def _parse_cio_book_text(text: str, source: str) -> CIOBook:
    raw = yaml.safe_load(text) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{source}: CIO book must be a YAML mapping")
    return CIOBook.model_validate(raw)


def _write_materialized_book(local_path: Path, data: bytes) -> None:
    """Atomically write *data* to *local_path* via a unique sibling temp file."""
    local_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(local_path.parent), prefix=f".{local_path.name}.", suffix=".part"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, local_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _load_gcs_cio_book(bucket: str, object_name: str) -> tuple[CIOBook, Path] | None:
    """Load the CIO book published to GCS, cached per (bucket, object, generation).

    Returns ``(book, materialized_local_path)`` or ``None`` when the object is
    absent or invalid (callers then fall back to the baked
    ``config/cio_book.yaml``). On transient transport errors the last-known-good
    cached book is preferred over the stale baked copy. Never raises: a broken
    GCS config must not take down the webapp or pipeline.
    """
    key = (bucket, object_name.strip("/"))
    with _GCS_BOOK_LOCK:
        try:
            generation = storage.get_object_generation(object_name)
            if generation is None:
                log.info(
                    "CIO book %s not found in GCS — using baked config", object_name
                )
                return None
            cached = _GCS_BOOK_CACHE.get(key)
            if cached is not None and cached[0] == generation and cached[2].exists():
                return cached[1], cached[2]

            fetched = storage.fetch_object(object_name)
            if fetched is None:
                return None
            book = _parse_cio_book_text(
                fetched.data.decode("utf-8"), source=f"gs://{bucket}/{object_name}"
            )
            resolved_generation = (
                fetched.generation if fetched.generation is not None else generation
            )
            local_path = _materialized_book_path(bucket, object_name, resolved_generation)
            _write_materialized_book(local_path, fetched.data)
            _GCS_BOOK_CACHE[key] = (resolved_generation, book, local_path)
            log.info(
                "Loaded CIO book from gs://%s/%s (gen=%s)",
                bucket,
                object_name,
                resolved_generation,
            )
            return book, local_path
        except (ValidationError, ValueError, yaml.YAMLError) as exc:
            log.error(
                "Invalid CIO book %s in GCS — falling back to baked config: %s",
                object_name,
                exc,
            )
            return None
        except Exception as exc:  # noqa: BLE001 — GCS book must never take down the app
            cached = _GCS_BOOK_CACHE.get(key)
            if cached is not None and cached[2].exists():
                log.warning(
                    "Could not refresh CIO book %s from GCS — serving cached gen=%s: %s",
                    object_name,
                    cached[0],
                    exc,
                )
                return cached[1], cached[2]
            log.warning(
                "Could not load CIO book %s from GCS — falling back to baked config: %s",
                object_name,
                exc,
            )
            return None


def resolve_cio_book_path(path: Path | None = None) -> Path:
    """Return the local file path backing the active CIO book.

    An explicit *path* always wins (CLI overrides, tests). Otherwise, in GCS
    mode, the published GCS object (if present and valid) is materialized to a
    local cache file so path-based consumers pick it up; if not, the baked
    ``config/cio_book.yaml`` is returned.
    """
    if path is not None:
        return path
    if storage.is_gcs_mode():
        loaded = _load_gcs_cio_book(_cio_book_gcs_bucket(), _cio_book_gcs_object())
        if loaded is not None:
            return loaded[1]
    return DEFAULT_CIO_BOOK_PATH


def load_cio_book(path: Path | None = None) -> CIOBook | None:
    """Load and strictly validate the CIO book.

    Resolution order:
    1. an explicit *path* (bypasses GCS);
    2. in GCS mode, the published GCS object ``CIO_BOOK_GCS_OBJECT`` (default
       ``config/cio_book.yaml``), cached per object generation so a new
       rotation is picked up without restarting or redeploying;
    3. the baked ``config/cio_book.yaml`` fallback.

    Returns ``None`` when the resolved file does not exist so callers can fall
    back cleanly.
    """
    if path is None and storage.is_gcs_mode():
        loaded = _load_gcs_cio_book(_cio_book_gcs_bucket(), _cio_book_gcs_object())
        if loaded is not None:
            return loaded[0]
        target = DEFAULT_CIO_BOOK_PATH
    else:
        target = path if path is not None else DEFAULT_CIO_BOOK_PATH
    if not target.exists():
        return None
    return _parse_cio_book_text(target.read_text(encoding="utf-8"), source=str(target))


def _iter_all_holdings(book: CIOBook) -> list[BookHolding]:
    items = list(book.holdings)
    for portfolio in book.portfolios:
        items.extend(portfolio.holdings)
    return items


def book_held_tickers(book: CIOBook | None) -> list[str]:
    """Deduplicated uppercased tickers held across top-level holdings and all portfolios."""
    if book is None:
        return []
    return list(
        dict.fromkeys(
            h.ticker.strip().upper() for h in _iter_all_holdings(book) if h.ticker.strip()
        )
    )


def book_watch_tickers(book: CIOBook | None) -> list[str]:
    """Deduplicated uppercased tickers on the CIO watchlist."""
    if book is None:
        return []
    return list(dict.fromkeys(w.ticker.strip().upper() for w in book.watchlist if w.ticker.strip()))


def book_custom_kills(book: CIOBook | None) -> dict[str, list[KillCondition]]:
    """Map of uppercased holding ticker -> custom KillCondition list across all books."""
    if book is None:
        return {}
    out: dict[str, list[KillCondition]] = {}
    for holding in _iter_all_holdings(book):
        if holding.kill_conditions:
            key = holding.ticker.strip().upper()
            out.setdefault(key, []).extend(holding.kill_conditions)
    return out


def get_portfolio(book: CIOBook | None, portfolio_id: str) -> PortfolioBook | None:
    """Look up a PortfolioBook by id."""
    if book is None:
        return None
    for portfolio in book.portfolios:
        if portfolio.id == portfolio_id:
            return portfolio
    return None


def _infer_currency(ticker: str, declared: str | None = None) -> str:
    if declared and declared.strip():
        return declared.strip().upper()
    t = ticker.strip().upper()
    if t.endswith((".SZ", ".SH")):
        return "CNY"
    if t.endswith(".HK"):
        return "HKD"
    return "USD"


def _fx_multiplier(
    from_ccy: str,
    to_ccy: str,
    fx_rates: dict[str, float],
) -> float:
    if from_ccy == to_ccy:
        return 1.0
    from_rate = fx_rates.get(from_ccy) or _FALLBACK_FX_PER_USD.get(from_ccy, 1.0)
    to_rate = fx_rates.get(to_ccy) or _FALLBACK_FX_PER_USD.get(to_ccy, 1.0)
    if from_rate <= 0:
        return 1.0
    return to_rate / from_rate


def _extract_observed_fx_rates(snapshot_df: pd.DataFrame) -> dict[str, float]:
    """Return only valid positive USD->local FX rates actually present in *snapshot_df*."""
    rates: dict[str, float] = {}
    if not snapshot_df.empty and {"currency", "fx_rate_usd"}.issubset(snapshot_df.columns):
        for _, r in snapshot_df.iterrows():
            ccy = r.get("currency")
            fx = r.get("fx_rate_usd")
            if pd.notna(ccy) and pd.notna(fx):
                try:
                    fx_f = float(fx)
                    if fx_f > 0:
                        rates[str(ccy).strip().upper()] = fx_f
                except (TypeError, ValueError):
                    pass
    return rates


def extract_snapshot_fx_rates(snapshot_df: pd.DataFrame) -> dict[str, float]:
    """Return USD->local FX rates overlaid from *snapshot_df* onto shared defaults."""
    return {**_FALLBACK_FX_PER_USD, **_extract_observed_fx_rates(snapshot_df)}


def _reconstruct_ledger_as_of(
    portfolio: PortfolioBook,
    as_of: date | None,
) -> tuple[list[BookHolding], float, float, list[BookTrade]]:
    """Reverse-replay trades after *as_of* to reconstruct the point-in-time book.

    Returns ``(holdings, cash_reserve, realized_pnl, visible_trades)`` matching
    the ledger state at the close of *as_of* without mutating *portfolio*.
    """
    if as_of is None or not any(t.trade_date > as_of for t in portfolio.trade_log):
        return (
            list(portfolio.holdings),
            float(portfolio.cash_reserve),
            float(portfolio.realized_pnl),
            list(portfolio.trade_log),
        )

    base_ccy = portfolio.currency.upper()
    by_ticker: dict[str, BookHolding] = {
        h.ticker.strip().upper(): h.model_copy(deep=True)
        for h in portfolio.holdings
    }
    cash = float(portfolio.cash_reserve)
    realized = float(portfolio.realized_pnl)

    future_trades = [
        (idx, t) for idx, t in enumerate(portfolio.trade_log) if t.trade_date > as_of
    ]
    for _, t in sorted(future_trades, key=lambda pair: (pair[1].trade_date, pair[0]), reverse=True):
        ticker = t.ticker.strip().upper()
        trade_ccy = _infer_currency(ticker, t.currency)
        trade_fx = 1.0 if trade_ccy == base_ccy else float(t.fx_rate or 1.0)
        proceeds_base = float(t.shares) * float(t.price) * trade_fx

        if t.action == "BUY":
            cash += proceeds_base
            if ticker in by_ticker:
                cur = by_ticker[ticker]
                cur_shares = float(cur.shares or 0.0)
                rem_shares = cur_shares - float(t.shares)
                if rem_shares <= 1e-9:
                    del by_ticker[ticker]
                else:
                    cur_ccy = _infer_currency(cur.ticker, cur.currency)
                    cur_fx = 1.0 if cur_ccy == base_ccy else float(cur.cost_fx_rate or 1.0)
                    pre_cost_base = cur_shares * float(cur.cost_basis or 0.0) * cur_fx - proceeds_base
                    cur.shares = rem_shares
                    cur.cost_basis = max(pre_cost_base / (rem_shares * cur_fx), 1e-6)
        else:
            sell_realized = float(t.realized_pnl or 0.0)
            cash -= proceeds_base
            realized -= sell_realized
            restored_cost_base = proceeds_base - sell_realized
            restored_fx = (
                1.0
                if trade_ccy == base_ccy
                else float(t.cost_fx_rate if t.cost_fx_rate is not None else trade_fx)
            )
            restored_cost_basis = max(restored_cost_base / (float(t.shares) * restored_fx), 1e-6)
            if ticker in by_ticker:
                cur = by_ticker[ticker]
                cur_shares = float(cur.shares or 0.0)
                cur_ccy = _infer_currency(cur.ticker, cur.currency)
                cur_fx = 1.0 if cur_ccy == base_ccy else float(cur.cost_fx_rate or 1.0)
                new_shares = cur_shares + float(t.shares)
                new_cost_base = cur_shares * float(cur.cost_basis or 0.0) * cur_fx + restored_cost_base
                cur.shares = new_shares
                cur.cost_basis = max(new_cost_base / (new_shares * cur_fx), 1e-6)
            else:
                by_ticker[ticker] = BookHolding(
                    ticker=ticker,
                    leg=portfolio.leg,
                    shares=float(t.shares),
                    cost_basis=restored_cost_basis,
                    currency=trade_ccy,
                    cost_fx_rate=restored_fx,
                    thesis=t.rationale,
                )

    if abs(cash) < 1e-6:
        cash = 0.0
    if abs(realized) < 1e-6:
        realized = 0.0
    effective_trades = [t for t in portfolio.trade_log if t.trade_date <= as_of]
    return list(by_ticker.values()), cash, realized, effective_trades


def evaluate_portfolio_mtm(
    portfolio: PortfolioBook,
    snapshot_df: pd.DataFrame,
    latest_prices: dict[str, tuple[date, float]] | None = None,
    fx_rates: dict[str, float] | None = None,
    *,
    as_of: date | None = None,
) -> dict[str, Any]:
    """Compute mark-to-market ledger and NAV summary for one operational PortfolioBook.

    Trades with ``trade_date > as_of`` are reverse-replayed so historical snapshots
    reflect the exact point-in-time holdings, cash, and realized P&L. If *as_of*
    (or the snapshot date) precedes ``portfolio.inception_date``, positions are
    held flat at inception cost (``pre_inception=True``, zero P&L).
    """
    observed_rates: dict[str, float] = {"USD": 1.0}
    observed_rates.update(_extract_observed_fx_rates(snapshot_df))
    snap_by_ticker: dict[str, dict[str, Any]] = {}
    snap_as_of: date | None = None
    if not snapshot_df.empty:
        for _, r in snapshot_df.iterrows():
            rd = r.to_dict()
            t = str(rd.get("ticker", "")).strip().upper()
            if not t:
                continue
            snap_by_ticker[t] = rd
            if snap_as_of is None and pd.notna(rd.get("as_of_date")):
                raw_d = rd["as_of_date"]
                snap_as_of = raw_d.date() if isinstance(raw_d, pd.Timestamp) else raw_d

    if fx_rates:
        for k, v in fx_rates.items():
            if v and v > 0:
                observed_rates[str(k).strip().upper()] = float(v)
    rates = {**_FALLBACK_FX_PER_USD, **observed_rates}

    resolved_as_of = as_of if as_of is not None else snap_as_of
    pre_inception = (
        resolved_as_of is not None and resolved_as_of < portfolio.inception_date
    )

    effective_holdings, effective_cash, effective_realized, effective_trades = (
        _reconstruct_ledger_as_of(portfolio, resolved_as_of)
    )

    base_ccy = portfolio.currency.upper()
    rows: list[dict[str, Any]] = []
    total_cost_base = 0.0
    total_mv_base = 0.0
    max_live_date: date | None = None if pre_inception else resolved_as_of

    for h in effective_holdings:
        t = h.ticker.strip().upper()
        s_row = snap_by_ticker.get(t, {})
        holding_ccy = _infer_currency(t, h.currency or (s_row.get("currency") if pd.notna(s_row.get("currency")) else None))
        shares = float(h.shares or 0.0)
        cost_basis = float(h.cost_basis or 0.0)
        entry_fx = float(h.cost_fx_rate) if h.cost_fx_rate else _fx_multiplier(holding_ccy, base_ccy, rates)
        has_observed_fx = (
            holding_ccy == base_ccy
            or (holding_ccy in observed_rates and base_ccy in observed_rates)
        )
        live_fx = (
            entry_fx
            if (pre_inception or not has_observed_fx)
            else _fx_multiplier(holding_ccy, base_ccy, rates)
        )

        live_price: float | None = None
        live_date: date | None = None if pre_inception else resolved_as_of
        if not pre_inception:
            if latest_prices and t in latest_prices:
                ld, lp = latest_prices[t]
                if lp is not None and lp > 0:
                    live_price = float(lp)
                    live_date = ld
            if live_price is None and pd.notna(s_row.get("price")):
                p_val = float(s_row["price"])
                if p_val > 0:
                    live_price = p_val
        if live_price is None:
            live_price = cost_basis

        if live_date is not None and (max_live_date is None or live_date > max_live_date):
            max_live_date = live_date

        cost_val_base = shares * cost_basis * entry_fx
        mv_base = shares * live_price * live_fx
        pnl_base = mv_base - cost_val_base
        ret_pct = (pnl_base / cost_val_base) if cost_val_base > 0 else 0.0

        total_cost_base += cost_val_base
        total_mv_base += mv_base

        arf_val = float(s_row["arf"]) if pd.notna(s_row.get("arf")) else None
        dec_val = int(s_row["decile"]) if pd.notna(s_row.get("decile")) else None
        froth_val = bool(s_row["froth_flag"]) if pd.notna(s_row.get("froth_flag")) else False
        sflag_val = (
            bool(s_row["solvency_stress_flag"])
            if pd.notna(s_row.get("solvency_stress_flag"))
            else False
        )
        rows.append({
            "ticker": t,
            "name": str(s_row.get("name") or t),
            "layer": str(s_row.get("layer") or "—"),
            "currency": holding_ccy,
            "shares": shares,
            "cost_basis": round(cost_basis, 4),
            "live_price": round(live_price, 4),
            "live_date": live_date,
            "cost_value_base": round(cost_val_base, 2),
            "market_value_base": round(mv_base, 2),
            "pnl_base": round(pnl_base, 2),
            "return_pct": round(ret_pct, 6),
            "weight_pct": 0.0,  # filled once NAV is known
            "arf": arf_val,
            "decile": dec_val,
            "froth_flag": froth_val,
            "solvency_stress_flag": sflag_val,
            "thesis": h.thesis,
        })

    nav = total_mv_base + effective_cash
    if pre_inception:
        realized_pnl_out = 0.0
        open_unrealized_pnl = 0.0
        total_pnl = 0.0
        total_return_pct = 0.0
    else:
        realized_pnl_out = effective_realized
        open_unrealized_pnl = total_mv_base - total_cost_base
        total_pnl = nav - portfolio.initial_capital
        total_return_pct = (
            total_pnl / portfolio.initial_capital if portfolio.initial_capital > 0 else 0.0
        )

    for row in rows:
        row["weight_pct"] = round(row["market_value_base"] / nav, 6) if nav > 0 else 0.0

    return {
        "positions": pd.DataFrame(rows),
        "trade_log": effective_trades,
        "summary": {
            "portfolio_id": portfolio.id,
            "name": portfolio.name,
            "name_en": portfolio.name_en or portfolio.name,
            "leg": portfolio.leg,
            "currency": base_ccy,
            "currency_symbol": CURRENCY_SYMBOLS.get(base_ccy, f"{base_ccy} "),
            "inception_date": portfolio.inception_date,
            "pre_inception": pre_inception,
            "initial_capital": round(portfolio.initial_capital, 2),
            "cash_reserve": round(effective_cash, 2),
            "cost_invested": round(total_cost_base, 2),
            "market_value": round(total_mv_base, 2),
            "nav": round(nav, 2),
            "unrealized_pnl": round(open_unrealized_pnl, 2),
            "total_pnl": round(total_pnl, 2),
            "realized_pnl": round(realized_pnl_out, 2),
            "open_unrealized_pnl": round(open_unrealized_pnl, 2),
            "total_return_pct": round(total_return_pct, 6),
            "invested_pct": round(total_mv_base / nav, 6) if nav > 0 else 0.0,
            "cash_pct": round(effective_cash / nav, 6) if nav > 0 else 0.0,
            "as_of_date": max_live_date,
        },
    }
