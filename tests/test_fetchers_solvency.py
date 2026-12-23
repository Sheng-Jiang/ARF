"""Unit tests for the S-Flag balance-sheet input extraction."""
from datetime import date

import pandas as pd

from arf.fetchers.base import StockData
from arf.fetchers.us import populate_solvency_inputs


class _FakeTicker:
    def __init__(self, income: pd.DataFrame | None = None):
        self._income = income

    @property
    def income_stmt(self) -> pd.DataFrame | None:
        return self._income


def _income_stmt() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "2025-12-31": [-4e9, 1e9],
            "2024-12-31": [-3e9, 0.5e9],
        },
        index=["Interest Expense", "Operating Income"],
    )


def test_populate_solvency_inputs_extracts_info_and_income_statement():
    sd = StockData(ticker="CRWV", as_of_date=date(2026, 9, 13))
    info = {
        "operatingIncome": None,
        "totalDebt": 40e9,
        "totalCash": 2e9,
        "ebitda": 5e9,
    }

    populate_solvency_inputs(sd, info, _FakeTicker(_income_stmt()), "CRWV")

    assert sd.total_debt == 40e9
    assert sd.total_cash == 2e9
    assert sd.ebitda == 5e9
    assert sd.interest_expense == 4e9          # abs() of the negative line
    assert sd.operating_income == 1e9          # fallback to the income statement


def test_populate_solvency_inputs_does_not_fall_back_to_operating_cashflow():
    """CFO includes D&A and ignores cash interest, so using it as operating
    income would overstate interest coverage; leave it None instead."""
    sd = StockData(ticker="X", as_of_date=date(2026, 9, 13))
    info = {
        "operatingIncome": None,
        "operatingCashflow": 8e9,
        "totalDebt": 10e9,
        "totalCash": 1e9,
        "ebitda": 5e9,
    }

    populate_solvency_inputs(sd, info, _FakeTicker(pd.DataFrame()), "X")

    assert sd.operating_income is None
    assert sd.total_debt == 10e9
