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
DEFAULT_UNIVERSE_PATH = Path(__file__).resolve().parents[1] / "config" / "universe.yaml"

# Horizontal status/geography tags in config/universe.yaml that span unrelated
# value-chain layers and must not be aggregated as a single supply-chain factor.
_UMBRELLA_THEME_TAGS: frozenset[str] = frozenset({"eu_chokepoint", "private_watch"})

# Canonical supply-chain sub-factor clusters for core & newcomer AI stack names
# whose ``themes`` list in config/universe.yaml is empty.
_CANONICAL_SUBFACTOR_BY_TICKER: dict[str, str] = {
    # Optical transceivers, laser chips & optical components
    "300308.SZ": "optical_interconnect",
    "300502.SZ": "optical_interconnect",
    "300394.SZ": "optical_interconnect",
    "688498.SH": "optical_interconnect",
    "002281.SZ": "optical_interconnect",
    "300151.SZ": "optical_interconnect",
    "COHR": "optical_interconnect",
    "LITE": "optical_interconnect",
    # HBM / DRAM / memory interface
    "MU": "hbm_memory",
    "688825.SH": "hbm_memory",
    "688008.SH": "hbm_memory",
    "603986.SH": "hbm_memory",
    # Foundry & advanced packaging (CoWoS / OSAT)
    "TSM": "foundry_packaging",
    "688981.SH": "foundry_packaging",
    "0981.HK": "foundry_packaging",
    "1347.HK": "foundry_packaging",
    "600584.SH": "foundry_packaging",
    # Semiconductor lithography, WFE & EDA
    "ASML": "semi_equipment_eda",
    "KLAC": "semi_equipment_eda",
    "LRCX": "semi_equipment_eda",
    "AMAT": "semi_equipment_eda",
    "SNPS": "semi_equipment_eda",
    "002371.SZ": "semi_equipment_eda",
    "688012.SH": "semi_equipment_eda",
    # Sovereign / domestic compute accelerators
    "688256.SH": "sovereign_compute",
    "688041.SH": "sovereign_compute",
    "688047.SH": "sovereign_compute",
    "688795.SH": "sovereign_compute",
    "688802.SH": "sovereign_compute",
    "688801.SH": "sovereign_compute",
    "6082.HK": "sovereign_compute",
    "300474.SZ": "sovereign_compute",
    "HUAWEI": "sovereign_compute",
    # Global GPU / CPU / IP compute accelerators
    "NVDA": "gpu_accelerators",
    "AMD": "gpu_accelerators",
    "INTC": "gpu_accelerators",
    "CBRS": "gpu_accelerators",
    "ARM": "gpu_accelerators",
    "QCOM": "gpu_accelerators",
    "688521.SH": "gpu_accelerators",
    # Custom ASIC & AI Ethernet / fabric switching
    "AVGO": "asic_networking",
    "MRVL": "asic_networking",
    "ANET": "asic_networking",
    "CSCO": "asic_networking",
    "ALAB": "asic_networking",
    "000063.SZ": "asic_networking",
    "000938.SZ": "asic_networking",
    # AI server ODM & high-layer PCB hardware
    "002463.SZ": "server_pcb_hardware",
    "601138.SH": "server_pcb_hardware",
    "000977.SZ": "server_pcb_hardware",
    "603019.SH": "server_pcb_hardware",
    "DELL": "server_pcb_hardware",
    "SMCI": "server_pcb_hardware",
    "0992.HK": "server_pcb_hardware",
    # Power generation, grid & data-center liquid cooling
    "VRT": "power_cooling_grid",
    "CEG": "power_cooling_grid",
    "VST": "power_cooling_grid",
    "NEE": "power_cooling_grid",
    "WMB": "power_cooling_grid",
    "OKLO": "power_cooling_grid",
    "GEV": "power_cooling_grid",
    "SMEGF": "power_cooling_grid",
    "SBGSF": "power_cooling_grid",
    "ABBNY": "power_cooling_grid",
    "SU.PA": "power_cooling_grid",
    "ABBN.SW": "power_cooling_grid",
    "300750.SZ": "power_cooling_grid",
    "600268.SH": "power_cooling_grid",
    "300017.SZ": "power_cooling_grid",
    # Colocation IDC, neocloud & orbital infra
    "EQIX": "datacenter_neocloud",
    "DLR": "datacenter_neocloud",
    "GDS": "datacenter_neocloud",
    "VNET": "datacenter_neocloud",
    "CRWV": "datacenter_neocloud",
    "NBIS": "datacenter_neocloud",
    "SPCX": "datacenter_neocloud",
    # Frontier L4 foundation model labs
    "ANT": "foundation_models",
    "OPENAI": "foundation_models",
    "MOONSHOT": "foundation_models",
    "2513.HK": "foundation_models",
    "0100.HK": "foundation_models",
    "0020.HK": "foundation_models",
    "6682.HK": "foundation_models",
    # Cloud hyperscalers & data-cloud platforms
    "MSFT": "cloud_hyperscalers",
    "GOOGL": "cloud_hyperscalers",
    "AMZN": "cloud_hyperscalers",
    "META": "cloud_hyperscalers",
    "ORCL": "cloud_hyperscalers",
    "BABA": "cloud_hyperscalers",
    "BIDU": "cloud_hyperscalers",
    "0700.HK": "cloud_hyperscalers",
    "SNOW": "cloud_hyperscalers",
    "DATABRICKS": "cloud_hyperscalers",
    # Enterprise AI SaaS & workflow software
    "CRM": "enterprise_ai_saas",
    "NOW": "enterprise_ai_saas",
    "ADBE": "enterprise_ai_saas",
    "SAP": "enterprise_ai_saas",
    "688111.SH": "enterprise_ai_saas",
    "002230.SZ": "enterprise_ai_saas",
    "300033.SZ": "enterprise_ai_saas",
    "688787.SH": "enterprise_ai_saas",
    "300496.SZ": "enterprise_ai_saas",
    # Physical AI, autonomous mobility & robotics
    "TSLA": "physical_ai_robotics",
    "UBER": "physical_ai_robotics",
    "SERV": "physical_ai_robotics",
    "9868.HK": "physical_ai_robotics",
    "1810.HK": "physical_ai_robotics",
    "002594.SZ": "physical_ai_robotics",
    "9660.HK": "physical_ai_robotics",
    "2533.HK": "physical_ai_robotics",
    "9880.HK": "physical_ai_robotics",
    "688836.SH": "physical_ai_robotics",
    "002415.SZ": "physical_ai_robotics",
    "603501.SH": "physical_ai_robotics",
    "STM": "physical_ai_robotics",
    "IFNNY": "physical_ai_robotics",
    "IFX.DE": "physical_ai_robotics",
    # Consumer AI ecosystems
    "AAPL": "consumer_internet_ai",
    "3690.HK": "consumer_internet_ai",
    "PDD": "consumer_internet_ai",
    "1024.HK": "consumer_internet_ai",
    "BYTEDANCE": "consumer_internet_ai",
}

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
                    cur_cb = float(cur.cost_basis or 0.0)
                    cur_fx = 1.0 if cur_ccy == base_ccy else float(cur.cost_fx_rate or 1.0)
                    pre_cost_base = cur_shares * cur_cb * cur_fx - proceeds_base
                    cur.shares = rem_shares
                    if cur_ccy == base_ccy:
                        cur.cost_basis = max(pre_cost_base / rem_shares, 1e-6)
                    else:
                        pre_cost_local = cur_shares * cur_cb - float(t.shares) * float(t.price)
                        pre_cb_local = max(pre_cost_local / rem_shares, 1e-6)
                        cur.cost_basis = pre_cb_local
                        cur.cost_fx_rate = max(pre_cost_base / (rem_shares * pre_cb_local), 1e-6)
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
                cur_cb = float(cur.cost_basis or 0.0)
                cur_ccy = _infer_currency(cur.ticker, cur.currency)
                cur_fx = 1.0 if cur_ccy == base_ccy else float(cur.cost_fx_rate or 1.0)
                new_shares = cur_shares + float(t.shares)
                new_cost_base = cur_shares * cur_cb * cur_fx + restored_cost_base
                cur.shares = new_shares
                if cur_ccy == base_ccy:
                    cur.cost_basis = max(new_cost_base / new_shares, 1e-6)
                else:
                    new_cost_local = cur_shares * cur_cb + (restored_cost_base / restored_fx)
                    new_cb_local = max(new_cost_local / new_shares, 1e-6)
                    cur.cost_basis = new_cb_local
                    cur.cost_fx_rate = max(new_cost_base / (new_shares * new_cb_local), 1e-6)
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


def _load_universe_policy_metadata(
    universe_path: Path | None = None,
) -> tuple[dict[str, list[str]], dict[str, str], dict[str, str]]:
    """Load (themes_by_ticker, layer_by_ticker, notes_by_ticker) from universe YAML."""
    target = universe_path if universe_path is not None else DEFAULT_UNIVERSE_PATH
    if not target.exists():
        return {}, {}, {}
    try:
        raw = yaml.safe_load(target.read_text(encoding="utf-8")) or []
    except (OSError, yaml.YAMLError) as exc:
        log.warning("Unable to read universe metadata from %s: %s", target, exc)
        return {}, {}, {}
    if not isinstance(raw, list):
        return {}, {}, {}

    themes_map: dict[str, list[str]] = {}
    layer_map: dict[str, str] = {}
    notes_map: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        tk = str(item.get("ticker") or "").strip().upper()
        if not tk:
            continue
        layer_val = str(item.get("layer") or "").strip().upper()
        if layer_val in {"L1", "L2", "L3", "L4", "L5"}:
            layer_map[tk] = layer_val
        raw_themes = item.get("themes") or []
        if isinstance(raw_themes, list):
            filtered = [
                str(tag).strip()
                for tag in raw_themes
                if str(tag).strip() and str(tag).strip() not in _UMBRELLA_THEME_TAGS
            ]
            if filtered:
                themes_map[tk] = list(dict.fromkeys(filtered))
        notes_val = str(item.get("notes") or "").strip()
        if notes_val:
            notes_map[tk] = notes_val
    return themes_map, layer_map, notes_map


def _infer_subfactors_from_notes(notes: str) -> list[str]:
    lowered = notes.lower()
    if any(k in lowered for k in ("optical", "optics", "transceiver", "光模块", "光芯片", "光互联")):
        return ["optical_interconnect"]
    if any(k in lowered for k in ("hbm", "dram", "memory", "存储", "内存")):
        return ["hbm_memory"]
    if any(k in lowered for k in ("foundry", "packaging", "cowos", "晶圆", "封测")):
        return ["foundry_packaging"]
    if any(k in lowered for k in ("pcb", "server", "服务器")):
        return ["server_pcb_hardware"]
    if any(k in lowered for k in ("cooling", "nuclear", "grid", "液冷", "电网", "核能")):
        return ["power_cooling_grid"]
    return []


def _resolve_position_subfactors(
    row: dict[str, Any],
    ticker: str,
    themes_map: dict[str, list[str]],
    notes_map: dict[str, str],
) -> list[str]:
    for col in ("subfactor", "theme", "themes"):
        val = row.get(col)
        if isinstance(val, (list, tuple)):
            tags = [
                str(item).strip()
                for item in val
                if str(item).strip() and str(item).strip() not in _UMBRELLA_THEME_TAGS
            ]
            if tags:
                return list(dict.fromkeys(tags))
        elif val is not None and not pd.isna(val):
            tag = str(val).strip()
            if tag and tag not in _UMBRELLA_THEME_TAGS:
                return [tag]

    if ticker in themes_map:
        return themes_map[ticker]
    if ticker in _CANONICAL_SUBFACTOR_BY_TICKER:
        return [_CANONICAL_SUBFACTOR_BY_TICKER[ticker]]
    if ticker in notes_map:
        inferred = _infer_subfactors_from_notes(notes_map[ticker])
        if inferred:
            return inferred
    return [ticker]


def evaluate_portfolio_policy(
    positions_df: pd.DataFrame,
    universe_path: Path | None = None,
) -> dict[str, Any]:
    """Evaluate 5-layer allocation bounds, sub-factor concentration, and hard vetoes.

    Promotes portfolio risk policy out of Streamlit views so the Webapp, MCP
    server, and headless ``arf-book`` WriteGate CLI share one deterministic
    source of truth (`ADR-003` Decision 1).
    """
    if positions_df is None or positions_df.empty:
        return {
            "l1_l3_weight": 0.0,
            "l4_l5_weight": 0.0,
            "max_single_weight": 0.0,
            "max_single_ticker": None,
            "subfactor_clusters": {},
            "max_cluster_weight": 0.0,
            "max_cluster_name": None,
            "warnings": [],
            "vetoes": [],
            "has_veto": False,
            "passed": True,
        }

    themes_map, layer_map, notes_map = _load_universe_policy_metadata(universe_path)

    l1_l3_total = 0.0
    l4_l5_total = 0.0
    max_single_weight = 0.0
    max_single_ticker: str | None = None
    cluster_totals: dict[str, float] = {}
    vetoes: list[dict[str, Any]] = []

    for _, series in positions_df.iterrows():
        row = series.to_dict()
        ticker = str(row.get("ticker") or "").strip().upper()
        raw_weight = row.get("weight_pct", 0.0)
        weight = float(raw_weight) if raw_weight is not None and pd.notna(raw_weight) else 0.0

        raw_layer = str(row.get("layer") or "").strip().upper()
        layer = (
            raw_layer
            if raw_layer in {"L1", "L2", "L3", "L4", "L5"}
            else layer_map.get(ticker, raw_layer)
        )
        if layer in {"L1", "L2", "L3"}:
            l1_l3_total += weight
        elif layer in {"L4", "L5"}:
            l4_l5_total += weight

        if ticker and (max_single_ticker is None or weight > max_single_weight):
            max_single_weight = weight
            max_single_ticker = ticker

        if ticker and weight > 0.0:
            for tag in _resolve_position_subfactors(row, ticker, themes_map, notes_map):
                cluster_totals[tag] = cluster_totals.get(tag, 0.0) + weight

        froth_raw = row.get("froth_flag")
        if froth_raw is not None and pd.notna(froth_raw) and bool(froth_raw):
            vetoes.append({
                "code": "FROTH_VETO",
                "ticker": ticker,
                "flag": "froth_flag",
                "message": f"{ticker}: held position triggers Froth circuit breaker (froth_flag=True).",
                "message_zh": f"持仓 {ticker} 触发估值泡沫熔断 (Froth Flag)。",
                "message_en": f"Held position {ticker} triggers Froth circuit breaker (froth_flag=True).",
            })

        sflag_raw = row.get("solvency_stress_flag")
        if sflag_raw is not None and pd.notna(sflag_raw) and bool(sflag_raw):
            vetoes.append({
                "code": "SOLVENCY_VETO",
                "ticker": ticker,
                "flag": "solvency_stress_flag",
                "message": f"{ticker}: held position triggers Solvency Stress S-Flag (solvency_stress_flag=True).",
                "message_zh": f"持仓 {ticker} 触发偿债压力熔断 (S-Flag)。",
                "message_en": f"Held position {ticker} triggers Solvency Stress S-Flag (solvency_stress_flag=True).",
            })

    sorted_clusters = dict(
        sorted(
            ((name, round(val, 6)) for name, val in cluster_totals.items()),
            key=lambda item: (-item[1], item[0]),
        )
    )
    if sorted_clusters:
        max_cluster_name, max_cluster_weight = next(iter(sorted_clusters.items()))
    else:
        max_cluster_name, max_cluster_weight = None, 0.0

    l1_l3_weight = round(l1_l3_total, 6)
    l4_l5_weight = round(l4_l5_total, 6)
    max_single_weight = round(max_single_weight, 6)

    warnings: list[dict[str, Any]] = []
    if not (0.60 - 1e-9 <= l1_l3_total <= 0.75 + 1e-9):
        warnings.append({
            "code": "L1_L3_BAND",
            "metric": "l1_l3_weight",
            "value": l1_l3_weight,
            "message": f"L1-L3 weight ({l1_l3_weight:.1%}) is outside the policy range of 60-75%.",
            "message_zh": "L1-L3 建议区间为 60-75%。",
            "message_en": "L1-L3 is outside the policy range of 60-75%.",
        })
    if l4_l5_total > 0.30 + 1e-9:
        warnings.append({
            "code": "L4_L5_CAP",
            "metric": "l4_l5_weight",
            "value": l4_l5_weight,
            "message": f"L4-L5 weight ({l4_l5_weight:.1%}) exceeds 30%.",
            "message_zh": "L4-L5 权重超过 30%。",
            "message_en": "L4-L5 weight exceeds 30%.",
        })
    if max_single_weight > 0.30 + 1e-9:
        warnings.append({
            "code": "SINGLE_POSITION_CAP",
            "metric": "max_single_weight",
            "ticker": max_single_ticker,
            "value": max_single_weight,
            "message": (
                f"Single-position weight ({max_single_ticker}: {max_single_weight:.1%}) exceeds 30%."
            ),
            "message_zh": f"单一持仓 ({max_single_ticker}) 权重超过 30%。",
            "message_en": f"Single-position exposure ({max_single_ticker}) exceeds 30%.",
        })
    if max_cluster_weight > 0.30 + 1e-9:
        warnings.append({
            "code": "SUBFACTOR_CLUSTER_CAP",
            "metric": "max_cluster_weight",
            "cluster": max_cluster_name,
            "value": max_cluster_weight,
            "message": (
                f"Sub-factor cluster exposure ({max_cluster_name}: {max_cluster_weight:.1%}) exceeds 30%."
            ),
            "message_zh": f"最大子因子暴露 ({max_cluster_name}: {max_cluster_weight:.1%}) 超过 30%。",
            "message_en": f"Largest sub-factor exposure ({max_cluster_name}: {max_cluster_weight:.1%}) exceeds 30%.",
        })

    return {
        "l1_l3_weight": l1_l3_weight,
        "l4_l5_weight": l4_l5_weight,
        "max_single_weight": max_single_weight,
        "max_single_ticker": max_single_ticker,
        "subfactor_clusters": sorted_clusters,
        "max_cluster_weight": max_cluster_weight,
        "max_cluster_name": max_cluster_name,
        "warnings": warnings,
        "vetoes": vetoes,
        "has_veto": bool(vetoes),
        "passed": not warnings and not vetoes,
    }
