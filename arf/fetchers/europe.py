"""European reference-leg fetcher: yfinance with Yahoo ticker aliases and FX conversion."""
from __future__ import annotations

import logging
from datetime import date

from arf.config import UniverseEntry
from arf.fetchers.base import StockData
from arf.fetchers.fx import get_fx_rates
from arf.fetchers.us import (
    _eps_forward_growth,
    _safe,
    _yf_fetch,
    calculate_ev_sales_5yr_percentile,
    calculate_revenue_3yr_cagr,
    fetch_income_stmt,
    populate_solvency_inputs,
)

log = logging.getLogger(__name__)

# Yahoo Finance uses exchange-suffixed tickers for some European listings.
_EUROPE_YF_ALIASES: dict[str, str] = {
    "DSM-FIR": "DSFIR.AS",
}


def resolve_europe_yf_symbol(ticker: str) -> str:
    """Map a universe ticker to its Yahoo Finance symbol."""
    return _EUROPE_YF_ALIASES.get(ticker, ticker)


def fetch_europe(entry: UniverseEntry, as_of: date) -> StockData:
    """Fetch market data and fundamentals for a European reference-leg stock."""
    yf_sym = resolve_europe_yf_symbol(entry.ticker)
    result = StockData(ticker=entry.ticker, as_of_date=as_of, currency="EUR", fx_rate_usd=1.0)
    try:
        info, t = _yf_fetch(yf_sym)
        if not info:
            log.warning("yfinance returned empty info for %s (symbol=%s)", entry.ticker, yf_sym)
            return result

        rates = get_fx_rates()
        ccy = info.get("currency") or "EUR"
        fin_ccy = info.get("financialCurrency") or ccy
        fx = rates.get(ccy, 1.0)
        fin_fx = rates.get(fin_ccy, fx)

        result.currency = ccy
        result.fx_rate_usd = fx
        result.financial_currency = fin_ccy
        result.financial_fx_usd = fin_fx

        result.price = _safe(info.get("currentPrice") or info.get("regularMarketPrice"))
        raw_mc = _safe(info.get("marketCap"))
        result.market_cap_usd = raw_mc / fx if raw_mc is not None and fx > 0 else None
        raw_ev = _safe(info.get("enterpriseValue"))
        result.ev_usd = raw_ev / fx if raw_ev is not None and fx > 0 else None

        result.shares_outstanding = _safe(info.get("sharesOutstanding"))
        result.revenue_ttm = _safe(info.get("totalRevenue"))
        result.revenue_yoy_growth = _safe(info.get("revenueGrowth"))
        result.gross_margin = _safe(info.get("grossMargins"))

        income_stmt = fetch_income_stmt(t, yf_sym)
        populate_solvency_inputs(
            result, info, t, yf_sym, income_stmt=income_stmt
        )

        result.net_income = _safe(info.get("netIncomeToCommon"))
        result.free_cash_flow = _safe(info.get("freeCashflow"))
        result.total_equity = _safe(info.get("bookValue"))
        result.roe = _safe(info.get("returnOnEquity"))
        result.roic = _safe(info.get("returnOnAssets"))
        result.forward_pe = _safe(info.get("forwardPE"))
        result.eps_2yr_cagr = _eps_forward_growth(info)
        result.revenue_3yr_cagr = calculate_revenue_3yr_cagr(income_stmt)
        result.revenue_ntm = _safe(info.get("totalRevenue"))
        result.ps_ratio = _safe(info.get("priceToSalesTrailing12Months"))
        result.ev_sales = _safe(info.get("enterpriseToRevenue"))
        result.data_source = "yfinance"

        ev_pct = calculate_ev_sales_5yr_percentile(
            t,
            info,
            income_stmt=income_stmt,
            fx_rate_usd=fx,
            financial_fx_usd=fin_fx,
        )
        if ev_pct is not None:
            result.ev_sales_5yr_percentile = ev_pct
    except Exception as exc:
        log.warning("fetch_europe failed for %s (symbol=%s): %s", entry.ticker, yf_sym, exc)

    return result

