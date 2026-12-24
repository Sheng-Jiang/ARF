from datetime import date

import pandas as pd
import pytest
from pydantic import ValidationError

from arf.strategy.lead_lag import (
    CustomerCapExEvent,
    LeadLagConfig,
    compute_lead_lag_study,
    write_study,
)


@pytest.fixture
def study_inputs():
    customers = ["MSFT", "META", "GOOGL", "AMZN", "ORCL"]
    suppliers = ["SUP1", "SUP2", "SUP3", "SUP4", "SUP5"]
    changes = [0.05, 0.10, 0.15, 0.20, 0.25]
    events = [
        {
            "customer_ticker": customer,
            "event_date": "2026-01-01",
            "capex_change_pct": change,
            "source": f"filing-{customer}",
        }
        for customer, change in zip(customers, changes, strict=True)
    ]
    links = pd.DataFrame([
        {
            "customer_ticker": customer,
            "supplier_ticker": supplier,
            "revenue_share_pct": 10.0 + index * 5,
        }
        for index, (customer, supplier) in enumerate(
            zip(customers, suppliers, strict=True)
        )
    ])
    reports = []
    for index, supplier in enumerate(suppliers):
        reports.extend([
            {
                "ticker": supplier,
                "as_of_date": "2025-12-20",
                "institution": "Broker A",
                "eps_forecast": 100.0,
            },
            {
                "ticker": supplier,
                "as_of_date": "2025-12-20",
                "institution": "Broker B",
                "eps_forecast": 100.0,
            },
            {
                "ticker": supplier,
                "as_of_date": "2026-02-15",
                "institution": "Broker A",
                "eps_forecast": 100.0 * (1 + changes[index]),
            },
            {
                "ticker": supplier,
                "as_of_date": "2026-02-15",
                "institution": "Broker B",
                "eps_forecast": 100.0 * (1 + changes[index]),
            },
        ])
    return events, links, pd.DataFrame(reports)


def test_lead_lag_study_calculates_weighted_and_unweighted_rank_ic(study_inputs):
    events, links, reports = study_inputs
    result = compute_lead_lag_study(
        events,
        links,
        reports,
        date(2026, 3, 1),
        LeadLagConfig(min_samples=5),
    )

    assert result.observation_count == 5
    assert result.event_count == 5
    assert result.customer_count == 5
    assert result.supplier_count == 5
    assert result.spearman_ic == pytest.approx(1.0)
    assert result.revenue_share_weighted_ic == pytest.approx(1.0)
    assert all(row.institution_count == 2 for row in result.observations)
    assert all(row.baseline_as_of == date(2025, 12, 20) for row in result.observations)
    assert all(row.followup_as_of == date(2026, 2, 15) for row in result.observations)


def test_lead_lag_observation_order_is_deterministic(study_inputs):
    events, links, reports = study_inputs
    expected = compute_lead_lag_study(
        events,
        links,
        reports,
        date(2026, 3, 1),
        LeadLagConfig(min_samples=5),
    )
    actual = compute_lead_lag_study(
        list(reversed(events)),
        links.sample(frac=1, random_state=7),
        reports.sample(frac=1, random_state=11),
        date(2026, 3, 1),
        LeadLagConfig(min_samples=5),
    )

    assert actual.model_dump() == expected.model_dump()


def test_lead_lag_study_censors_future_data_and_requires_minimum_sample(study_inputs):
    events, links, reports = study_inputs
    reports.loc[
        (reports["ticker"] == "SUP5")
        & (reports["as_of_date"] == "2026-02-15"),
        "as_of_date",
    ] = "2026-03-15"

    result = compute_lead_lag_study(
        events,
        links,
        reports,
        date(2026, 3, 1),
        LeadLagConfig(min_samples=5),
    )

    assert result.observation_count == 4
    assert result.spearman_ic is None
    assert result.revenue_share_weighted_ic is None


def test_lead_lag_baseline_excludes_same_day_estimates(study_inputs):
    events, links, reports = study_inputs
    reports.loc[
        (reports["ticker"] == "SUP1")
        & (reports["as_of_date"] == "2025-12-20"),
        "as_of_date",
    ] = "2026-01-01"

    result = compute_lead_lag_study(
        events,
        links,
        reports,
        date(2026, 3, 1),
        LeadLagConfig(min_samples=2),
    )

    assert all(row.supplier_ticker != "SUP1" for row in result.observations)


def test_lead_lag_matches_estimates_by_institution_and_skips_negative_base(
    study_inputs,
):
    events, links, reports = study_inputs
    reports.loc[
        (reports["ticker"] == "SUP1")
        & (reports["institution"] == "Broker B")
        & (reports["as_of_date"] == "2025-12-20"),
        "eps_forecast",
    ] = -10.0
    reports.loc[
        (reports["ticker"] == "SUP1")
        & (reports["institution"] == "Broker A")
        & (reports["as_of_date"] == "2026-02-15"),
        "institution",
    ] = "Different Broker"

    result = compute_lead_lag_study(
        events,
        links,
        reports,
        date(2026, 3, 1),
        LeadLagConfig(min_samples=2),
    )

    assert all(row.supplier_ticker != "SUP1" for row in result.observations)


def test_customer_event_and_lag_window_are_strictly_validated():
    with pytest.raises(ValidationError):
        CustomerCapExEvent(
            customer_ticker="MSFT",
            event_date=date(2026, 1, 1),
            capex_change_pct=float("nan"),
            source="filing",
        )
    with pytest.raises(ValidationError, match="max_lag_days"):
        LeadLagConfig(min_lag_days=60, max_lag_days=30)


def test_lead_lag_blank_notes_and_empty_csv_are_safe(tmp_path):
    event_frame = pd.DataFrame([{
        "customer_ticker": "MSFT",
        "event_date": "2026-01-01",
        "capex_change_pct": 0.15,
        "source": "filing-msft",
        "notes": pd.NA,
    }])

    study = compute_lead_lag_study(
        event_frame,
        pd.DataFrame(columns=["supplier_ticker", "customer_ticker", "revenue_share_pct"]),
        pd.DataFrame(columns=["ticker", "as_of_date", "institution", "eps_forecast"]),
        date(2026, 3, 1),
    )
    paths = write_study(study, tmp_path)

    observations = pd.read_csv(paths["observations"])
    assert observations.empty
    assert "customer_ticker" in observations.columns
