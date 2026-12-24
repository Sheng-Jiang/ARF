"""US stock fetcher: yfinance primary, historical P/S for EV/S percentile."""
import logging
import math
from datetime import date

import pandas as pd
import yfinance as yf
from tenacity import retry, stop_after_attempt, wait_exponential

from arf.config import UniverseEntry
from arf.fetchers.base import StockData

log = logging.getLogger(__name__)
_INCOME_NOT_SUPPLIED = object()


def _safe(val: object) -> float | None:
    """Return float or None; suppress NaN and Inf."""
    if val is None:
        return None
    try:
        f = float(val)
        return None if math.isnan(f) or math.isinf(f) else f
    except (TypeError, ValueError):
        return None


def _to_naive(ts: pd.Timestamp) -> pd.Timestamp:
    return ts.tz_localize(None) if ts.tzinfo is not None else ts


def _extract_income_line(income: pd.DataFrame | None, labels: tuple[str, ...]) -> float | None:
    """Return the most recent non-null value for the first matching income-statement row."""
    if income is None or income.empty:
        return None
    for label in labels:
        if label not in income.index:
            continue
        series = income.loc[label].dropna()
        if series.empty:
            continue
        val = _safe(series.sort_index(ascending=False).iloc[0])
        if val is not None:
            return val
    return None


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
def _yf_fetch(ticker: str) -> tuple[dict, yf.Ticker]:
    """Fetch yfinance info dict and return it alongside the Ticker object."""
    t = yf.Ticker(ticker)
    return t.info or {}, t


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
def _yf_income_stmt(t: yf.Ticker) -> pd.DataFrame | None:
    """Fetch the income statement with retry/backoff (all yfinance calls are retried)."""
    return t.income_stmt


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
def _yf_history(t: yf.Ticker) -> pd.DataFrame:
    """Fetch five-year history with retry/backoff."""
    return t.history(period="5y", interval="3mo")


def fetch_income_stmt(
    t: yf.Ticker,
    ticker: str,
) -> pd.DataFrame | None:
    """Fetch once, with warning-level retry failure handling."""
    try:
        return _yf_income_stmt(t)
    except Exception as exc:
        log.warning("income_stmt fetch failed for %s: %s", ticker, exc)
        return None


def calculate_revenue_3yr_cagr(income_stmt: pd.DataFrame | None) -> float | None:
    """Calculate three-year revenue CAGR from annual income-statement history."""
    if income_stmt is None or income_stmt.empty or "Total Revenue" not in income_stmt.index:
        return None
    series = income_stmt.loc["Total Revenue"].dropna().sort_index(ascending=False)
    if len(series) < 4:
        return None
    newest = _safe(series.iloc[0])
    oldest = _safe(series.iloc[3])
    if newest is None or oldest is None or newest <= 0 or oldest <= 0:
        return None
    return (newest / oldest) ** (1.0 / 3.0) - 1.0


def _eps_forward_growth(info: dict) -> float | None:
    """Compute 1yr forward EPS growth from forwardEps / trailingEps.

    Falls back to earningsGrowth if trailing EPS is unavailable or negative
    (e.g., loss-making companies where the ratio is undefined).
    """
    trailing = _safe(info.get("trailingEps"))
    forward = _safe(info.get("forwardEps"))
    if trailing is not None and forward is not None and trailing > 0:
        return (forward / trailing) - 1.0
    return _safe(info.get("earningsGrowth"))


def calculate_ev_sales_5yr_percentile(
    t: yf.Ticker,
    info: dict,
    income_stmt: pd.DataFrame | None | object = _INCOME_NOT_SUPPLIED,
    fx_rate_usd: float | None = None,
    financial_fx_usd: float | None = None,
) -> float | None:
    """Compute EV/Sales 5yr percentile from yfinance historical data.

    Uses historical P/S (price × shares / annual revenue) as a proxy for EV/Sales,
    since historical debt/cash data is not available from the yfinance free tier.
    Compares the current EV/Sales (enterpriseToRevenue) against the resulting
    distribution to produce a 0–100 percentile rank.

    ``income_stmt=None`` explicitly means the statement was already fetched
    and unavailable. Omitting ``income_stmt`` triggers a standalone fetch.
    """
    current_ev_sales = _safe(info.get("enterpriseToRevenue"))
    shares = _safe(info.get("sharesOutstanding"))
    if current_ev_sales is None or not shares:
        return None
    try:
        if income_stmt is _INCOME_NOT_SUPPLIED:
            income = _yf_income_stmt(t)
        else:
            income = income_stmt if isinstance(income_stmt, pd.DataFrame) else None
        if income is None or income.empty or "Total Revenue" not in income.index:
            return None
        rev_series = income.loc["Total Revenue"].dropna().sort_index(ascending=False)
        if len(rev_series) == 0:
            return None

        hist = _yf_history(t)
        if hist.empty or len(hist) < 4:
            return None

        # Build (date, revenue) pairs with timezone-naive dates
        rev_pairs = [
            (_to_naive(pd.Timestamp(d)), float(v))
            for d, v in zip(rev_series.index, rev_series.values, strict=False)
            if v and not math.isnan(float(v)) and float(v) > 0
        ]
        if not rev_pairs:
            return None

        historical_ps: list[float] = []
        for dt, row in hist.iterrows():
            price = _safe(row["Close"])
            if price is None:
                continue
            trading_fx = _safe(fx_rate_usd) or 1.0
            reporting_fx = _safe(financial_fx_usd) or trading_fx
            mktcap = price * shares * reporting_fx / trading_fx
            dt_naive = _to_naive(pd.Timestamp(dt))
            # Use the most recent annual revenue report within 90 days after this quarter
            rev = None
            for rd, rv in rev_pairs:
                if rd <= dt_naive + pd.Timedelta(days=90):
                    rev = rv
                    break
            if rev is None:
                rev = rev_pairs[-1][1]  # oldest available as last resort
            if rev > 0:
                historical_ps.append(mktcap / rev)

        if len(historical_ps) < 4:
            return None

        return sum(1 for v in historical_ps if v <= current_ev_sales) / len(historical_ps) * 100

    except Exception as exc:
        log.debug("EV/S percentile failed for %s: %s", info.get("symbol", "?"), exc)
        return None


def populate_solvency_inputs(
    result: StockData,
    info: dict,
    t: yf.Ticker | None,
    ticker: str,
    income_stmt: pd.DataFrame | None | object = _INCOME_NOT_SUPPLIED,
) -> None:
    """Populate the balance-sheet inputs for the S-Flag from yfinance.

    Values are left in the reporting currency (``financial_currency``); the
    USD threshold comparison happens in ``arf.scoring.compute_arf``.
    ``operating_income`` is deliberately left None when neither info nor the
    income statement provides it — falling back to operating cash flow would
    overstate interest coverage (CFO adds back D&A and excludes cash interest).

    Passing ``income_stmt=None`` explicitly means it was already fetched and
    unavailable; omitting ``income_stmt`` triggers a standalone fetch.
    """
    result.operating_income = _safe(info.get("operatingIncome"))
    result.total_debt = _safe(info.get("totalDebt"))
    result.total_cash = _safe(info.get("totalCash"))
    result.ebitda = _safe(info.get("ebitda"))

    income: pd.DataFrame | None = None
    if income_stmt is not _INCOME_NOT_SUPPLIED:
        income = income_stmt if isinstance(income_stmt, pd.DataFrame) else None
    elif t is not None:
        try:
            income = _yf_income_stmt(t)
        except Exception as exc:
            log.warning("income_stmt solvency extract failed for %s: %s", ticker, exc)
    if income is not None and not income.empty:
        int_exp = _extract_income_line(
            income, ("Interest Expense", "Interest Expense Non Operating")
        )
        if int_exp is not None:
            result.interest_expense = abs(int_exp)
        if result.operating_income is None:
            result.operating_income = _extract_income_line(
                income, ("Operating Income", "EBIT")
            )


def fetch_us(entry: UniverseEntry, as_of: date) -> StockData:
    """Fetch market data and fundamentals for a US-listed stock."""
    result = StockData(ticker=entry.ticker, as_of_date=as_of, currency="USD", fx_rate_usd=1.0)
    try:
        info, t = _yf_fetch(entry.ticker)
        if not info:
            log.warning("yfinance returned empty info for %s", entry.ticker)
            return result

        # TSM trades in USD but reports in TWD; the reverse-DCF divides market
        # cap by FCF, so it needs both in the reporting currency.
        from arf.fetchers.fx import get_fx_rates

        fin_ccy = info.get("financialCurrency") or "USD"
        result.financial_currency = fin_ccy
        result.financial_fx_usd = get_fx_rates().get(fin_ccy, 1.0)

        result.price = _safe(info.get("currentPrice") or info.get("regularMarketPrice"))
        result.market_cap_usd = _safe(info.get("marketCap"))
        result.ev_usd = _safe(info.get("enterpriseValue"))
        result.shares_outstanding = _safe(info.get("sharesOutstanding"))
        result.revenue_ttm = _safe(info.get("totalRevenue"))
        result.revenue_yoy_growth = _safe(info.get("revenueGrowth"))
        result.gross_margin = _safe(info.get("grossMargins"))
        income_stmt = fetch_income_stmt(t, entry.ticker)
        populate_solvency_inputs(
            result, info, t, entry.ticker, income_stmt=income_stmt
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

        # EV/Sales 5yr percentile from historical yfinance data
        ev_pct = calculate_ev_sales_5yr_percentile(
            t,
            info,
            income_stmt=income_stmt,
            fx_rate_usd=result.fx_rate_usd,
            financial_fx_usd=result.financial_fx_usd,
        )
        if ev_pct is not None:
            result.ev_sales_5yr_percentile = ev_pct

    except Exception as exc:
        log.warning("fetch_us failed for %s: %s", entry.ticker, exc)

    return result
