"""Storage abstraction: DATA_SOURCE=local reads data/arf.db, DATA_SOURCE=gcs downloads from GCS."""
import contextlib
import logging
import os
import shutil
import tempfile
import threading
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import pandas as pd
import streamlit as st

log = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_SOURCE = os.getenv("DATA_SOURCE", "local").strip().lower()
LOCAL_DB_PATH = Path(os.getenv("LOCAL_DB_PATH", str(_REPO_ROOT / "data" / "arf.db")))
GCS_BUCKET = os.getenv("GCS_BUCKET", "")
GCS_DB_OBJECT = os.getenv("GCS_DB_OBJECT", "arf.db")


def _ensure_schema(path: Path) -> None:
    """Apply ARF DB schema migrations (idempotent) before opening."""
    from arf.db import init_db  # local import to avoid Streamlit reload churn
    conn = init_db(path)
    conn.close()


_ACTIVE_DB_PATH: Path | None = None
_CONN_TMP_DIRS: dict[int, Path] = {}
_CONN_TMP_DIRS_LOCK = threading.Lock()
# GCS generation of the object this instance downloaded from. Used as an
# optimistic-concurrency guard: an upload only succeeds if nobody (the
# pipeline job) has replaced the object since we read it.
_DOWNLOADED_GENERATION: int | None = None


def _release_cached_conn(conn: duckdb.DuckDBPyConnection | None = None) -> None:
    """Close cached DuckDB handle and reclaim its Cloud Run /tmp tmpfs directory."""
    if conn is None:
        return
    with _CONN_TMP_DIRS_LOCK:
        tmp_dir = _CONN_TMP_DIRS.pop(id(conn), None)
    with contextlib.suppress(Exception):
        conn.close()
    if tmp_dir is not None:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@st.cache_resource(ttl=3600, on_release=_release_cached_conn)
def _open_conn() -> duckdb.DuckDBPyConnection:
    global _ACTIVE_DB_PATH, _DOWNLOADED_GENERATION
    if DATA_SOURCE == "gcs":
        from google.cloud import storage  # type: ignore[import]
        client = storage.Client()
        tmp_dir = Path(tempfile.mkdtemp())
        try:
            tmp_path = tmp_dir / "arf.db"
            blob = client.bucket(GCS_BUCKET).blob(GCS_DB_OBJECT)
            blob.reload()
            _DOWNLOADED_GENERATION = int(blob.generation) if blob.generation else None
            blob.download_to_filename(str(tmp_path))
            _ensure_schema(tmp_path)
            conn = duckdb.connect(str(tmp_path), read_only=False)
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
        with _CONN_TMP_DIRS_LOCK:
            _CONN_TMP_DIRS[id(conn)] = tmp_dir
        _ACTIVE_DB_PATH = tmp_path
        return conn
    _ensure_schema(LOCAL_DB_PATH)
    _ACTIVE_DB_PATH = LOCAL_DB_PATH
    return duckdb.connect(str(LOCAL_DB_PATH), read_only=False)


def get_cursor() -> duckdb.DuckDBPyConnection:
    """Return a thread-safe per-call DuckDB cursor derived from the cached handle."""
    return _open_conn().cursor()


def get_db_path() -> Path:
    """Get the active database file path (resolves temp path in GCS mode)."""
    if _ACTIVE_DB_PATH is None:
        _open_conn()
    return _ACTIVE_DB_PATH


def get_db_version() -> str:
    """Return a cache key that changes when the active database changes."""
    _open_conn()
    if DATA_SOURCE == "gcs" and _DOWNLOADED_GENERATION is not None:
        return f"gcs:{_DOWNLOADED_GENERATION}"
    path = _ACTIVE_DB_PATH
    if path is None:
        raise RuntimeError("ARF database path is unavailable")
    stat = path.stat()
    return f"{DATA_SOURCE}:{stat.st_mtime_ns}:{stat.st_size}"


def persist_db_to_gcs() -> bool:
    """Upload the temp DuckDB back to GCS after an on-demand write.

    GCS is otherwise read-only for the webapp. On-demand forecasting is the
    exception: a row generated into the temp copy is lost with the instance,
    so the next cold start would have to generate it again. The upload is
    conditional on the generation we downloaded, so a concurrent pipeline
    write is never clobbered.
    """
    global _DOWNLOADED_GENERATION
    if DATA_SOURCE != "gcs" or _ACTIVE_DB_PATH is None:
        return False
    if _DOWNLOADED_GENERATION is None:
        log.warning("Refusing to upload arf.db: baseline GCS generation unknown")
        return False

    from google.cloud import storage  # type: ignore[import]

    try:
        # Flush the WAL so the uploaded file contains the committed rows.
        _open_conn().execute("CHECKPOINT")
    except duckdb.Error:
        log.exception("CHECKPOINT failed before GCS upload")

    blob = storage.Client().bucket(GCS_BUCKET).blob(GCS_DB_OBJECT)
    try:
        blob.upload_from_filename(
            str(_ACTIVE_DB_PATH),
            if_generation_match=_DOWNLOADED_GENERATION,
        )
    except Exception:
        # A newer DB (pipeline run) landed after our download; keeping it is
        # correct, and the next cold start will read their version.
        log.exception("Skipped arf.db upload: GCS object changed since download")
        return False

    blob.reload()
    _DOWNLOADED_GENERATION = int(blob.generation) if blob.generation else None
    log.info("Uploaded arf.db to gs://%s/%s", GCS_BUCKET, GCS_DB_OBJECT)
    return True


def _load_forecasts_exact(conn: duckdb.DuckDBPyConnection, as_of: date, horizon_days: int) -> pd.DataFrame:
    """Latest model version per ticker for exactly *as_of* (never another date)."""
    return conn.execute(
        """
        WITH ranked AS (
            SELECT *,
                   ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY created_at DESC) AS rk
            FROM forecasts
            WHERE as_of_date = ? AND horizon_days = ?
        )
        SELECT * EXCLUDE (rk) FROM ranked
        WHERE rk = 1
        ORDER BY expected_beat_pct DESC NULLS LAST
        """,
        [as_of, horizon_days],
    ).fetchdf()


def ensure_forecasts(as_of: date, horizon_days: int = 90) -> pd.DataFrame:
    """Forecasts for *as_of*, generating and persisting them when absent.

    Generation is point-in-time: it uses the snapshot for *as_of* and never a
    later date. In GCS mode the generated rows are uploaded back, so the next
    session (and the pipeline) can read them.
    """
    from arf.forecast import generate_forecasts_for_universe

    conn = _open_conn()
    fc_df = _load_forecasts_exact(conn, as_of, horizon_days)
    if not fc_df.empty:
        return fc_df

    try:
        generate_forecasts_for_universe(as_of, conn, horizon_days=horizon_days, persist=True)
    except Exception:
        log.exception("On-demand forecast generation failed for %s", as_of)
        return pd.DataFrame()

    fc_df = _load_forecasts_exact(conn, as_of, horizon_days)
    if not fc_df.empty:
        persist_db_to_gcs()
    return fc_df


def list_dates() -> list[date]:
    rows = _open_conn().execute(
        "SELECT DISTINCT as_of_date FROM snapshots ORDER BY as_of_date DESC"
    ).fetchall()
    return [r[0] for r in rows]


def load_snapshot(as_of: date) -> pd.DataFrame:
    return _open_conn().execute(
        "SELECT * FROM snapshots WHERE as_of_date = ?", [as_of]
    ).fetchdf()


def latest_complete_snapshot_date(as_of: date) -> date | None:
    """Newest snapshot on or before *as_of* whose core cohort is fully scored.

    A partially written snapshot (rows present, scoring not yet run) has NULL
    ARF for core vendors. Research pages must not present such a snapshot as a
    finished analysis — the scores would have to be invented. Pre-IPO/watch
    rows are excluded from the completeness test because they are never
    scored by design.
    """
    row = _open_conn().execute(
        """
        SELECT MAX(as_of_date)
        FROM (
            SELECT as_of_date,
                   COUNT(*) FILTER (
                       WHERE arf IS NULL AND COALESCE(cohort, 'core') = 'core'
                   ) AS unscored
            FROM snapshots
            WHERE as_of_date <= ?
            GROUP BY as_of_date
        ) WHERE unscored = 0
        """,
        [as_of],
    ).fetchone()
    return row[0] if row else None


def load_thermometer_series() -> pd.DataFrame:
    """Weekly bubble-thermometer metrics, core board only.

    Mirrors arf.db.query_thermometer_series — newcomers rank inside their own
    5-name cohort, so including them adds a phantom D1 per leg every week.
    """
    from arf.db import CORE_ONLY

    return _open_conn().execute(f"""
        SELECT
            as_of_date,
            leg,
            COUNT(*) FILTER (WHERE arf >= 90)       AS count_arf_gte_90,
            COUNT(*) FILTER (WHERE froth_flag = TRUE) AS count_froth,
            -- Absolute froth count: ROE < WACC (10% US, 12% China) AND P/S > 25
            COUNT(*) FILTER (
                WHERE (leg = 'US' AND roe < 0.10 AND ps_ratio > 25) OR
                      (leg = 'China' AND roe < 0.12 AND ps_ratio > 25)
            ) AS count_absolute_froth,
            COUNT(*) FILTER (WHERE COALESCE(solvency_stress_flag, FALSE) = TRUE) AS count_solvency_stress,
            MEDIAN(ev_sales_5yr_percentile)          AS median_ev_sales_pct,
            MEDIAN(implied_growth_gap) * 100         AS median_growth_gap_pct,
            MEDIAN(arf)                              AS median_arf,
            COUNT(*)                                 AS total
        FROM snapshots
        WHERE {CORE_ONLY}
        GROUP BY as_of_date, leg
        ORDER BY as_of_date, leg
    """).fetchdf()


def refresh_data() -> None:
    """Drop the cached connection & data caches so the next query re-reads the source.

    In GCS mode the active path is a downloaded temp file; it must be cleared
    too, otherwise `get_db_path()` keeps handing out the stale download.
    """
    global _ACTIVE_DB_PATH, _DOWNLOADED_GENERATION
    _open_conn.clear()
    st.cache_data.clear()
    _ACTIVE_DB_PATH = None
    _DOWNLOADED_GENERATION = None


def get_conn() -> duckdb.DuckDBPyConnection:
    """The process-wide connection.

    Pages that need to hand data to another component (the CIO replay engine)
    must use this rather than opening a second connection: DuckDB refuses two
    connections to the same file with different configurations.
    """
    return _open_conn()


def load_snapshot_history() -> pd.DataFrame:
    """Every snapshot revision, for point-in-time filtering by the ARF model.

    The `snapshots` view intentionally hides `revision`/`fetched_at`; a
    backtest needs them to avoid reading a correction made after its date.
    """
    try:
        return _open_conn().execute(
            """
            SELECT ticker, as_of_date, revision, fetched_at, leg, arf, decile,
                   froth_flag, e_score, v_score, implied_growth_gap, roe, ps_ratio
            FROM snapshot_revisions
            """
        ).fetchdf()
    except duckdb.Error:
        return _open_conn().execute(
            """
            SELECT ticker, as_of_date, NULL::INTEGER AS revision,
                   NULL::TIMESTAMP AS fetched_at, leg, arf, decile, froth_flag,
                   e_score, v_score, implied_growth_gap, roe, ps_ratio
            FROM snapshots
            """
        ).fetchdf()


def load_price_history(
    tickers: list[str] | tuple[str, ...], start: date, end: date
) -> dict[str, pd.DataFrame]:
    """Daily OHLCV for *tickers* in [start, end], keyed by ticker.

    One query for the whole universe: a replay asks for a rolling window on
    every session, and per-session queries would dominate its runtime.
    """
    if not tickers:
        return {}
    placeholders = ",".join("?" for _ in tickers)
    cursor = get_cursor()
    try:
        frame = cursor.execute(
            f"""
            SELECT ticker, date, open, high, low, close, volume
            FROM daily_prices
            WHERE ticker IN ({placeholders}) AND date >= ? AND date <= ?
            ORDER BY ticker, date
            """,
            [*tickers, start, end],
        ).fetchdf()
    finally:
        cursor.close()
    return {ticker: group.reset_index(drop=True) for ticker, group in frame.groupby("ticker")}


def load_regime_stats(as_of: date) -> dict[str, float | int | date | None]:
    """Bubble-thermometer stats for the latest core-cohort snapshot <= as_of."""
    from arf.db import CORE_ONLY

    row = _open_conn().execute(
        f"""
        SELECT COUNT(*)                                   AS total_scored,
               COUNT(*) FILTER (WHERE froth_flag)         AS froth_count,
               MEDIAN(implied_growth_gap)                 AS median_gap,
               AVG(arf)                                   AS avg_arf,
               MAX(as_of_date)                            AS snapshot_date
        FROM snapshots
        WHERE as_of_date = (
                  SELECT MAX(as_of_date) FROM snapshots
                  WHERE as_of_date <= ? AND arf IS NOT NULL
              )
          AND {CORE_ONLY}
        """,
        [as_of],
    ).fetchone()
    return {
        "total_scored": int(row[0] or 0),
        "froth_count": int(row[1] or 0),
        "median_gap": float(row[2]) if row[2] is not None else None,
        "avg_arf": float(row[3]) if row[3] is not None else None,
        "snapshot_date": row[4],
    }


def load_data_freshness() -> dict[str, object]:
    """Latest snapshot per leg and latest pipeline run per trigger source."""
    conn = _open_conn()
    legs = {
        leg: latest
        for leg, latest in conn.execute(
            "SELECT leg, MAX(as_of_date) FROM snapshots GROUP BY leg ORDER BY leg"
        ).fetchall()
    }
    runs = {
        source or "unknown": (started, status)
        for source, started, status in conn.execute(
            """
            SELECT trigger_source, MAX(started_at), arg_max(status, started_at)
            FROM runs GROUP BY trigger_source
            """
        ).fetchall()
    }
    return {"legs": legs, "runs": runs}


def latest_scored_date(as_of: date, leg: str = "US") -> date | None:
    """The newest snapshot on or before *as_of* whose scores are computed.

    A partially written snapshot (prices/fundamentals fetched, scoring not yet
    run) has rows but NULL ARF; replaying it would silently produce a flat,
    all-neutral book. Filter by *leg* because the two legs complete scoring at
    different times — a China-only score is useless to a US replay.
    """
    row = _open_conn().execute(
        """
        SELECT MAX(as_of_date) FROM snapshots
        WHERE as_of_date <= ? AND leg = ? AND arf IS NOT NULL
        """,
        [as_of, leg],
    ).fetchone()
    return row[0] if row else None


def latest_common_scored_date(as_of: date) -> date | None:
    """Newest snapshot date on or before *as_of* scored for both universe legs."""
    row = _open_conn().execute(
        """
        SELECT as_of_date
        FROM snapshots
        WHERE as_of_date <= ? AND leg IN ('US', 'China') AND arf IS NOT NULL
        GROUP BY as_of_date
        HAVING COUNT(DISTINCT leg) = 2
        ORDER BY as_of_date DESC
        LIMIT 1
        """,
        [as_of],
    ).fetchone()
    return row[0] if row else None


def db_signature() -> str:
    """A cheap fingerprint used as part of replay cache keys."""
    row = _open_conn().execute(
        "SELECT MAX(as_of_date), COUNT(*) FROM snapshots"
    ).fetchone()
    return f"{row[0]}:{row[1]}"


def replay_signature() -> str:
    """Cache key covering both snapshots and daily_prices for replay audits."""
    conn = _open_conn()
    snap_row = conn.execute(
        "SELECT MAX(as_of_date), COUNT(*) FROM snapshots"
    ).fetchone()
    try:
        px_row = conn.execute(
            "SELECT MAX(date), COUNT(*) FROM daily_prices"
        ).fetchone()
        px_sig = f"{px_row[0]}:{px_row[1]}"
    except duckdb.CatalogException:
        px_sig = "missing"
    return f"{snap_row[0]}:{snap_row[1]}|{px_sig}"


def load_runs(limit: int = 20) -> pd.DataFrame:
    return _open_conn().execute(
        "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", [limit]
    ).fetchdf()


def load_latest_run() -> pd.DataFrame:
    return _open_conn().execute(
        "SELECT * FROM runs ORDER BY started_at DESC LIMIT 1"
    ).fetchdf()


def load_fetch_outcomes(run_id: str) -> pd.DataFrame:
    return _open_conn().execute(
        "SELECT * FROM fetch_outcomes WHERE run_id = ? ORDER BY ticker", [run_id]
    ).fetchdf()


def load_gemini_summaries(as_of: date, cohort_key: str) -> pd.DataFrame:
    return _open_conn().execute(
        "SELECT * FROM gemini_summaries WHERE as_of_date = ? AND cohort_key = ? "
        "ORDER BY ticker",
        [as_of, cohort_key],
    ).fetchdf()


def load_research_reports(as_of: date) -> pd.DataFrame:
    return _open_conn().execute(
        "SELECT * FROM research_reports WHERE as_of_date = ? "
        "ORDER BY ticker, report_date DESC",
        [as_of],
    ).fetchdf()


def load_research_synthesis(as_of: date) -> pd.DataFrame:
    return _open_conn().execute(
        "SELECT * FROM research_synthesis WHERE as_of_date = ?", [as_of]
    ).fetchdf()


def list_value_chain_dates(limit: int = 2) -> list[date]:
    try:
        rows = _open_conn().execute(
            "SELECT DISTINCT as_of_date FROM value_chain_snapshot ORDER BY as_of_date DESC LIMIT ?",
            [limit],
        ).fetchall()
        return [r[0] for r in rows]
    except duckdb.CatalogException:
        return []


def load_value_chain(as_of: date | None = None) -> pd.DataFrame:
    """Load the 双价值链 layer/leg snapshot for a date, or the latest one."""
    try:
        if as_of is not None:
            return _open_conn().execute(
                "SELECT * FROM value_chain_snapshot WHERE as_of_date = ? ORDER BY leg, layer",
                [as_of],
            ).fetchdf()
        return _open_conn().execute(
            "SELECT * FROM value_chain_snapshot "
            "WHERE as_of_date = (SELECT MAX(as_of_date) FROM value_chain_snapshot) "
            "ORDER BY leg, layer"
        ).fetchdf()
    except duckdb.CatalogException:
        return pd.DataFrame()


UNIVERSE_PATH = Path(os.getenv("UNIVERSE_PATH", str(_REPO_ROOT / "config" / "universe.yaml")))

_MEMBERSHIP_COLUMNS = [
    "pool_id", "ticker", "leg", "cohort", "listed_at", "added_at", "reason",
]


def _config_pool_ids() -> list[str]:
    """Pool ids assigned in universe.yaml (+ dynamic DuckDB overlay)."""
    try:
        from arf.config import load_universe
        return sorted({e.pool for e in load_universe(UNIVERSE_PATH, conn=_open_conn()) if e.pool})
    except Exception:  # noqa: BLE001 — a missing/unreadable config is not fatal
        return []


def _config_pool_membership(pool_id: str) -> pd.DataFrame:
    """Roster for ``pool_id`` read from universe.yaml (+ dynamic DuckDB overlay)."""
    try:
        from arf.config import load_universe
        universe = load_universe(UNIVERSE_PATH, conn=_open_conn())
    except Exception:  # noqa: BLE001
        return pd.DataFrame(columns=_MEMBERSHIP_COLUMNS)

    rows = [
        {
            "pool_id": pool_id,
            "ticker": e.ticker,
            "leg": e.leg,
            "cohort": e.cohort,
            "listed_at": e.listed_at,
            "added_at": pd.NaT,
            "reason": "universe.yaml",
        }
        for e in universe
        if e.pool == pool_id
    ]
    df = pd.DataFrame(rows, columns=_MEMBERSHIP_COLUMNS)
    return df.sort_values(["leg", "cohort", "ticker"]).reset_index(drop=True)


def list_pool_ids() -> list[str]:
    """Quarterly pool ids, newest first.

    Union of what the DB has archived and what universe.yaml currently
    assigns, so the active quarter is listed before its first pipeline run.
    """
    rows = _open_conn().execute(
        "SELECT DISTINCT pool_id FROM pool_membership"
    ).fetchall()
    return sorted({r[0] for r in rows} | set(_config_pool_ids()), reverse=True)


def pool_membership_is_archived(pool_id: str) -> bool:
    """True when ``pool_id`` has rows in pool_membership (vs. config-only)."""
    n = _open_conn().execute(
        "SELECT COUNT(*) FROM pool_membership WHERE pool_id = ?", [pool_id]
    ).fetchone()[0]
    return bool(n)


def load_pool_membership(pool_id: str | None = None) -> pd.DataFrame:
    """Members of a pool (or the latest one if omitted).

    Falls back to universe.yaml when the DB has nothing archived for the pool.
    """
    if pool_id is None:
        ids = list_pool_ids()
        if not ids:
            return pd.DataFrame(columns=_MEMBERSHIP_COLUMNS)
        pool_id = ids[0]
    df = _open_conn().execute(
        "SELECT * FROM pool_membership WHERE pool_id = ? ORDER BY leg, cohort, ticker",
        [pool_id],
    ).fetchdf()
    if df.empty:
        return _config_pool_membership(pool_id)
    return df


def load_pool_changes(pool_id: str | None = None) -> pd.DataFrame:
    """Rotation in/out changes for a pool (or the latest one if omitted)."""
    if pool_id is not None:
        return _open_conn().execute(
            "SELECT * FROM pool_changes WHERE pool_id = ? ORDER BY direction, ticker",
            [pool_id],
        ).fetchdf()
    return _open_conn().execute(
        "SELECT * FROM pool_changes "
        "WHERE pool_id = (SELECT MAX(pool_id) FROM pool_changes) "
        "ORDER BY direction, ticker"
    ).fetchdf()


def load_forecasts(as_of: date | None = None) -> pd.DataFrame:
    """Load the 4-layer predictive forecasts for a date, or the latest available."""
    conn = _open_conn()
    if as_of is not None:
        return conn.execute(
            "SELECT * FROM forecasts WHERE as_of_date = ? ORDER BY expected_beat_pct DESC NULLS LAST",
            [as_of],
        ).fetchdf()
    return conn.execute(
        "SELECT * FROM forecasts "
        "WHERE as_of_date = (SELECT MAX(as_of_date) FROM forecasts) "
        "ORDER BY expected_beat_pct DESC NULLS LAST"
    ).fetchdf()


def load_forecast_history(as_of: date | None = None) -> pd.DataFrame:
    """Every visible forecast revision for point-in-time replay.

    ``load_forecasts()`` returns a single date (the latest, or an exact one).
    The replay's forecast model filters ``as_of_date <= session`` itself, so
    handing it only the latest snapshot makes it abstain for every earlier
    session — the blend silently falls back to the lagging ARF model. Forecast
    reruns are append-only in ``forecast_revisions``; keeping them all allows
    the model to apply the session's ``created_at`` cutoff rather than using a
    corrected forecast that was not available at the time.
    """
    conn = _open_conn()
    try:
        if as_of is not None:
            return conn.execute(
                """
                SELECT * FROM forecast_revisions
                WHERE as_of_date <= ?
                  AND (created_at IS NULL OR CAST(created_at AS DATE) <= ?)
                ORDER BY as_of_date, ticker, horizon_days, model_version, revision
                """,
                [as_of, as_of],
            ).fetchdf()
        return conn.execute(
            """
            SELECT * FROM forecast_revisions
            ORDER BY as_of_date, ticker, horizon_days, model_version, revision
            """
        ).fetchdf()
    except duckdb.CatalogException:
        try:
            if as_of is not None:
                return conn.execute(
                    """
                    SELECT * FROM forecasts
                    WHERE as_of_date <= ?
                      AND (created_at IS NULL OR CAST(created_at AS DATE) <= ?)
                    ORDER BY as_of_date, ticker
                    """,
                    [as_of, as_of],
                ).fetchdf()
            return conn.execute(
                "SELECT * FROM forecasts ORDER BY as_of_date, ticker"
            ).fetchdf()
        except duckdb.CatalogException:
            return pd.DataFrame()


def load_supply_chain_links(supplier_ticker: str | None = None) -> pd.DataFrame:
    """Load verified supply chain linkages."""
    conn = _open_conn()
    if supplier_ticker:
        return conn.execute(
            "SELECT * FROM supply_chain_links WHERE supplier_ticker = ? ORDER BY revenue_share_pct DESC",
            [supplier_ticker.strip().upper()],
        ).fetchdf()
    return conn.execute(
        "SELECT * FROM supply_chain_links ORDER BY supplier_ticker, revenue_share_pct DESC"
    ).fetchdf()


def load_news_signals(
    ticker: str | None = None,
    layer: str | None = None,
    theme: str | None = None,
    source: str | None = None,
    days: int = 14,
    min_relevance: float = 0.20,
    limit: int = 50,
    as_of: date | None = None,
) -> pd.DataFrame:
    """Load classified financial press signals (WSJ & NYT) with filtering.

    Pass *as_of* for point-in-time consumers (snapshot briefings): the window
    then ends on that date instead of at the current time.
    """
    from arf.news.storage import query_news_signals

    conn = _open_conn()
    try:
        return query_news_signals(
            conn=conn,
            ticker=ticker,
            layer=layer,
            theme=theme,
            source=source,
            days=days,
            min_relevance=min_relevance,
            limit=limit,
            as_of=as_of,
        )
    except Exception:
        return pd.DataFrame()


def load_news_layer_summary(days: int = 14) -> pd.DataFrame:
    """Load aggregated news volume and sentiment by AI stack layer."""
    from arf.news.storage import query_news_summary_by_layer

    conn = _open_conn()
    try:
        return query_news_summary_by_layer(conn=conn, days=days)
    except Exception:
        return pd.DataFrame(columns=["layer", "article_count", "avg_sentiment"])


def load_ticker_news_signals(
    ticker: str,
    days: int = 30,
    limit: int = 20,
    as_of: date | None = None,
) -> pd.DataFrame:
    """Load financial press news articles mentioning a specific universe ticker."""
    return load_news_signals(
        ticker=ticker, days=days, min_relevance=0.15, limit=limit, as_of=as_of
    )


def load_universe_dynamic(as_of: date | None = None) -> pd.DataFrame:
    """Load active auto-discovered IPO graduations and 3-market hotspots."""
    from arf.db import query_universe_dynamic

    try:
        return query_universe_dynamic(_open_conn(), as_of=as_of, active_only=True)
    except Exception:  # noqa: BLE001
        return pd.DataFrame()


def load_portfolio_mtm_history(
    portfolio_id: str | None = None,
    *,
    end_date: date | None = None,
) -> pd.DataFrame:
    """Load daily operational MTM history from DuckDB (empty DataFrame if absent)."""
    from arf.db import query_portfolio_mtm_history

    try:
        return query_portfolio_mtm_history(
            _open_conn(), portfolio_id=portfolio_id, end_date=end_date
        )
    except Exception:
        log.warning("Could not load portfolio_mtm_history for %s", portfolio_id, exc_info=True)
        return pd.DataFrame()


def load_news_stats(days: int = 14) -> dict[str, object]:
    """Load summary telemetry for news coverage across WSJ and NYT."""
    conn = _open_conn()
    cutoff = datetime.now(UTC) - timedelta(days=days)
    try:
        row = conn.execute(
            """
            SELECT
                count(*) as total_articles,
                count(CASE WHEN source = 'WSJ' THEN 1 END) as wsj_count,
                count(CASE WHEN source = 'NYT' THEN 1 END) as nyt_count,
                count(CASE WHEN sentiment_label = 'Bullish' THEN 1 END) as bullish_count,
                count(CASE WHEN sentiment_label = 'Bearish' THEN 1 END) as bearish_count,
                count(CASE WHEN sentiment_label = 'Neutral' THEN 1 END) as neutral_count,
                avg(sentiment_score) as avg_sentiment,
                max(published_at) as latest_published_at
            FROM news_signals
            WHERE published_at >= ?
            """,
            [cutoff],
        ).fetchone()
        if row and row[0] > 0:
            return {
                "total_articles": row[0],
                "wsj_count": row[1],
                "nyt_count": row[2],
                "bullish_count": row[3],
                "bearish_count": row[4],
                "neutral_count": row[5],
                "avg_sentiment": round(row[6] or 0.0, 2),
                "latest_published_at": row[7],
            }
    except Exception:
        pass
    return {
        "total_articles": 0,
        "wsj_count": 0,
        "nyt_count": 0,
        "bullish_count": 0,
        "bearish_count": 0,
        "neutral_count": 0,
        "avg_sentiment": 0.0,
        "latest_published_at": None,
    }


