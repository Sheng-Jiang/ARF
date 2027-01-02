"""ARF pipeline entry point.

Usage:
    python -m arf.run --as-of 2026-05-28
"""
import argparse
import logging
import os
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime
from pathlib import Path

import pandas as pd
from rich.console import Console

from arf import storage
from arf.config import UniverseEntry, load_universe
from arf.db import (
    finish_run,
    init_db,
    query_thermometer_series,
    record_fetch_outcomes,
    start_run,
    upsert_snapshot,
)
from arf.fetchers.base import StockData
from arf.fetchers.china import fetch_china
from arf.fetchers.europe import fetch_europe
from arf.fetchers.us import fetch_us
from arf.reporting import write_report
from arf.scoring import compute_arf

log = logging.getLogger(__name__)
console = Console()


def _stock_data_to_dict(sd: StockData) -> dict:
    return {
        "ticker": sd.ticker,
        "as_of_date": sd.as_of_date,
        "price": sd.price,
        "market_cap_usd": sd.market_cap_usd,
        "ev_usd": sd.ev_usd,
        "revenue_ttm": sd.revenue_ttm,
        "revenue_yoy_growth": sd.revenue_yoy_growth,
        "gross_margin": sd.gross_margin,
        # Solvency inputs for the S-Flag (reporting-currency basis).
        "operating_income": sd.operating_income,
        "total_debt": sd.total_debt,
        "total_cash": sd.total_cash,
        "ebitda": sd.ebitda,
        "interest_expense": sd.interest_expense,
        "roe": sd.roe,
        "free_cash_flow": sd.free_cash_flow,
        "net_income_excl_nr": sd.net_income_excl_nonrecurring,
        "forward_pe": sd.forward_pe,
        "eps_2yr_cagr": sd.eps_2yr_cagr,
        "revenue_3yr_cagr": sd.revenue_3yr_cagr,
        "ps_ratio": sd.ps_ratio,
        "ev_sales": sd.ev_sales,
        "ev_sales_5yr_percentile": sd.ev_sales_5yr_percentile,
        "currency": sd.currency,
        "fx_rate_usd": sd.fx_rate_usd,
        # Reporting currency sets the reverse-DCF unit basis for ADRs — see
        # arf.scoring._local_market_cap. Dropping it here falls back silently
        # to the trading rate.
        "financial_currency": sd.financial_currency,
        "financial_fx_usd": sd.financial_fx_usd,
        "data_source": sd.data_source,
    }


def _fetch_one(entry: UniverseEntry, as_of: date) -> StockData:
    """Fetch a single ticker; return a null StockData on failure."""
    try:
        if entry.leg == "US":
            return fetch_us(entry, as_of)
        elif entry.leg == "China":
            return fetch_china(entry, as_of)
        elif entry.leg == "Europe-ref":
            return fetch_europe(entry, as_of)
        else:
            # Pre-IPO: manual tier only, no market fetch
            return StockData(ticker=entry.ticker, as_of_date=as_of,
                             data_source="manual")
    except Exception as exc:
        log.warning("Fetch failed for %s: %s — row will have null market data", entry.ticker, exc)
        return StockData(ticker=entry.ticker, as_of_date=as_of, data_source="error")


def fetch_all(
    universe: list[UniverseEntry],
    as_of: date,
    leg: str | None = None,
) -> list[StockData]:
    """Fetch market data for US, China, and Europe-ref entries (including watch
    names); Pre-IPO passes through as manual rows.

    Watchlist and Europe-ref rows are kept out of core/newcomer percentile
    rankings inside ``compute_arf``, while still populating live multiples,
    S-Flag solvency ratios, and reverse-DCF g* for memos and theme tables.

    If leg is specified, only entries matching that leg are fetched.
    """
    results: list[StockData] = []
    to_fetch = [
        e for e in universe
        if e.leg in ("US", "China", "Europe-ref", "Pre-IPO")
        and (leg is None or e.leg == leg)
    ]
    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = {pool.submit(_fetch_one, entry, as_of): entry for entry in to_fetch}
        for future in as_completed(futures):
            entry = futures[future]
            try:
                results.append(future.result())
            except Exception as exc:
                log.warning("Unexpected error for %s: %s", entry.ticker, exc)
                results.append(StockData(ticker=entry.ticker, as_of_date=as_of))
    return results


def _carry_forward_other_leg_rows(conn, as_of: date, leg: str) -> pd.DataFrame:
    """Rows from the previous revision belonging to legs other than ``leg``.

    A scoped run writes a complete new revision for its date, so without
    carrying the other legs forward their rows would disappear from the latest
    revision (and from the webapp, which serves the latest snapshot). The
    snapshot for ``as_of`` is preferred; otherwise the latest available date is
    used so a daily China run keeps the US board populated between weekly runs.
    Scores are carried as stored — they must not be re-ranked with only one leg
    present in the input.
    """
    from arf.db import query_latest, query_snapshot

    existing = query_snapshot(conn, as_of)
    if existing.empty:
        existing = query_latest(conn)
    rows = existing[existing["leg"] != leg].copy()
    rows["as_of_date"] = as_of
    return rows


def _merge_leg_scoped_snapshot(
    df: pd.DataFrame,
    preserved: pd.DataFrame | None,
) -> pd.DataFrame:
    """Score the freshly fetched leg, then append carried-forward rows.

    Snapshot rows do not carry the E-score inputs (``pure_play_pct``,
    ``revenue_ntm_growth`` — they store ``revenue_ntm`` instead), so running
    ``compute_arf`` over a frame that already contains preserved rows nulls
    their stored E/V/ARF. Score first, concatenate after.
    """
    scored = compute_arf(df)
    if preserved is None or preserved.empty:
        return scored
    return pd.concat([scored, preserved], ignore_index=True)


def _build_scoring_df(
    stocks: list[StockData],
    universe: list[UniverseEntry],
) -> pd.DataFrame:
    entry_map = {e.ticker: e for e in universe}
    rows = []
    for sd in stocks:
        d = _stock_data_to_dict(sd)
        e = entry_map.get(sd.ticker)
        if e:
            d["leg"] = e.leg
            d["layer"] = e.layer
            d["name"] = e.name
            d["pure_play_pct"] = e.pure_play_pct
            d["policy_premium"] = e.policy_premium
            d["cohort"] = e.cohort
            d["off_balance_sheet_stress"] = e.off_balance_sheet_stress
        else:
            d["leg"] = "Unknown"
            d["layer"] = None
            d["name"] = sd.ticker
            d["pure_play_pct"] = 0.0
            d["policy_premium"] = False
            d["cohort"] = "watch"
            d["off_balance_sheet_stress"] = False
        # Alias revenue_yoy_growth as revenue_ntm_growth for e_score
        d["revenue_ntm_growth"] = d.get("revenue_yoy_growth")
        rows.append(d)
    return pd.DataFrame(rows)


def _archive_active_pools(conn, universe: list[UniverseEntry]) -> None:
    """Record only the active pool's membership (never rewrite historical pools).

    Runs at the end of every pipeline so the 组合管理 page has the active
    monthly roster (pool_membership) even before the first rotation executes.
    Watchlist and Pre-IPO observation entries (pool=None) are excluded.
    """
    from arf.config import active_pool_id
    from arf.db import upsert_pool_membership

    pool_id = active_pool_id(universe)
    if not pool_id:
        return
    membership = [
        {
            "ticker": e.ticker,
            "leg": e.leg,
            "cohort": e.cohort,
            "listed_at": e.listed_at,
            "reason": "pipeline archive",
        }
        for e in universe
        if e.pool == pool_id
    ]
    upsert_pool_membership(conn, pool_id, membership)


def _maybe_generate_gemini_summaries(
    conn,
    df: pd.DataFrame,
    as_of: date,
) -> None:
    """Generate Ask-Gemini per-stock summaries and persist them.

    No-op if GEMINI_API_KEY is unset. Failures here MUST NOT fail the pipeline —
    Gemini summarisation is a value-add layer on top of the numerical snapshot.
    """
    if not os.getenv("GEMINI_API_KEY"):
        log.info("GEMINI_API_KEY not set — skipping Gemini summarisation")
        console.print("[dim]GEMINI_API_KEY not set — skipping Gemini summarisation[/dim]")
        return

    try:
        from arf import gemini
        from arf.db import upsert_gemini_summaries
    except ImportError as exc:
        log.warning("Gemini imports unavailable, skipping summarisation: %s", exc)
        console.print(f"[dim]Gemini imports unavailable, skipping summarisation: {exc}[/dim]")
        return

    scored = df[df["leg"].isin(["US", "China"])]
    if "cohort" in scored.columns:
        scored = scored[scored["cohort"].fillna("core").isin(["core", "newcomer"])]
    cohort = gemini.cohort_for_overview(scored)
    if not cohort:
        log.info("Empty cohort — skipping Gemini summarisation")
        return

    console.print(
        f"Generating Gemini summaries for {len(cohort)} stocks "
        f"(cohort_key={gemini.OVERVIEW_COHORT_KEY})…"
    )
    try:
        report = gemini.summarize_stocks(scored, cohort, as_of)
    except Exception:
        log.exception("Gemini summarisation failed — continuing pipeline")
        return

    generated_at = datetime.now(UTC).replace(tzinfo=None)
    rows = [
        gemini.summary_to_db_row(
            s, as_of, gemini.OVERVIEW_COHORT_KEY, report.model, generated_at,
        )
        for s in report.stocks
    ]
    upsert_gemini_summaries(conn, rows, as_of, gemini.OVERVIEW_COHORT_KEY)
    console.print(
        f"Persisted {len(rows)} Gemini cards "
        f"({sum(len(s.domain_mentions) for s in report.stocks)} domain mentions, "
        f"{len(report.citations)} grounded citations)"
    )


def _maybe_generate_research_synthesis(
    conn,
    df: pd.DataFrame,
    as_of: date,
    lang: str = "en",
) -> None:
    """Generate the sell-side-research synthesis for the thermometer and persist it.

    No-op if GEMINI_API_KEY is unset. Consumes the research_reports rows cached by
    ``_run_research_pipeline`` as ground truth. Failures MUST NOT fail the pipeline.
    """
    if not os.getenv("GEMINI_API_KEY"):
        log.info("GEMINI_API_KEY not set — skipping research synthesis")
        console.print("[dim]GEMINI_API_KEY not set — skipping research synthesis[/dim]")
        return

    try:
        import json

        from arf import gemini
        from arf.db import (
            query_research_reports,
            upsert_research_synthesis,
        )
    except ImportError as exc:
        log.warning("Research synthesis imports unavailable, skipping: %s", exc)
        console.print(f"[dim]Research synthesis imports unavailable, skipping: {exc}[/dim]")
        return

    research_df = query_research_reports(conn, as_of)
    if research_df.empty:
        log.info("No research rows for %s — skipping research synthesis", as_of)
        console.print(f"[dim]No research rows for {as_of} — skipping research synthesis[/dim]")
        return

    scored = df[df["leg"].isin(["US", "China"])]
    if "cohort" in scored.columns:
        scored = scored[scored["cohort"].fillna("core").isin(["core", "newcomer"])]
    console.print("Generating institutional-research synthesis…")
    try:
        synth = gemini.synthesize_research(scored, research_df, as_of, lang=lang)
    except Exception:
        log.exception("Research synthesis failed — continuing pipeline")
        return
    if not synth.text.strip():
        log.info("Research synthesis returned empty text — nothing persisted")
        return

    upsert_research_synthesis(
        conn,
        as_of_date=as_of,
        synthesis_text=synth.text,
        citations_json=json.dumps(
            [{"title": c.title, "uri": c.uri} for c in synth.citations],
            ensure_ascii=False,
        ),
        cohort_json=json.dumps(synth.cohort, ensure_ascii=False),
        model=synth.model,
    )
    console.print(
        f"Persisted research synthesis ({len(synth.citations)} citations, "
        f"{len(synth.text)} chars)"
    )


def _outcome_for(sd: StockData) -> str:
    if sd.data_source == "error":
        return "error"
    if sd.data_source == "manual":
        # Pre-IPO entries only — Europe-ref is fetched via arf.fetchers.europe.fetch_europe.
        return "skipped"
    if sd.price is None:
        return "partial"
    return "ok"


def _maybe_generate_weekly_report(
    as_of: date,
    data_dir: Path,
    report_dir: Path,
    trigger_source: str,
    lang: str = "en",
) -> None:
    """Auto-generate the one-click weekly report if enabled.

    Controlled by ONECLICK_AUTO_REPORT env var:
    - 'true' / '1' → always generate
    - 'false' / '0' → never generate
    - unset → generate only for scheduler triggers (not manual)

    Failures here must never crash the pipeline.
    """
    env_val = os.getenv("ONECLICK_AUTO_REPORT", "").strip().lower()
    if env_val in ("false", "0"):
        return
    if not env_val and trigger_source == "manual":
        log.info("ONECLICK_AUTO_REPORT unset and trigger=manual — skipping weekly report")
        return

    console.print("Generating one-click weekly report…")
    try:
        from arf.oneclick import generate_oneclick_report
        out_path = generate_oneclick_report(
            as_of=as_of,
            db_path=data_dir / "arf.db",
            report_dir=report_dir,
            trigger_source=trigger_source,
            enable_gemini=bool(os.getenv("GEMINI_API_KEY")),
            lang=lang,
        )
        console.print(f"Weekly report written: {out_path}")

        if storage.is_gcs_mode():
            try:
                storage.upload_artifact(out_path, f"reports/weekly_report_{as_of}.html")
            except Exception:
                log.exception("Failed to upload weekly report to GCS")
    except Exception:
        log.exception("Weekly report generation failed — continuing pipeline")


def fetch_daily_prices_yf(ticker: str, start_date: str, end_date: str) -> pd.DataFrame:
    """Fetch daily price history from yfinance and format it for DuckDB."""
    import yfinance as yf
    try:
        t = yf.Ticker(ticker)
        # Fetch history. yfinance expects YYYY-MM-DD strings for start and end
        hist = t.history(start=start_date, end=end_date, interval="1d")
        if hist.empty:
            log.warning("No daily prices returned from yfinance for %s", ticker)
            return pd.DataFrame()
            
        df = hist.reset_index()
        df["ticker"] = ticker
        df = df.rename(columns={
            "Date": "date",
            "Open": "open",
            "High": "high",
            "Low": "low",
            "Close": "close",
            "Volume": "volume"
        })
        # yfinance Date column might be timezone-aware; normalize to naive date
        df["date"] = pd.to_datetime(df["date"]).dt.date
        df = df[["ticker", "date", "open", "high", "low", "close", "volume"]]
        
        for col in ["open", "high", "low", "close", "volume"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
            
        return df
    except Exception as e:
        log.warning("Failed to fetch daily prices from yfinance for %s: %s", ticker, e)
        return pd.DataFrame()


def _run_technical_pipeline(
    conn,
    df: pd.DataFrame,
    universe: list[UniverseEntry],
    as_of: date,
    leg: str | None = None,
) -> None:
    """Pre-calculate and cache daily prices and technical metrics for scored universe stocks in DuckDB.
    
    This ensures that the AI-Screener and dashboard charts have pre-populated data out-of-the-box.
    """
    from datetime import timedelta

    from arf.cio_book import book_held_tickers, book_watch_tickers, load_cio_book
    from arf.db import upsert_daily_prices, upsert_technical_metrics
    from arf.fetchers.europe import resolve_europe_yf_symbol
    from arf.fetchers.prices import fetch_daily_prices_any
    from arf.technical import (
        calculate_chip_distribution,
        calculate_technical_indicators,
        score_stock_technical,
    )

    cio_book_tickers: set[str] = set()
    try:
        book = load_cio_book()
        cio_book_tickers = set(book_held_tickers(book)) | set(book_watch_tickers(book))
    except Exception as exc:
        log.warning("Could not load CIO book for technical pipeline scoping: %s", exc)

    scored_stocks = [
        e for e in universe
        if (
            e.pool is not None
            and (e.leg == leg if leg else e.leg in ("US", "China"))
        )
        or (
            e.ticker.upper() in cio_book_tickers
            and e.leg in ("US", "China", "Europe-ref")
            and (leg is None or e.leg == leg)
        )
    ]
    if not scored_stocks:
        return

    console.print(f"Running technical pipeline for {len(scored_stocks)} universe/book stocks...")
    tech_rows = []
    
    # Estimate outstanding shares for each stock from the fundamental snapshot
    # outstanding_shares = (market_cap_usd * fx_rate_usd) / price
    shares_map = {}
    for _, r in df.iterrows():
        ticker = r["ticker"]
        mc_usd = r.get("market_cap_usd")
        fx = r.get("fx_rate_usd", 1.0)  # Default to 1.0 (e.g., US stocks)
        price = r.get("price")
        if mc_usd and price:
            shares = (mc_usd * fx) / price
            # Adjust scaling if needed (A-shares might need scaling, but keep it generic)
            if shares < 1_000_000:
                shares *= 1_000_000
            shares_map[ticker] = shares
            
    # 250 calendar days lookback to calculate moving averages and chip decay accurately
    start_date = as_of - timedelta(days=250)
    start_str = start_date.strftime("%Y-%m-%d")
    end_str = as_of.strftime("%Y-%m-%d")
    
    for entry in scored_stocks:
        ticker = entry.ticker
        try:
            # 1. Fetch daily prices with market-aware fallbacks:
            #    A-shares: AkShare/Tencent -> Baostock fallback (Cloud Run safe)
            #    HK: yfinance -> AkShare fallback (new listings)
            #    US/EU: yfinance with Yahoo alias mapping
            fetch_symbol = (
                resolve_europe_yf_symbol(ticker)
                if entry.leg == "Europe-ref"
                else ticker
            )
            prices_df = fetch_daily_prices_any(fetch_symbol, start_str, end_str, adjust="qfq")
            if not prices_df.empty and fetch_symbol != ticker:
                prices_df["ticker"] = ticker
            is_a_share = entry.leg == "China" and ticker.endswith((".SZ", ".SH"))
                
            if prices_df.empty:
                log.warning("No daily prices returned for %s in technical pipeline", ticker)
                continue
                
            # 2. Save daily prices
            upsert_daily_prices(conn, prices_df)
            
            # 3. Calculate indicators
            ind_df = calculate_technical_indicators(prices_df)
            if ind_df.empty:
                continue
                
            # 4. Calculate chips
            shares = shares_map.get(ticker, 100_000_000.0)
            chip_metrics = calculate_chip_distribution(prices_df, shares, is_a_share=is_a_share)
            profit_ratio, avg_cost, c90_min, c90_max, c70_min, c70_max = chip_metrics
            
            # 5. Score technical
            latest = ind_df.iloc[-1]
            score = score_stock_technical(latest, chip_metrics)
            
            tech_rows.append({
                "ticker": ticker,
                "technical_score": score,
                "ma5": latest.get("ma5"),
                "ma10": latest.get("ma10"),
                "ma20": latest.get("ma20"),
                "ma30": latest.get("ma30"),
                "ma60": latest.get("ma60"),
                "ma120": latest.get("ma120"),
                "ma_bullish_alignment": (
                    bool(latest.get("ma_bullish_alignment", False))
                    if pd.notna(latest.get("ma_bullish_alignment", False))
                    else False
                ),
                "macd_dif": latest.get("macd_dif"),
                "macd_dea": latest.get("macd_dea"),
                "macd_hist": latest.get("macd_hist"),
                "rsi": latest.get("rsi"),
                "bollinger_mid": latest.get("bollinger_mid"),
                "bollinger_upper": latest.get("bollinger_upper"),
                "bollinger_lower": latest.get("bollinger_lower"),
                "atr": latest.get("atr"),
                "chip_profit_ratio": profit_ratio,
                "chip_avg_cost": avg_cost,
                "chip_90_cost_min": c90_min,
                "chip_90_cost_max": c90_max,
                "chip_70_cost_min": c70_min,
                "chip_70_cost_max": c70_max
            })
        except Exception as e:
            log.warning("Technical pipeline failed for %s: %s", ticker, e)
            
    if tech_rows:
        tech_df = pd.DataFrame(tech_rows)
        upsert_technical_metrics(conn, tech_df, as_of)
        console.print(f"Cached technical and chip metrics for {len(tech_rows)} stocks in DuckDB")


def _run_research_pipeline(
    conn,
    universe: list[UniverseEntry],
    as_of: date,
    leg: str | None = None,
) -> None:
    """Fetch + persist institutional research reports for the scored universe.

    Layer-1 structured consensus data (A-share via Eastmoney, US/HK via yfinance)
    that the thermometer / Gemini narrative layer reconciles against ARF froth.
    Per-ticker failures are tolerated; the whole stage never crashes the pipeline.
    """
    from arf.db import upsert_research_reports
    from arf.fetchers.research import fetch_research_reports

    scored_stocks = [
        e for e in universe
        if e.pool is not None and (e.leg == leg if leg else e.leg in ("US", "China"))
    ]
    if not scored_stocks:
        return

    console.print(f"Fetching institutional research for {len(scored_stocks)} stocks…")
    frames: list[pd.DataFrame] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            pool.submit(fetch_research_reports, e.ticker, as_of): e
            for e in scored_stocks
        }
        for future in as_completed(futures):
            entry = futures[future]
            try:
                df = future.result()
                if not df.empty:
                    frames.append(df)
            except Exception as exc:
                log.warning("Research fetch failed for %s: %s", entry.ticker, exc)

    research_df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    upsert_research_reports(conn, research_df, as_of)
    console.print(
        f"Cached {len(research_df)} research rows "
        f"for {research_df['ticker'].nunique() if not research_df.empty else 0} stocks"
    )


def _run_value_chain_pipeline(conn, df: pd.DataFrame, as_of: date) -> None:
    """Compute + persist the 双价值链 (dual AI value-chain) layer snapshot.

    Reuses the day's already-fetched market caps for scored-universe tickers;
    fetches a handful of extra tickers directly. Per-ticker failures are
    tolerated; the whole stage never crashes the pipeline.
    """
    from arf.db import upsert_value_chain
    from arf.value_chain import compute_value_chain

    market_caps = (
        df.dropna(subset=["market_cap_usd"])
        .set_index("ticker")["market_cap_usd"]
        .to_dict()
    )
    console.print("Computing 双价值链 market-cap snapshot…")
    rows = compute_value_chain(as_of, market_caps)
    upsert_value_chain(conn, as_of, rows)
    console.print(f"Persisted {len(rows)} 双价值链 layer/leg rows for {as_of}")


def _maybe_generate_cio_briefings(
    conn,
    as_of: date,
    report_dir: Path,
    lang: str = "en",
) -> tuple[Path | None, Path | None]:
    """Emit Monday-ready Weekly Delta and Autonomous CIO Decision Packet markdowns.

    Failures here MUST NOT crash the pipeline. Returns ``(delta_path, packet_path)``
    for GCS upload by the caller.
    """
    report_dir.mkdir(parents=True, exist_ok=True)
    delta_path: Path | None = None
    packet_path: Path | None = None

    try:
        from arf.alerts import compute_weekly_delta, render_weekly_briefing_markdown

        delta = compute_weekly_delta(conn, as_of=as_of)
        delta_md = render_weekly_briefing_markdown(delta, lang=lang)
        delta_path = report_dir / f"weekly_delta_{as_of}.md"
        delta_path.write_text(delta_md, encoding="utf-8")
        console.print(f"Weekly delta briefing written: {delta_path}")
    except ValueError as exc:
        log.info("Skipping weekly delta briefing for %s: %s", as_of, exc)
    except Exception:
        log.exception("Weekly delta briefing generation failed — continuing pipeline")

    try:
        from arf.agent.cio_loop import build_cio_decision_packet

        packet = build_cio_decision_packet(conn, as_of=as_of, lang=lang)
        packet_path = report_dir / f"cio_packet_{as_of}.md"
        packet_path.write_text(packet.markdown_brief, encoding="utf-8")
        console.print(
            f"CIO decision packet written: {packet_path} "
            f"({len(packet.watchdog_alerts)} alerts, {len(packet.proposals)} proposals)"
        )
    except Exception:
        log.exception("CIO decision packet generation failed — continuing pipeline")

    return delta_path, packet_path


def _run_forecast_pipeline(conn, as_of: date) -> None:
    """Compute and persist 4-layer predictive forecasts for the universe."""
    from arf.forecast import generate_forecasts_for_universe

    console.print("Computing 4-layer predictive forecasts (Barometer engine)…")
    fc_df = generate_forecasts_for_universe(as_of, conn, persist=True)
    console.print(f"Persisted {len(fc_df)} forward forecasts for {as_of}")


def run_pipeline(
    as_of: date,
    data_dir: Path = Path("data"),
    report_dir: Path = Path("reports"),
    universe_path: Path = Path("config/universe.yaml"),
    trigger_source: str = "manual",
    leg: str | None = None,
    lang: str | None = None,
) -> pd.DataFrame:
    """Run the full ARF pipeline for a given as-of date.

    ``lang`` selects the language of the persisted research synthesis and the
    one-click weekly report (``"en"`` or ``"zh"``). Defaults to ``$ARF_LANG``,
    then English, so scheduled runs no longer silently emit Chinese artifacts
    while the webapp is English-first.

    If env OUTPUT_TARGET=gcs, downloads the existing arf.db from
    `gs://$GCS_BUCKET/$GCS_DB_OBJECT` before running, and uploads the updated DB
    plus the snapshot parquet + markdown report when finished.
    """
    lang = (lang or os.getenv("ARF_LANG") or "en").lower()
    if lang not in ("en", "zh"):
        log.warning("Unsupported ARF_LANG=%r — falling back to 'en'", lang)
        lang = "en"
    leg_str = f" [leg: {leg}]" if leg else ""
    console.print(f"[bold]ARF pipeline[/bold] — as of {as_of}{leg_str} (trigger: {trigger_source})")

    db_path = data_dir / "arf.db"
    if storage.is_gcs_mode():
        storage.download_db_if_present(db_path)

    conn = init_db(db_path)
    universe = load_universe(universe_path, conn=conn, as_of=as_of)
    console.print(f"Loaded {len(universe)} universe entries (YAML + dynamic overlays)")
    run_id = uuid.uuid4().hex
    start_run(conn, run_id=run_id, as_of_date=as_of, trigger_source=trigger_source)

    try:
        # Weekly full runs automatically scan for Pre-IPO graduations and
        # surging 3-market AI hotspots, then reload so new names get scored now.
        if leg is None and os.getenv("ARF_ENABLE_AUTO_DISCOVERY", "true").lower() == "true":
            try:
                from arf.discovery import run_auto_discovery

                disc = run_auto_discovery(conn, universe, as_of)
                if disc.get("added") or disc.get("expired"):
                    console.print(
                        f"Auto-discovery: +{len(disc.get('added', []))} added "
                        f"({len(disc.get('graduations', []))} graduations, "
                        f"{len(disc.get('hotspots', []))} hotspots), "
                        f"{disc.get('expired', 0)} expired"
                    )
                    universe = load_universe(universe_path, conn=conn, as_of=as_of)
            except Exception:
                log.exception("Auto-discovery stage failed — continuing weekly pipeline")

        console.print("Fetching market data…")
        stocks = fetch_all(universe, as_of, leg=leg)
        outcomes = [(s.ticker, _outcome_for(s), s.data_source or None) for s in stocks]
        ok = sum(1 for _, st, _ in outcomes if st == "ok")
        failed = sum(1 for _, st, _ in outcomes if st == "error")
        console.print(
            f"Fetched {len(stocks)} stocks "
            f"({sum(1 for s in stocks if s.price is not None)} with price data)"
        )

        df = _build_scoring_df(stocks, universe)
        preserved_rows = None
        if leg is not None:
            try:
                preserved_rows = _carry_forward_other_leg_rows(conn, as_of, leg)
                if not preserved_rows.empty:
                    console.print(
                        f"Preserving {len(preserved_rows)} rows for other legs "
                        f"from the existing snapshot"
                    )
            except Exception as exc:
                log.warning("Could not preserve existing rows for other legs: %s", exc)

        df = _merge_leg_scoped_snapshot(df, preserved_rows)

        upsert_snapshot(conn, df, as_of, run_id=run_id)
        record_fetch_outcomes(conn, run_id, outcomes)
        console.print(f"Snapshot saved to {db_path}")

        # Archive the active quarterly pool so the 组合管理 page has the roster
        # even before the first rotation (idempotent per pool_id).
        _archive_active_pools(conn, universe)

        # Pre-calculate and cache technical indicators for A-shares
        try:
            _run_technical_pipeline(conn, df, universe, as_of, leg=leg)
        except Exception:
            log.exception("Technical indicators cache failed - continuing main pipeline")

        # Fetch + cache institutional research reports (layer-1 consensus data)
        try:
            _run_research_pipeline(conn, universe, as_of, leg=leg)
        except Exception:
            log.exception("Research report cache failed - continuing main pipeline")

        # Synthesise sell-side research vs ARF froth for the thermometer (layer-2)
        try:
            _maybe_generate_research_synthesis(conn, df, as_of, lang=lang)
        except Exception:
            log.exception("Research synthesis failed - continuing main pipeline")

        # Dual AI value-chain (双价值链) layer market-cap snapshot
        try:
            _run_value_chain_pipeline(conn, df, as_of)
        except Exception:
            log.exception("Value-chain snapshot failed - continuing main pipeline")

        # 4-Layer Predictive Forecasting Engine (The Barometer)
        try:
            _run_forecast_pipeline(conn, as_of)
        except Exception:
            log.exception("Predictive forecast pipeline failed - continuing main pipeline")

        _maybe_generate_gemini_summaries(conn, df, as_of)

        # WSJ & NYT Financial Press Intelligence Sync
        try:
            from arf.news.sync import sync_financial_press
            console.print("Syncing WSJ & NYT financial press intelligence…")
            news_count = sync_financial_press(conn=conn, max_items_per_feed=25, as_of=as_of)
            console.print(f"Synced {news_count} relevant financial press articles")
        except Exception:
            log.exception("Financial press sync failed - continuing main pipeline")

        # Write parquet
        snap_dir = data_dir / "snapshots"
        snap_dir.mkdir(parents=True, exist_ok=True)
        parquet_path = snap_dir / f"arf_{as_of}.parquet"
        df["as_of_date"] = as_of
        df.to_parquet(parquet_path, index=False)
        console.print(f"Parquet written: {parquet_path}")

        # Render reports
        thermo = query_thermometer_series(conn)
        write_report(df, thermo, as_of, report_dir, conn=conn)
        console.print(f"Reports written to {report_dir}/")

        # One-click weekly report auto-generation
        _maybe_generate_weekly_report(as_of, data_dir, report_dir, trigger_source, lang=lang)

        # Automated Weekly SFO Delta & CIO Decision Packet briefings — full-universe
        # runs only, so daily leg-scoped Lighthouse runs (--leg China) never overwrite
        # the Monday weekly briefing aliases in GCS.
        delta_path: Path | None = None
        packet_path: Path | None = None
        if leg is None:
            delta_path, packet_path = _maybe_generate_cio_briefings(
                conn, as_of, report_dir, lang=lang
            )
        else:
            log.info("Skipping weekly CIO briefings for leg-scoped run (--leg %s)", leg)

        status = "partial" if failed > 0 else "success"
        finish_run(
            conn, run_id=run_id, status=status,
            tickers_total=len(stocks), tickers_ok=ok, tickers_failed=failed,
        )
        conn.close()
    except Exception as exc:
        log.exception("Pipeline failed")
        try:
            finish_run(
                conn, run_id=run_id, status="error",
                tickers_total=0, tickers_ok=0, tickers_failed=0,
                error_message=str(exc),
            )
        finally:
            conn.close()
        if storage.is_gcs_mode():
            # Persist the run-failure record so the webapp can show it.
            try:
                storage.upload_db(db_path)
            except storage.GCSGenerationConflictError:
                log.warning("Skipping failure-record DB upload due to GCS generation conflict")
            except Exception:
                log.exception("Failed to upload DB after pipeline failure")
        raise

    # Upload outside the DB try/except so upload errors (including 412 conflicts)
    # are never caught by finish_run() against an already-closed connection.
    if storage.is_gcs_mode():
        try:
            storage.upload_db(db_path)
        except storage.GCSGenerationConflictError:
            log.error(
                "GCS generation conflict uploading arf.db after full pipeline (%s) — aborting without overwrite",
                as_of,
            )
            raise
        storage.upload_artifact(parquet_path, f"snapshots/arf_{as_of}.parquet")
        md_path = report_dir / f"arf_{as_of}.md"
        if md_path.exists():
            storage.upload_artifact(md_path, f"reports/arf_{as_of}.md")
        thermo_html = report_dir / "thermometer.html"
        if thermo_html.exists():
            storage.upload_artifact(thermo_html, "reports/thermometer.html")
        if delta_path is not None and delta_path.exists():
            storage.upload_artifact(delta_path, f"reports/weekly_delta_{as_of}.md")
            storage.upload_artifact(delta_path, "reports/latest_weekly_delta.md")
        if packet_path is not None and packet_path.exists():
            storage.upload_artifact(packet_path, f"reports/cio_packet_{as_of}.md")
            storage.upload_artifact(packet_path, "reports/latest_cio_packet.md")
        console.print("Synced artifacts to GCS")

    _maybe_emit_exception_packet(
        db_path=db_path,
        as_of=as_of,
        data_dir=data_dir,
        book_path=None,
        lang=lang,
    )
    _print_health_summary(df, as_of)
    return df


def _maybe_emit_exception_packet(
    db_path: Path,
    as_of: date,
    data_dir: Path,
    book_path: Path | None = None,
    lang: str = "en",
) -> None:
    """Emit deterministic AX/UX exception packet without ever failing the pipeline."""
    import duckdb

    from arf.packets import emit_exception_packet

    pkt_conn = None
    try:
        pkt_conn = duckdb.connect(str(db_path), read_only=True)
        out = emit_exception_packet(
            pkt_conn,
            as_of=as_of,
            data_dir=data_dir,
            book_path=book_path,
            upload_gcs=storage.is_gcs_mode(),
            lang=lang,
        )
        console.print(
            f"Exception packet emitted: {out['latest_json']} (status={out['status']})"
        )
    except Exception:
        log.exception("Exception packet emission failed — continuing")
    finally:
        if pkt_conn is not None:
            pkt_conn.close()


def _print_health_summary(df: pd.DataFrame, as_of: date) -> None:
    """Console coverage + calibration gate after each pipeline run."""
    from arf.health import calibration_check, coverage_report

    cov = coverage_report(df, as_of=as_of)
    console.print("\n[bold]Data coverage[/bold]")
    for leg_name, leg in cov.legs.items():
        console.print(
            f"  {leg_name}: scored {leg.n_scored}/{leg.n_tickers}  "
            f"V-C1={leg.v_c1_usable} C2={leg.v_c2_usable} C3={leg.v_c3_usable}"
        )
    if cov.warnings:
        for w in cov.warnings:
            console.print(f"  [yellow]⚠ {w}[/yellow]")
    else:
        console.print("  [green]no coverage warnings[/green]")

    cal = calibration_check(df, as_of=as_of)
    console.print(
        f"\n[bold]Calibration suite[/bold]  "
        f"{cal.n_pass} pass / {cal.n_fail} fail / {cal.n_missing} missing"
    )
    for r in cal.results:
        band = f"D{r.expected_lo}–D{r.expected_hi}"
        if r.status == "pass":
            color = "green"
            detail = f"D{r.decile} ARF={r.arf:.1f}" if r.arf is not None else f"D{r.decile}"
        elif r.status == "fail":
            color = "red"
            detail = (
                f"D{r.decile} ARF={r.arf:.1f} E={r.e_score:.0f} V={r.v_score:.0f}"
                if r.arf is not None and r.e_score is not None and r.v_score is not None
                else f"D{r.decile}"
            )
        else:
            color = "yellow"
            detail = "not found / null decile"
        froth = " ★" if r.froth_flag else ""
        console.print(
            f"  [{color}]{r.status.upper():7}[/{color}] {r.ticker:12} "
            f"{detail}{froth}  (expected {band})"
        )


def _latest_daily_close(conn, ticker: str, as_of: date) -> tuple[date, float] | None:
    row = conn.execute(
        """
        SELECT date, close FROM daily_prices
        WHERE UPPER(ticker) = ? AND date <= ? AND close IS NOT NULL AND close > 0
        ORDER BY date DESC LIMIT 1
        """,
        [ticker.strip().upper(), as_of],
    ).fetchone()
    if row is None:
        return None
    raw_d, raw_c = row
    dt = raw_d.date() if isinstance(raw_d, datetime) else raw_d
    return dt, float(raw_c)


def run_daily_mtm(
    as_of: date,
    data_dir: Path = Path("data"),
    universe_path: Path = Path("config/universe.yaml"),
    book_path: Path | None = None,
    trigger_source: str = "manual",
    leg: str | None = None,
) -> dict[str, dict]:
    """Run the fast daily post-close MTM, technical, Watchdog, and (US) press batch.

    Deliberately does NOT write to ``snapshot_revisions``, does NOT call Gemini,
    and does NOT emit weekly briefings — keeping the weekly valuation cadence
    clean while updating live operational NAV history every trading day.
    """
    from datetime import timedelta

    from arf.agent.cio_loop import evaluate_thesis_watchdog
    from arf.cio_book import evaluate_portfolio_mtm, load_cio_book, resolve_cio_book_path
    from arf.db import query_latest, upsert_daily_prices, upsert_portfolio_mtm_history
    from arf.fetchers.fx import fetch_observed_fx_rates
    from arf.fetchers.prices import fetch_daily_prices_any

    leg_label = leg or "all"
    console.print(
        f"[bold]ARF daily-mtm[/bold] — as of {as_of} [leg: {leg_label}] (trigger: {trigger_source})"
    )

    db_path = data_dir / "arf.db"
    if storage.is_gcs_mode():
        storage.download_db_if_present(db_path)

    conn = init_db(db_path)
    universe = load_universe(universe_path, conn=conn, as_of=as_of)
    run_id = uuid.uuid4().hex
    start_run(
        conn,
        run_id=run_id,
        as_of_date=as_of,
        trigger_source=f"{trigger_source}:daily-mtm:{leg_label}",
    )

    try:
        latest_snap = query_latest(conn)
        try:
            observed_fx = fetch_observed_fx_rates()
        except Exception as exc:
            log.warning("Live FX fetch failed in daily-mtm (%s) — using USD=1.0 only", exc)
            observed_fx = {"USD": 1.0}

        tech_failed = False
        try:
            _run_technical_pipeline(conn, latest_snap, universe, as_of, leg=leg)
        except Exception:
            tech_failed = True
            log.exception("Technical pipeline failed in daily-mtm — continuing")

        resolved_book_path = book_path if book_path is not None else resolve_cio_book_path()
        book = load_cio_book(resolved_book_path)
        results: dict[str, dict] = {}
        matching_held: list[str] = []
        fresh_by_ticker: dict[str, bool] = {}

        if book is not None:
            bench_start = (as_of - timedelta(days=30)).isoformat()
            bench_end = as_of.isoformat()
            for portfolio in book.portfolios:
                if leg is not None and portfolio.leg != leg:
                    continue
                try:
                    bench_df = fetch_daily_prices_any(
                        portfolio.benchmark, bench_start, bench_end, adjust="qfq"
                    )
                    if not bench_df.empty:
                        upsert_daily_prices(conn, bench_df)
                except Exception as exc:
                    log.warning("Benchmark bar fetch failed for %s: %s", portfolio.benchmark, exc)

                latest_prices: dict[str, tuple[date, float]] = {}
                for holding in portfolio.holdings:
                    tk = holding.ticker.strip().upper()
                    matching_held.append(tk)
                    hit = _latest_daily_close(conn, tk, as_of)
                    # Explicitly fetch holdings absent from universe.yaml (or stale vs as_of)
                    # so off-universe book names never freeze silently at cost/snapshot price.
                    if hit is None or hit[0] < as_of:
                        try:
                            h_df = fetch_daily_prices_any(tk, bench_start, bench_end, adjust="qfq")
                            if not h_df.empty:
                                upsert_daily_prices(conn, h_df)
                                hit = _latest_daily_close(conn, tk, as_of)
                        except Exception as exc:
                            log.warning("Explicit bar fetch failed for holding %s: %s", tk, exc)
                    if hit is None:
                        log.warning("No daily close <= %s found for holding %s", as_of, tk)
                        fresh_by_ticker[tk] = False
                    else:
                        latest_prices[tk] = hit
                        fresh_by_ticker[tk] = hit[0] == as_of

                bench_hit = _latest_daily_close(conn, portfolio.benchmark, as_of)
                bench_close = bench_hit[1] if bench_hit is not None else None

                # Guard against stamping stale closes under a market-holiday date.
                has_fresh_bar = any(d == as_of for d, _ in latest_prices.values()) or (
                    bench_hit is not None and bench_hit[0] == as_of
                )
                if not has_fresh_bar:
                    log.info(
                        "Skipping portfolio_mtm_history write for %s on %s: "
                        "no bar dated %s (market holiday or fetch outage)",
                        portfolio.id,
                        as_of,
                        as_of,
                    )
                    continue

                mtm = evaluate_portfolio_mtm(
                    portfolio,
                    latest_snap,
                    latest_prices=latest_prices,
                    fx_rates=observed_fx,
                    as_of=as_of,
                )
                upsert_portfolio_mtm_history(
                    conn,
                    summary=mtm["summary"],
                    positions_df=mtm["positions"],
                    as_of_date=as_of,
                    benchmark=portfolio.benchmark,
                    benchmark_close=bench_close,
                    fx_rates=observed_fx,
                )
                results[portfolio.id] = mtm
                console.print(
                    f"Recorded MTM for {portfolio.id}: "
                    f"{mtm['summary']['currency_symbol']}{mtm['summary']['nav']:,.2f} "
                    f"({mtm['summary']['total_return_pct']:+.2%})"
                )

        if matching_held:
            try:
                alerts = evaluate_thesis_watchdog(
                    conn,
                    as_of=as_of,
                    held_tickers=list(dict.fromkeys(matching_held)),
                    snap_df=latest_snap,
                    book_path=resolved_book_path,
                )
                if alerts:
                    log.warning("Daily Watchdog triggered %d alert(s) for %s", len(alerts), leg_label)
            except Exception:
                log.exception("Daily Watchdog audit failed — continuing")

        if leg in (None, "US"):
            try:
                from arf.news.sync import sync_financial_press

                console.print("Syncing WSJ & NYT financial press intelligence…")
                news_count = sync_financial_press(conn=conn, max_items_per_feed=25, as_of=as_of)
                console.print(f"Synced {news_count} relevant financial press articles")
            except Exception:
                log.exception("Financial press sync failed in daily-mtm — continuing")

        unique_holdings = list(dict.fromkeys(matching_held))
        total_holdings = len(unique_holdings)
        fresh_ok = sum(1 for tk in unique_holdings if fresh_by_ticker.get(tk, False))
        stale_or_missing = total_holdings - fresh_ok
        run_status = "partial" if (tech_failed or stale_or_missing > 0) else "success"
        finish_run(
            conn,
            run_id=run_id,
            status=run_status,
            tickers_total=total_holdings,
            tickers_ok=fresh_ok,
            tickers_failed=stale_or_missing,
        )
        conn.close()
    except Exception as exc:
        log.exception("Daily MTM run failed")
        try:
            finish_run(
                conn,
                run_id=run_id,
                status="error",
                tickers_total=0,
                tickers_ok=0,
                tickers_failed=0,
                error_message=str(exc),
            )
        finally:
            conn.close()
        if storage.is_gcs_mode():
            try:
                storage.upload_db(db_path)
            except storage.GCSGenerationConflictError:
                log.warning("Skipping failure-record DB upload due to GCS generation conflict")
            except Exception:
                log.exception("Failed to upload DB after daily-mtm failure")
        raise

    # Upload outside the DB try/except so upload errors never hit the closed conn.
    if storage.is_gcs_mode():
        try:
            storage.upload_db(db_path)
        except storage.GCSGenerationConflictError:
            log.error(
                "GCS generation conflict uploading arf.db after daily-mtm (%s) — aborting without overwrite",
                leg_label,
            )
            raise

    _maybe_emit_exception_packet(
        db_path=db_path,
        as_of=as_of,
        data_dir=data_dir,
        book_path=resolved_book_path,
        lang=(os.getenv("ARF_LANG") or "en").lower(),
    )
    return results


def run_discovery(
    as_of: date,
    data_dir: Path = Path("data"),
    universe_path: Path = Path("config/universe.yaml"),
    trigger_source: str = "manual",
) -> dict:
    """Standalone GCS-safe auto-discovery run (Pre-IPO graduations + 3-market hotspots)."""
    from arf.discovery import run_auto_discovery

    db_path = data_dir / "arf.db"
    if storage.is_gcs_mode():
        storage.download_db_if_present(db_path)

    conn = init_db(db_path)
    run_id = uuid.uuid4().hex
    start_run(conn, run_id=run_id, as_of_date=as_of, trigger_source=f"{trigger_source}:discovery")
    try:
        universe = load_universe(universe_path, conn=conn, as_of=as_of)
        summary = run_auto_discovery(conn, universe, as_of)
        added = len(summary.get("added", []))
        finish_run(
            conn, run_id=run_id, status="success",
            tickers_total=added, tickers_ok=added, tickers_failed=0,
        )
        conn.close()
    except Exception as exc:
        log.exception("Discovery run failed")
        try:
            finish_run(
                conn, run_id=run_id, status="error",
                tickers_total=0, tickers_ok=0, tickers_failed=0, error_message=str(exc),
            )
        finally:
            conn.close()
        raise

    if storage.is_gcs_mode():
        storage.upload_db(db_path)
    return summary


def run_monthly_rotation(
    as_of: date,
    data_dir: Path = Path("data"),
    report_dir: Path = Path("reports"),
    universe_path: Path = Path("config/universe.yaml"),
    trigger_source: str = "manual",
) -> dict:
    """Standalone GCS-safe monthly pool rotation persisted to DuckDB ``universe_dynamic``."""
    from arf.pool import rotate_pool

    db_path = data_dir / "arf.db"
    if storage.is_gcs_mode():
        storage.download_db_if_present(db_path)

    conn = init_db(db_path)
    run_id = uuid.uuid4().hex
    start_run(conn, run_id=run_id, as_of_date=as_of, trigger_source=f"{trigger_source}:monthly-rotate")
    try:
        summary = rotate_pool(
            conn,
            universe_path=universe_path,
            as_of=as_of,
            report_dir=report_dir,
            persist_yaml=False,
            persist_dynamic=True,
        )
        n_in = int(summary.get("swapped_in", 0))
        finish_run(
            conn, run_id=run_id, status="success",
            tickers_total=n_in, tickers_ok=n_in, tickers_failed=0,
        )
        conn.close()
    except Exception as exc:
        log.exception("Monthly rotation failed")
        try:
            finish_run(
                conn, run_id=run_id, status="error",
                tickers_total=0, tickers_ok=0, tickers_failed=0, error_message=str(exc),
            )
        finally:
            conn.close()
        raise

    if storage.is_gcs_mode():
        storage.upload_db(db_path)
        report_path = Path(summary["report"])
        if report_path.exists():
            storage.upload_artifact(report_path, f"reports/{report_path.name}")
    return summary


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Run the ARF pipeline")
    parser.add_argument("--as-of", required=False, type=date.fromisoformat,
                        default=None,
                        help="Snapshot date (YYYY-MM-DD). Defaults to env AS_OF or today UTC.")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--report-dir", type=Path, default=Path("reports"))
    parser.add_argument("--universe", type=Path, default=Path("config/universe.yaml"))
    parser.add_argument("--leg", choices=["US", "China"], default=None,
                        help="Filter pipeline to a specific leg (US or China).")
    parser.add_argument("--mode", choices=["full", "daily-mtm", "discovery", "monthly-rotate"], default="full",
                        help="Pipeline mode: full weekly valuation, daily-mtm, discovery, or monthly-rotate.")
    parser.add_argument("--trigger-source", default=os.getenv("TRIGGER_SOURCE", "manual"),
                        help="Tag for the run record: manual|scheduler|webapp|lighthouse")
    parser.add_argument("--lang", choices=["en", "zh"], default=None,
                        help="Language for generated research synthesis and weekly report. "
                             "Defaults to env ARF_LANG, then 'en'.")
    args = parser.parse_args()

    as_of = args.as_of
    if as_of is None:
        env_date = os.getenv("AS_OF")
        as_of = date.fromisoformat(env_date) if env_date else date.today()

    if args.mode == "daily-mtm":
        run_daily_mtm(
            as_of=as_of,
            data_dir=args.data_dir,
            universe_path=args.universe,
            trigger_source=args.trigger_source,
            leg=args.leg,
        )
        return
    if args.mode == "discovery":
        run_discovery(
            as_of=as_of,
            data_dir=args.data_dir,
            universe_path=args.universe,
            trigger_source=args.trigger_source,
        )
        return
    if args.mode == "monthly-rotate":
        run_monthly_rotation(
            as_of=as_of,
            data_dir=args.data_dir,
            report_dir=args.report_dir,
            universe_path=args.universe,
            trigger_source=args.trigger_source,
        )
        return

    run_pipeline(
        as_of=as_of,
        data_dir=args.data_dir,
        report_dir=args.report_dir,
        universe_path=args.universe,
        trigger_source=args.trigger_source,
        leg=args.leg,
        lang=args.lang,
    )


if __name__ == "__main__":
    main()
