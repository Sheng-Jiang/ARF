"""USD → local-currency FX rates with yfinance-first + constant fallback.

The A-share/HK fetchers previously hard-coded USDCNY=7.20 / USDHKD=7.78.
Rates are now fetched from yfinance (``USDCNY=X`` / ``USDHKD=X``) once per
process and cached; any network failure falls back to the constants so the
pipeline never breaks (consistent with the "single failed ticker must never
crash the pipeline" rule).
"""
from __future__ import annotations

import logging
import threading

from tenacity import retry, stop_after_attempt, wait_exponential

log = logging.getLogger(__name__)

# Fallback constants (kept in sync with the historical hard-coded values).
DEFAULT_CNY = 7.20
DEFAULT_HKD = 7.78
DEFAULT_TWD = 32.0
DEFAULT_EUR = 0.92
DEFAULT_CHF = 0.88
DEFAULT_DKK = 6.90
DEFAULT_GBP = 0.79

# Process-wide cache — rates are fetched at most once per pipeline run.
_cache: dict[str, float] | None = None
_lock = threading.Lock()


@retry(
    stop=stop_after_attempt(2),
    wait=wait_exponential(multiplier=1, min=1, max=3),
    reraise=False,
)
def _yf_rate_once(symbol: str) -> float | None:
    """Fetch one USD-quoted FX pair (e.g. USDCNY=X) from yfinance.

    Lets network errors propagate so tenacity can actually retry them —
    swallowing them here would make the decorator a no-op.
    """
    import yfinance as yf

    t = yf.Ticker(symbol)
    info = t.info or {}
    rate = info.get("regularMarketPrice") or info.get("previousClose")
    if rate is not None and float(rate) > 0:
        return float(rate)
    # info can be empty for FX pairs on some yfinance versions — try fast_info.
    fi = t.fast_info
    last = fi.get("lastPrice") if hasattr(fi, "get") else None
    if last is not None and float(last) > 0:
        return float(last)
    return None


def _yf_rate(symbol: str) -> float | None:
    """``_yf_rate_once`` with retries exhausted, or None on failure."""
    try:
        return _yf_rate_once(symbol)
    except Exception:
        log.warning("FX fetch failed for %s — using fallback constant", symbol, exc_info=True)
        return None


def fetch_observed_fx_rates() -> dict[str, float]:
    """Return only live-observed USD→local FX rates (no static fallbacks).

    ``"USD": 1.0`` is always included as the identity rate. Other currencies
    are included only when yfinance returns a valid positive quote, so MTM
    evaluators can hold cross-currency positions at ``entry_fx`` instead of
    fabricating FX P&L from fallback constants.
    """
    pairs = {
        "CNY": "USDCNY=X",
        "HKD": "USDHKD=X",
        "TWD": "USDTWD=X",
        "EUR": "USDEUR=X",
        "CHF": "USDCHF=X",
        "DKK": "USDDKK=X",
        "GBP": "USDGBP=X",
    }
    rates: dict[str, float] = {"USD": 1.0}
    for ccy, symbol in pairs.items():
        val = _yf_rate(symbol)
        if val is not None and val > 0:
            rates[ccy] = val
    return rates


def fetch_fx_rates() -> dict[str, float]:
    """Return USD→local rates {USD, CNY, HKD, TWD}; constants on failure.

    USD is present as an identity entry so callers can look up any reporting
    currency without special-casing. TWD covers TSM, which trades in USD but
    reports in TWD.
    """
    return {
        "USD": 1.0,
        "CNY": _yf_rate("USDCNY=X") or DEFAULT_CNY,
        "HKD": _yf_rate("USDHKD=X") or DEFAULT_HKD,
        "TWD": _yf_rate("USDTWD=X") or DEFAULT_TWD,
        "EUR": _yf_rate("USDEUR=X") or DEFAULT_EUR,
        "CHF": _yf_rate("USDCHF=X") or DEFAULT_CHF,
        "DKK": _yf_rate("USDDKK=X") or DEFAULT_DKK,
        "GBP": _yf_rate("USDGBP=X") or DEFAULT_GBP,
    }


def get_fx_rates() -> dict[str, float]:
    """Cached, thread-safe access to FX rates (one fetch per process)."""
    global _cache
    if _cache is None:
        with _lock:
            if _cache is None:
                _cache = fetch_fx_rates()
                log.info(
                    "FX rates: USDCNY=%.4f USDHKD=%.4f", _cache["CNY"], _cache["HKD"]
                )
    return _cache


def reset_fx_cache() -> None:
    """Clear the process cache (used by tests)."""
    global _cache
    _cache = None
