"""Point-in-time customer CapEx to supplier consensus-revision study."""

from __future__ import annotations

import argparse
import json
import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Self

import duckdb
import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from arf.db import init_db


class CustomerCapExEvent(BaseModel):
    """A dated, sourced customer CapEx expectation change."""

    model_config = ConfigDict(extra="forbid")

    customer_ticker: str = Field(min_length=1)
    event_date: date
    capex_change_pct: float = Field(allow_inf_nan=False)
    source: str = Field(min_length=1)
    notes: str = ""

    @field_validator("notes", mode="before")
    @classmethod
    def normalize_notes(cls, value: object) -> str:
        return value if isinstance(value, str) else ""

    def normalized_ticker(self) -> str:
        return self.customer_ticker.strip().upper()


class LeadLagConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min_lag_days: int = Field(default=30, ge=1)
    max_lag_days: int = Field(default=60, ge=1)
    min_samples: int = Field(default=5, ge=2)
    min_revenue_share_pct: float = Field(default=0.0, ge=0.0, le=100.0)

    @model_validator(mode="after")
    def validate_lag_window(self) -> Self:
        if self.max_lag_days < self.min_lag_days:
            raise ValueError("max_lag_days must be greater than or equal to min_lag_days")
        return self


class LeadLagObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_ticker: str
    supplier_ticker: str
    event_date: date
    capex_change_pct: float
    supplier_eps_revision_pct: float
    revenue_share_pct: float
    institution_count: int
    baseline_as_of: date
    followup_as_of: date
    source: str


class LeadLagStudy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evaluation_as_of: date
    min_lag_days: int
    max_lag_days: int
    observation_count: int
    event_count: int
    customer_count: int
    supplier_count: int
    spearman_ic: float | None
    revenue_share_weighted_ic: float | None
    mean_supplier_eps_revision_pct: float | None
    observations: list[LeadLagObservation] = Field(default_factory=list)


def _date_series(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series, errors="coerce").dt.date


def _safe_float(value: Any) -> float | None:
    if value is None or pd.isna(value):
        return None
    try:
        converted = float(value)
    except (TypeError, ValueError):
        return None
    return converted if math.isfinite(converted) else None


def _weighted_pearson(x: pd.Series, y: pd.Series, weights: pd.Series) -> float | None:
    valid = pd.DataFrame({"x": x, "y": y, "weight": weights}).dropna()
    valid = valid[valid["weight"] > 0]
    if len(valid) < 2:
        return None
    weight = valid["weight"].to_numpy(dtype=float)
    left = valid["x"].to_numpy(dtype=float)
    right = valid["y"].to_numpy(dtype=float)
    mean_left = float(np.average(left, weights=weight))
    mean_right = float(np.average(right, weights=weight))
    covariance = float(np.average((left - mean_left) * (right - mean_right), weights=weight))
    variance_left = float(np.average((left - mean_left) ** 2, weights=weight))
    variance_right = float(np.average((right - mean_right) ** 2, weights=weight))
    denominator = math.sqrt(variance_left * variance_right)
    return covariance / denominator if denominator > 0 else None


def _spearman_ic(frame: pd.DataFrame, weighted: bool = False) -> float | None:
    if len(frame) < 2:
        return None
    x = frame["capex_change_pct"].rank(method="average")
    y = frame["supplier_eps_revision_pct"].rank(method="average")
    if x.nunique() < 2 or y.nunique() < 2:
        return None
    if weighted:
        weights = frame["revenue_share_pct"].astype(float)
        return _weighted_pearson(x, y, weights)
    result = x.corr(y, method="pearson")
    return float(result) if pd.notna(result) else None


def _institution_estimates(
    reports: pd.DataFrame,
    supplier: str,
    cutoff_start: date | None,
    cutoff_end: date,
) -> tuple[dict[str, float], date | None]:
    candidates = reports[
        (reports["ticker"] == supplier)
        & reports["as_of_date"].notna()
        & (reports["as_of_date"] <= cutoff_end)
    ]
    if cutoff_start is not None:
        candidates = candidates[candidates["as_of_date"] >= cutoff_start]
    if candidates.empty:
        return {}, None

    latest_by_institution = candidates.groupby("institution_key")["as_of_date"].max()
    estimates: dict[str, float] = {}
    dates: list[date] = []
    for institution, latest_date in latest_by_institution.items():
        rows = candidates[
            (candidates["institution_key"] == institution)
            & (candidates["as_of_date"] == latest_date)
        ]
        eps = pd.to_numeric(rows["eps_forecast"], errors="coerce").dropna()
        eps = eps[np.isfinite(eps)]
        if eps.empty:
            continue
        estimates[str(institution)] = float(eps.median())
        dates.append(latest_date)
    return estimates, max(dates) if dates else None


def _prepare_reports(research_reports: pd.DataFrame) -> pd.DataFrame:
    required = {"ticker", "as_of_date", "eps_forecast"}
    missing = required - set(research_reports.columns)
    if missing:
        raise ValueError(f"research_reports missing columns: {', '.join(sorted(missing))}")
    frame = research_reports.copy()
    frame["ticker"] = frame["ticker"].astype(str).str.strip().str.upper()
    frame["as_of_date"] = _date_series(frame["as_of_date"])
    if "institution" not in frame.columns:
        frame["institution"] = None
    if "source" not in frame.columns:
        frame["source"] = None
    frame["institution_key"] = (
        frame["institution"]
        .fillna(frame["source"])
        .fillna("__unknown__")
        .astype(str)
        .str.strip()
        .replace("", "__unknown__")
    )
    frame["eps_forecast"] = pd.to_numeric(frame["eps_forecast"], errors="coerce")
    return frame


def compute_lead_lag_study(
    capex_events: list[CustomerCapExEvent | dict[str, Any]] | pd.DataFrame,
    supply_chain_links: pd.DataFrame,
    research_reports: pd.DataFrame,
    evaluation_as_of: date,
    config: LeadLagConfig | None = None,
) -> LeadLagStudy:
    """Measure supplier EPS-estimate revisions 30–60 days after CapEx events.

    EPS estimates are compared for the same institution using the latest
    available point-in-time observation before the event and the latest
    observation inside the configured post-event window. Only observations
    available by ``evaluation_as_of`` are included.
    """

    study_config = config or LeadLagConfig()
    if isinstance(capex_events, pd.DataFrame):
        raw_events: list[CustomerCapExEvent | dict[str, Any]] = (
            capex_events.to_dict(orient="records")
        )
    else:
        raw_events = capex_events
    events = [
        event
        if isinstance(event, CustomerCapExEvent)
        else CustomerCapExEvent.model_validate(event)
        for event in raw_events
    ]

    required_links = {"supplier_ticker", "customer_ticker", "revenue_share_pct"}
    missing_links = required_links - set(supply_chain_links.columns)
    if missing_links:
        raise ValueError(f"supply_chain_links missing columns: {', '.join(sorted(missing_links))}")
    links = supply_chain_links.copy()
    links["supplier_ticker"] = links["supplier_ticker"].astype(str).str.strip().str.upper()
    links["customer_ticker"] = links["customer_ticker"].astype(str).str.strip().str.upper()
    links["revenue_share_pct"] = pd.to_numeric(
        links["revenue_share_pct"], errors="coerce"
    )
    links = links[
        links["revenue_share_pct"].between(study_config.min_revenue_share_pct, 100.0)
    ].sort_values(["customer_ticker", "supplier_ticker"], kind="stable")
    reports = _prepare_reports(research_reports)

    observations: list[LeadLagObservation] = []
    for event in sorted(
        events,
        key=lambda item: (
            item.event_date,
            item.normalized_ticker(),
            item.source,
            item.capex_change_pct,
        ),
    ):
        customer = event.normalized_ticker()
        event_date = event.event_date
        if event_date > evaluation_as_of:
            continue
        followup_start = event_date + timedelta(days=study_config.min_lag_days)
        followup_end = min(
            event_date + timedelta(days=study_config.max_lag_days),
            evaluation_as_of,
        )
        if followup_start > followup_end:
            continue

        event_links = links[links["customer_ticker"] == customer]
        for link in event_links.itertuples(index=False):
            supplier = str(link.supplier_ticker)
            revenue_share = _safe_float(link.revenue_share_pct)
            if revenue_share is None or revenue_share <= 0:
                continue
            baseline, baseline_date = _institution_estimates(
                reports,
                supplier,
                None,
                event_date - timedelta(days=1),
            )
            followup, followup_date = _institution_estimates(
                reports,
                supplier,
                followup_start,
                followup_end,
            )
            if baseline_date is None or followup_date is None:
                continue

            revisions = []
            for institution in set(baseline).intersection(followup):
                initial = baseline[institution]
                later = followup[institution]
                if initial <= 0:
                    continue
                revisions.append((later - initial) / abs(initial))
            if not revisions:
                continue
            observations.append(
                LeadLagObservation(
                    customer_ticker=customer,
                    supplier_ticker=supplier,
                    event_date=event_date,
                    capex_change_pct=event.capex_change_pct,
                    supplier_eps_revision_pct=float(np.median(revisions)),
                    revenue_share_pct=revenue_share,
                    institution_count=len(revisions),
                    baseline_as_of=baseline_date,
                    followup_as_of=followup_date,
                    source=event.source,
                )
            )

    observations.sort(
        key=lambda item: (item.event_date, item.customer_ticker, item.supplier_ticker)
    )
    observation_frame = pd.DataFrame(
        [observation.model_dump() for observation in observations]
    )
    eligible = len(observation_frame) >= study_config.min_samples
    return LeadLagStudy(
        evaluation_as_of=evaluation_as_of,
        min_lag_days=study_config.min_lag_days,
        max_lag_days=study_config.max_lag_days,
        observation_count=len(observations),
        event_count=len({
            (item.customer_ticker, item.event_date, item.source)
            for item in observations
        }),
        customer_count=len({item.customer_ticker for item in observations}),
        supplier_count=len({item.supplier_ticker for item in observations}),
        spearman_ic=_spearman_ic(observation_frame) if eligible else None,
        revenue_share_weighted_ic=(
            _spearman_ic(observation_frame, weighted=True) if eligible else None
        ),
        mean_supplier_eps_revision_pct=(
            float(observation_frame["supplier_eps_revision_pct"].mean())
            if observations
            else None
        ),
        observations=observations,
    )


def load_study_inputs(
    conn: duckdb.DuckDBPyConnection,
    evaluation_as_of: date,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load supply-chain mappings and point-in-time research estimates."""

    links = conn.execute(
        """
        SELECT supplier_ticker, customer_ticker, revenue_share_pct
        FROM supply_chain_links
        ORDER BY supplier_ticker, customer_ticker
        """
    ).fetchdf()
    reports = conn.execute(
        """
        SELECT ticker, as_of_date, institution, eps_forecast, source
        FROM research_reports
        WHERE as_of_date <= ?
        ORDER BY ticker, as_of_date, institution
        """,
        [evaluation_as_of],
    ).fetchdf()
    return links, reports


def write_study(study: LeadLagStudy, output_dir: Path) -> dict[str, str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = f"lead_lag_{study.evaluation_as_of.isoformat()}"
    json_path = output_dir / f"{stem}.json"
    csv_path = output_dir / f"{stem}_observations.csv"
    json_path.write_text(
        json.dumps(study.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    pd.DataFrame(
        [observation.model_dump(mode="python") for observation in study.observations],
        columns=list(LeadLagObservation.model_fields),
    ).to_csv(csv_path, index=False)
    return {"json": str(json_path), "observations": str(csv_path)}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Study customer CapEx changes vs. supplier EPS estimate revisions"
    )
    parser.add_argument("--events", type=Path, required=True, help="CSV with customer_ticker,event_date,capex_change_pct,source")
    parser.add_argument("--as-of", type=date.fromisoformat, required=True)
    parser.add_argument("--db", type=Path, default=Path("data/arf.db"))
    parser.add_argument("--output", type=Path, default=Path("reports/lead_lag"))
    parser.add_argument("--min-lag", type=int, default=30)
    parser.add_argument("--max-lag", type=int, default=60)
    parser.add_argument("--min-samples", type=int, default=5)
    args = parser.parse_args()

    events = pd.read_csv(args.events)
    conn = init_db(args.db)
    try:
        links, reports = load_study_inputs(conn, args.as_of)
        study = compute_lead_lag_study(
            events,
            links,
            reports,
            args.as_of,
            LeadLagConfig(
                min_lag_days=args.min_lag,
                max_lag_days=args.max_lag,
                min_samples=args.min_samples,
            ),
        )
        paths = write_study(study, args.output)
    finally:
        conn.close()
    print(
        f"observations={study.observation_count} spearman_ic={study.spearman_ic} "
        f"revenue_share_weighted_ic={study.revenue_share_weighted_ic}"
    )
    for name, path in paths.items():
        print(f"{name}: {path}")


if __name__ == "__main__":
    main()
