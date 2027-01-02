"""Deterministic financial and analytical tools callable by the ARF Agent."""
from __future__ import annotations

import contextlib
import logging
import re
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from arf.db import init_db

log = logging.getLogger(__name__)

_DISALLOWED_SQL_RE = re.compile(
    r"\b("
    r"DROP|DELETE|UPDATE|INSERT|ALTER|TRUNCATE|CREATE|REPLACE|"
    r"COPY|ATTACH|DETACH|INSTALL|LOAD|EXPORT|IMPORT|CALL|EXECUTE|PRAGMA|SET|"
    r"QUERY|QUERY_TABLE|DUCKDB_\w*|CURRENT_SETTING|GETENV|"
    r"READ_CSV\w*|READ_PARQUET\w*|READ_JSON\w*|READ_TEXT\w*|READ_NDJSON\w*|"
    r"READ_BLOB\w*|READ_XLSX\w*|PARQUET_SCAN\w*|CSV_SCAN\w*|JSON_SCAN\w*|"
    r"SQLITE_\w*|POSTGRES_\w*|MYSQL_\w*|GLOB|HTTPFS|HTTP_GET|HTTP_POST"
    r")\b",
    re.IGNORECASE,
)


def _connect_db_with_mode(
    db_path: Path = Path("data/arf.db"),
) -> tuple[duckdb.DuckDBPyConnection, bool]:
    """Return ``(conn, is_exclusive_readonly)`` for DuckDB query tools.

    Prefers ``read_only=True`` so untrusted agent queries cannot mutate DuckDB.
    Falls back to a compatible same-process connection only when the process
    already holds an open read-write connection to the same file (e.g. Streamlit's
    cached connection in webapp/data.py), avoiding DuckDB's configuration-mismatch
    exception.

    When an existing standalone database is missing required snapshot columns,
    closes the read-only handle and migrates via ``init_db()`` (re-opening
    read-only afterward), raising the active-writer error only if opening
    read-write fails due to a lock.
    """
    read_only = True
    try:
        conn = duckdb.connect(str(db_path), read_only=True)
    except duckdb.ConnectionException:
        conn = duckdb.connect(str(db_path), read_only=False)
        read_only = False
    except duckdb.IOException:
        if not db_path.exists():
            db_path.parent.mkdir(parents=True, exist_ok=True)
            return init_db(db_path), False
        raise

    needs_migration = False
    migration_cause: Exception | None = None
    try:
        conn.execute("SELECT 1 FROM snapshots LIMIT 0")
        snapshot_columns = {row[0] for row in conn.execute("DESCRIBE snapshots").fetchall()}
        required_columns = {
            "cohort",
            "operating_income",
            "total_debt",
            "total_cash",
            "ebitda",
            "interest_expense",
            "net_debt_to_ebitda",
            "interest_coverage",
            "solvency_stress_flag",
            "financial_currency",
            "financial_fx_usd",
        }
        if not required_columns.issubset(snapshot_columns):
            needs_migration = True
    except duckdb.CatalogException as exc:
        needs_migration = True
        migration_cause = exc

    if needs_migration:
        conn.close()
        if read_only:
            try:
                rw_probe = duckdb.connect(str(db_path), read_only=False)
                rw_probe.close()
            except (duckdb.IOException, duckdb.ConnectionException) as lock_exc:
                raise RuntimeError(
                    f"DuckDB schema at {db_path} requires migration, but the database "
                    "was opened read-only; retry after the active writer releases its lock."
                ) from (migration_cause or lock_exc)
        migrated = init_db(db_path)
        if read_only:
            migrated.close()
            try:
                return duckdb.connect(str(db_path), read_only=True), True
            except duckdb.ConnectionException:
                return duckdb.connect(str(db_path), read_only=False), False
        return migrated, False

    return conn, read_only


def _connect_db(db_path: Path = Path("data/arf.db")) -> duckdb.DuckDBPyConnection:
    """Return a read-only connection to DuckDB for query tools."""
    conn, _ = _connect_db_with_mode(db_path)
    return conn


def get_stock_quant_profile(
    ticker: str,
    as_of: date,
    db_path: Path = Path("data/arf.db"),
) -> dict[str, Any] | None:
    """Retrieve complete fundamental, valuation stretch, and technical metrics for a stock.
    
    Joins snapshots and technical_metrics in DuckDB for the given as_of date.
    """
    conn = _connect_db(db_path)
    try:
        query = """
        SELECT 
            s.ticker, s.name, s.leg, s.layer, s.as_of_date,
            s.price, s.market_cap_usd, s.arf, s.decile,
            s.e_score, s.v_score, s.froth_flag, s.solvency_stress_flag,
            s.roe, s.forward_pe, s.ps_ratio, s.gross_margin,
            s.revenue_yoy_growth, s.implied_growth, s.implied_growth_gap,
            t.technical_score, t.chip_profit_ratio, t.chip_avg_cost,
            t.ma_bullish_alignment AS ma_bullish, t.rsi
        FROM snapshots s
        LEFT JOIN technical_metrics t 
            ON s.ticker = t.ticker AND s.as_of_date = t.as_of_date
        WHERE s.ticker = ? AND s.as_of_date = ?
        """
        df = conn.execute(query, [ticker, as_of]).fetchdf()
        if df.empty:
            # Fallback: check most recent snapshot if exact as_of date is missing
            fallback_query = """
            SELECT 
                s.ticker, s.name, s.leg, s.layer, s.as_of_date,
                s.price, s.market_cap_usd, s.arf, s.decile,
                s.e_score, s.v_score, s.froth_flag, s.solvency_stress_flag,
                s.roe, s.forward_pe, s.ps_ratio, s.gross_margin,
                s.revenue_yoy_growth, s.implied_growth, s.implied_growth_gap,
                t.technical_score, t.chip_profit_ratio, t.chip_avg_cost,
                t.ma_bullish_alignment AS ma_bullish, t.rsi
            FROM snapshots s
            LEFT JOIN technical_metrics t 
                ON s.ticker = t.ticker AND s.as_of_date = t.as_of_date
            WHERE s.ticker = ?
            ORDER BY s.as_of_date DESC LIMIT 1
            """
            df = conn.execute(fallback_query, [ticker]).fetchdf()
            if df.empty:
                return None

        row = df.iloc[0].to_dict()
        # Clean NaNs to None and dates to strings
        for k, v in row.items():
            if pd.isna(v):
                row[k] = None
        if "as_of_date" in row and row["as_of_date"] is not None:
            row["as_of_date"] = str(row["as_of_date"])[:10]
        return row
    finally:
        conn.close()


def query_quant_database(
    sql_query: str,
    db_path: Path = Path("data/arf.db"),
    max_rows: int = 50,
) -> list[dict[str, Any]]:
    """Execute a safe, read-only SQL query against DuckDB and return rows as dicts."""
    raw_sql = (sql_query or "").strip()
    if not raw_sql:
        raise ValueError("Only SELECT queries are permitted.")

    masked_raw = re.sub(r"'(?:[^']|'')*'", "''", raw_sql)
    if "--" in masked_raw or "/*" in masked_raw or "*/" in masked_raw:
        raise ValueError("SQL comments are not permitted in query_quant_database.")

    clean_sql = raw_sql.rstrip(";").strip()
    masked_sql = masked_raw.rstrip(";").strip()
    if not re.match(r"^(SELECT|WITH)\b", masked_sql, re.IGNORECASE):
        raise ValueError("Only SELECT queries are permitted.")

    bad_match = _DISALLOWED_SQL_RE.search(masked_sql)
    if bad_match:
        raise ValueError(
            f"Disallowed DDL/DML keyword or external function in query: {bad_match.group(0).upper()}"
        )

    if ";" in masked_sql:
        raise ValueError("Multiple SQL statements are not permitted.")

    if re.search(r"\b(?:FROM|JOIN)\s+'", raw_sql, re.IGNORECASE):
        raise ValueError("Direct file-path table literals are not permitted.")

    conn, is_exclusive_readonly = _connect_db_with_mode(db_path)
    try:
        # `enable_external_access` is instance-global in DuckDB: only set it on
        # an exclusively-owned read-only connection so we never break ATTACH or
        # file operations on a shared same-process read-write connection.
        if is_exclusive_readonly:
            with contextlib.suppress(Exception):
                conn.execute("SET enable_external_access = false")
        df = conn.execute(clean_sql).fetchdf()
        if max_rows and len(df) > max_rows:
            df = df.head(max_rows)
        return df.where(pd.notna(df), None).to_dict(orient="records")
    finally:
        conn.close()


def search_value_chain_layer(
    layer: str,
    leg: str | None = None,
    db_path: Path = Path("data/arf.db"),
) -> list[dict[str, Any]]:
    """Retrieve companies belonging to a specific AI value-chain layer (L1..L5)."""
    conn = _connect_db(db_path)
    try:
        clauses = ["layer = ?"]
        params: list[Any] = [layer.upper()]
        if leg:
            clauses.append("leg = ?")
            params.append(leg.upper())

        query = f"""
        SELECT ticker, name, leg, layer, arf, decile, e_score, v_score, roe, ps_ratio, market_cap_usd
        FROM snapshots
        WHERE {' AND '.join(clauses)}
          AND as_of_date = (SELECT MAX(as_of_date) FROM snapshots)
        ORDER BY arf DESC
        """
        df = conn.execute(query, params).fetchdf()
        return df.where(pd.notna(df), None).to_dict(orient="records")
    finally:
        conn.close()


def fetch_external_candidate(
    ticker: str,
    leg: str = "US",
    as_of: date | None = None,
) -> dict[str, Any] | None:
    """Fetch external fundamental data for a newly discovered ticker outside the core universe."""
    target_date = as_of or date.today()
    from arf.config import UniverseEntry
    entry = UniverseEntry(
        ticker=ticker,
        name=ticker,
        leg=leg,
        layer="L3",
        pure_play_pct=50.0,
        primary_exchange="",
        policy_premium=False,
    )
    try:
        if leg.upper() == "US":
            from arf.fetchers.us import fetch_us
            sd = fetch_us(entry, target_date)
        else:
            from arf.fetchers.china import fetch_china
            sd = fetch_china(entry, target_date)

        return {
            "ticker": sd.ticker,
            "name": sd.name,
            "leg": sd.leg,
            "price": sd.price,
            "market_cap_usd": sd.market_cap_usd,
            "revenue_ttm": sd.revenue_ttm,
            "revenue_yoy_growth": sd.revenue_yoy_growth,
            "gross_margin": sd.gross_margin,
            "roe": sd.roe,
            "forward_pe": sd.forward_pe,
            "ps_ratio": sd.ps_ratio,
        }
    except Exception as exc:
        log.warning("External fetch failed for candidate %s: %s", ticker, exc)
        return None
