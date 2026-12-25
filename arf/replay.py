"""Point-in-time replay and forward-performance audit for ARF snapshots."""

from __future__ import annotations

import argparse
import bisect
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Literal

import duckdb
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, field_validator

from arf.db import init_db

SCORING_LEGS = {"US", "China"}


class ReplayConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    horizons_days: tuple[int, ...] = (30, 90, 365)
    min_common_tickers: int = Field(default=10, ge=2)
    core_only: bool = True
    strict_point_in_time: bool = False

    @field_validator("horizons_days")
    @classmethod
    def _validate_horizons(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if not value:
            raise ValueError("horizons_days must contain at least one positive horizon")
        if any(h < 1 for h in value):
            raise ValueError("horizons_days values must all be >= 1")
        return tuple(sorted(set(value)))


class FactorStabilityRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    leg: str
    cohort: str
    factor: str
    from_date: date
    to_date: date
    common_ticker_count: int
    rank_correlation: float | None


class ForwardPerformanceRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    leg: str
    cohort: str
    horizon_days: int
    snapshot_date: date
    factor: str
    sample_count: int
    information_coefficient: float | None
    mean_realized_return: float | None


class ReplayAudit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    as_of_date: date
    first_snapshot_date: date | None
    latest_snapshot_date: date | None
    snapshot_count: int
    revision_runs_checked: int
    snapshot_rows_checked: int
    stability: list[FactorStabilityRow] = Field(default_factory=list)
    forward_performance: list[ForwardPerformanceRow] = Field(default_factory=list)


def resolve_replay_end(
    conn: duckdb.DuckDBPyConnection,
    as_of: date | None = None,
) -> date:
    if as_of is not None:
        end = as_of
    else:
        price_row = conn.execute(
            "SELECT MAX(date) FROM daily_prices"
        ).fetchone()
        end = price_row[0] if price_row is not None and price_row[0] is not None else date.today()

    snapshot_row = conn.execute(
        "SELECT COUNT(*), MIN(as_of_date), MAX(as_of_date) FROM snapshots"
    ).fetchone()
    if snapshot_row is None or snapshot_row[0] == 0:
        raise ValueError("Snapshots table is empty")
    earliest = snapshot_row[1]
    if end < earliest:
        raise ValueError(
            f"No snapshots are available at or before requested cutoff {end.isoformat()}; "
            f"earliest snapshot date is {earliest.isoformat()}"
        )
    return end


def point_in_time_snapshot(
    conn: duckdb.DuckDBPyConnection,
    as_of: date,
    visibility_as_of: date | None = None,
) -> pd.DataFrame:
    """Return the latest complete snapshot visible by the replay cutoff.

    A rerun only suppresses revisions published after ``visibility_as_of`` (or
    ``as_of`` when omitted). Revisions without a fetched timestamp are legacy
    rows and remain visible.
    """

    cutoff = visibility_as_of if visibility_as_of is not None else as_of
    target = as_of
    if visibility_as_of is None:
        target_row = conn.execute(
            """
            SELECT MAX(as_of_date)
            FROM snapshot_revisions
            WHERE as_of_date <= ?
              AND (fetched_at IS NULL OR CAST(fetched_at AS DATE) <= ?)
            """,
            [cutoff, cutoff],
        ).fetchone()
        if target_row is None or target_row[0] is None:
            return conn.execute(
                "SELECT * FROM snapshot_revisions WHERE FALSE"
            ).fetchdf()
        target = target_row[0]
    return conn.execute(
        """
        WITH visible AS (
            SELECT *
            FROM snapshot_revisions
            WHERE as_of_date <= ?
              AND (fetched_at IS NULL OR CAST(fetched_at AS DATE) <= ?)
        ),
        whole_runs AS (
            SELECT r.*
            FROM visible r
            JOIN (
                SELECT as_of_date, MAX(revision) AS revision
                FROM visible
                GROUP BY as_of_date
            ) latest
              ON r.as_of_date = latest.as_of_date
             AND r.revision = latest.revision
        )
        SELECT *
        FROM whole_runs
        WHERE as_of_date = ?
        """,
        [cutoff, cutoff, target],
    ).fetchdf()


def point_in_time_snapshot_dates(
    conn: duckdb.DuckDBPyConnection,
    end: date,
    *,
    strict_point_in_time: bool = False,
) -> list[date]:
    """Return dates for complete whole-run revisions visible under the active PIT rule."""

    if strict_point_in_time:
        rows = conn.execute(
            """
            WITH visible AS (
                SELECT as_of_date, revision
                FROM snapshot_revisions
                WHERE as_of_date <= ?
                  AND (fetched_at IS NULL OR CAST(fetched_at AS DATE) <= as_of_date)
            ),
            runs AS (
                SELECT as_of_date, MAX(revision) AS revision
                FROM visible
                GROUP BY as_of_date
            )
            SELECT as_of_date
            FROM runs
            ORDER BY as_of_date
            """,
            [end],
        ).fetchall()
    else:
        rows = conn.execute(
            """
            WITH visible AS (
                SELECT as_of_date, revision
                FROM snapshot_revisions
                WHERE as_of_date <= ?
                  AND (fetched_at IS NULL OR CAST(fetched_at AS DATE) <= ?)
            ),
            runs AS (
                SELECT as_of_date, MAX(revision) AS revision
                FROM visible
                GROUP BY as_of_date
            )
            SELECT as_of_date
            FROM runs
            ORDER BY as_of_date
            """,
            [end, end],
        ).fetchall()
    return [row[0] for row in rows]


def _rank_correlation(
    left: pd.Series,
    right: pd.Series,
    min_count: int,
) -> float | None:
    pair = pd.concat([left, right], axis=1).dropna()
    if len(pair) < min_count:
        return None
    if pair.iloc[:, 0].nunique() < 2 or pair.iloc[:, 1].nunique() < 2:
        return None
    result = pair.iloc[:, 0].corr(pair.iloc[:, 1], method="spearman")
    return float(result) if pd.notna(result) else None


def _comparable_cohorts(frame: pd.DataFrame, config: ReplayConfig) -> pd.DataFrame:
    comparable = frame.copy()
    if "leg" not in comparable:
        comparable["leg"] = "unknown"
    else:
        comparable["leg"] = comparable["leg"].fillna("unknown").astype(str)
    comparable = comparable[comparable["leg"].isin(SCORING_LEGS)]
    if "cohort" not in comparable:
        comparable["cohort"] = "core"
    else:
        comparable["cohort"] = comparable["cohort"].fillna("core").astype(str)
    if config.core_only:
        comparable = comparable[comparable["cohort"] == "core"]
    return comparable


def _load_visible_snapshot_frames(
    conn: duckdb.DuckDBPyConnection,
    end: date,
    config: ReplayConfig,
) -> list[tuple[date, pd.DataFrame]]:
    """Preload each visible snapshot once in chronological order."""
    frames: list[tuple[date, pd.DataFrame]] = []
    for snapshot_date in point_in_time_snapshot_dates(
        conn, end, strict_point_in_time=config.strict_point_in_time
    ):
        visibility_cutoff = snapshot_date if config.strict_point_in_time else end
        frame = point_in_time_snapshot(conn, snapshot_date, visibility_cutoff)
        if frame.empty:
            continue
        frame = _comparable_cohorts(frame, config)
        if frame.empty:
            continue
        frames.append((snapshot_date, frame))
    return frames


def _preload_price_index(
    conn: duckdb.DuckDBPyConnection,
    end: date,
) -> dict[str, tuple[list[date], list[float]]]:
    """Load positive closing prices up to ``end`` once for O(log N) lookup."""
    df = conn.execute(
        """
        SELECT ticker, date, close
        FROM daily_prices
        WHERE date <= ?
          AND close IS NOT NULL
          AND close > 0
        ORDER BY ticker, date
        """,
        [end],
    ).fetchdf()
    if df.empty:
        return {}

    index: dict[str, tuple[list[date], list[float]]] = {}
    for ticker, group in df.groupby("ticker", sort=False):
        raw_dates = pd.to_datetime(group["date"]).dt.date.tolist()
        closes = [float(val) for val in group["close"].tolist()]
        index[str(ticker)] = (raw_dates, closes)
    return index


def _price_on_or_before(
    series: tuple[list[date], list[float]] | None,
    cutoff: date,
) -> float | None:
    if series is None:
        return None
    dates, closes = series
    pos = bisect.bisect_right(dates, cutoff) - 1
    return closes[pos] if pos >= 0 else None


def _price_on_or_after(
    series: tuple[list[date], list[float]] | None,
    start: date,
    end: date,
) -> float | None:
    if series is None:
        return None
    dates, closes = series
    pos = bisect.bisect_left(dates, start)
    if pos < len(dates) and dates[pos] <= end:
        return closes[pos]
    return None


def compute_factor_stability(
    conn: duckdb.DuckDBPyConnection,
    end: date,
    config: ReplayConfig,
    factors: tuple[str, ...] = ("arf", "e_score", "v_score", "implied_growth_gap"),
    *,
    _frames: list[tuple[date, pd.DataFrame]] | None = None,
) -> list[FactorStabilityRow]:
    """Measure rank stability between consecutive point-in-time snapshots."""

    frames = _frames if _frames is not None else _load_visible_snapshot_frames(conn, end, config)
    rows: list[FactorStabilityRow] = []
    previous: tuple[date, pd.DataFrame] | None = None
    for snapshot_date, frame in frames:
        if previous is not None:
            previous_date, previous_frame = previous
            previous_groups = {
                (str(leg), str(cohort)): group.set_index("ticker")
                for (leg, cohort), group in previous_frame.groupby(
                    ["leg", "cohort"], dropna=False, sort=True
                )
            }
            current_groups = {
                (str(leg), str(cohort)): group.set_index("ticker")
                for (leg, cohort), group in frame.groupby(
                    ["leg", "cohort"], dropna=False, sort=True
                )
            }
            for group_key in sorted(previous_groups.keys() & current_groups.keys()):
                leg, cohort = group_key
                left = previous_groups[group_key]
                right = current_groups[group_key]
                common = set(left.index).intersection(right.index)
                if len(common) < config.min_common_tickers:
                    continue
                common_tickers = sorted(common)
                for factor in factors:
                    if factor not in left.columns or factor not in right.columns:
                        continue
                    correlation = _rank_correlation(
                        left.loc[common_tickers, factor],
                        right.loc[common_tickers, factor],
                        config.min_common_tickers,
                    )
                    rows.append(
                        FactorStabilityRow(
                            leg=leg,
                            cohort=cohort,
                            factor=factor,
                            from_date=previous_date,
                            to_date=snapshot_date,
                            common_ticker_count=len(common),
                            rank_correlation=correlation,
                        )
                    )
        previous = (snapshot_date, frame)
    return rows


def compute_forward_performance(
    conn: duckdb.DuckDBPyConnection,
    end: date,
    config: ReplayConfig,
    factors: tuple[str, ...] = ("arf", "e_score", "v_score"),
    *,
    _frames: list[tuple[date, pd.DataFrame]] | None = None,
) -> list[ForwardPerformanceRow]:
    """Compute rank IC and realized returns at each horizon.

    Uses the last close on/before the snapshot date as the start price and the
    first close on/after the target date as the realized price, preventing
    future information in point-in-time scoring. Tickers without a close on or
    before the snapshot date are excluded.
    """

    frames = _frames if _frames is not None else _load_visible_snapshot_frames(conn, end, config)
    if not frames:
        return []
    price_index = _preload_price_index(conn, end)
    rows: list[ForwardPerformanceRow] = []

    for snapshot_date, frame in frames:
        tickers = frame["ticker"].dropna().astype(str).unique().tolist()
        start_prices = {
            ticker: _price_on_or_before(price_index.get(ticker), snapshot_date)
            for ticker in tickers
        }

        for horizon in config.horizons_days:
            target = snapshot_date + timedelta(days=horizon)
            if target > end:
                continue
            realized: dict[str, float] = {}
            for ticker in tickers:
                start = start_prices[ticker]
                if start is None:
                    continue
                finish = _price_on_or_after(price_index.get(ticker), target, end)
                if finish is not None:
                    realized[ticker] = (finish / start) - 1.0

            if len(realized) < config.min_common_tickers:
                continue
            market = pd.DataFrame(
                {"realized_return": realized}
            ).rename_axis("ticker")
            for (leg, cohort), group in frame.groupby(
                ["leg", "cohort"], dropna=False, sort=True
            ):
                factor_data = group.set_index("ticker")
                for factor in factors:
                    if factor not in factor_data.columns:
                        continue
                    merged = factor_data[[factor]].join(market, how="inner").dropna()
                    if len(merged) < config.min_common_tickers:
                        continue
                    if (
                        merged[factor].nunique() < 2
                        or merged["realized_return"].nunique() < 2
                    ):
                        ic = None
                    else:
                        ic_value = merged[factor].corr(
                            merged["realized_return"],
                            method="spearman",
                        )
                        ic = float(ic_value) if pd.notna(ic_value) else None
                    rows.append(
                        ForwardPerformanceRow(
                            leg=str(leg),
                            cohort=str(cohort),
                            horizon_days=horizon,
                            snapshot_date=snapshot_date,
                            factor=factor,
                            sample_count=len(merged),
                            information_coefficient=ic,
                            mean_realized_return=(
                                float(merged["realized_return"].mean())
                                if not merged.empty
                                else None
                            ),
                        )
                    )
    return rows


def run_replay_audit(
    conn: duckdb.DuckDBPyConnection,
    as_of: date | None = None,
    config: ReplayConfig | None = None,
) -> ReplayAudit:
    """Run a point-in-time replay audit with no lookahead."""

    replay_config = config or ReplayConfig()
    end = resolve_replay_end(conn, as_of)
    dates = point_in_time_snapshot_dates(
        conn, end, strict_point_in_time=replay_config.strict_point_in_time
    )
    if replay_config.strict_point_in_time:
        revision_counts = conn.execute(
            """
            SELECT COUNT(DISTINCT (as_of_date, revision)), COUNT(*)
            FROM snapshot_revisions
            WHERE as_of_date <= ?
              AND (fetched_at IS NULL OR CAST(fetched_at AS DATE) <= as_of_date)
            """,
            [end],
        ).fetchone()
    else:
        revision_counts = conn.execute(
            """
            SELECT COUNT(DISTINCT (as_of_date, revision)), COUNT(*)
            FROM snapshot_revisions
            WHERE as_of_date <= ?
              AND (fetched_at IS NULL OR CAST(fetched_at AS DATE) <= ?)
            """,
            [end, end],
        ).fetchone()

    frames = _load_visible_snapshot_frames(conn, end, replay_config)
    return ReplayAudit(
        as_of_date=end,
        first_snapshot_date=dates[0] if dates else None,
        latest_snapshot_date=dates[-1] if dates else None,
        snapshot_count=len(dates),
        revision_runs_checked=int(revision_counts[0]),
        snapshot_rows_checked=int(revision_counts[1]),
        stability=compute_factor_stability(conn, end, replay_config, _frames=frames),
        forward_performance=compute_forward_performance(conn, end, replay_config, _frames=frames),
    )


def write_replay_audit(
    audit: ReplayAudit,
    output_dir: Path,
) -> dict[Literal["json", "stability", "forward"], str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = f"replay_audit_{audit.as_of_date.isoformat()}"

    json_path = output_dir / f"{stem}.json"
    json_path.write_text(
        json.dumps(audit.model_dump(mode="json"), indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )

    stability = pd.DataFrame(
        [row.model_dump(mode="python") for row in audit.stability],
        columns=FactorStabilityRow.model_fields,
    )
    stability_path = output_dir / f"{stem}_stability.csv"
    stability.to_csv(stability_path, index=False)

    forward = pd.DataFrame(
        [row.model_dump(mode="python") for row in audit.forward_performance],
        columns=ForwardPerformanceRow.model_fields,
    )
    forward_path = output_dir / f"{stem}_forward.csv"
    forward.to_csv(forward_path, index=False)

    return {
        "json": str(json_path),
        "stability": str(stability_path),
        "forward": str(forward_path),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Audit ARF factor stability and forward performance"
    )
    parser.add_argument("--as-of", type=date.fromisoformat)
    parser.add_argument("--db", type=Path, default=Path("data/arf.db"))
    parser.add_argument("--output", type=Path, default=Path("reports/replay"))
    parser.add_argument("--horizons", nargs="+", type=int, default=[30, 90, 365])
    parser.add_argument("--min-common", type=int, default=10)
    parser.add_argument(
        "--strict-pit",
        action="store_true",
        help=(
            "Exclude snapshot revisions published after each snapshot_date "
            "(prevents restatement lookahead)"
        ),
    )
    args = parser.parse_args()

    conn = init_db(args.db)
    try:
        audit = run_replay_audit(
            conn,
            args.as_of,
            ReplayConfig(
                horizons_days=tuple(args.horizons),
                min_common_tickers=args.min_common,
                strict_point_in_time=args.strict_pit,
            ),
        )
        paths = write_replay_audit(audit, args.output)
    finally:
        conn.close()

    for kind, path in paths.items():
        print(f"{kind}: {path}")


if __name__ == "__main__":
    main()
