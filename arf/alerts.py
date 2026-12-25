"""Deterministic weekly delta engine and Monday SFO briefing renderer."""

from __future__ import annotations

import argparse
import math
import statistics
from datetime import date
from pathlib import Path
from typing import Any, Literal

import duckdb
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field


class FlagTransition(BaseModel):
    """Single ticker entering or exiting a deterministic risk flag."""

    model_config = ConfigDict(extra="forbid")

    ticker: str
    name: str | None = None
    leg: str
    cohort: str = "core"
    layer: str | None = None
    arf_prev: float | None = Field(default=None, allow_inf_nan=False)
    arf_curr: float | None = Field(default=None, allow_inf_nan=False)
    decile_prev: int | None = None
    decile_curr: int | None = None
    net_debt_to_ebitda: float | None = Field(default=None, allow_inf_nan=False)
    interest_coverage: float | None = Field(default=None, allow_inf_nan=False)
    ps_ratio: float | None = Field(default=None, allow_inf_nan=False)
    roe: float | None = Field(default=None, allow_inf_nan=False)


class ScoreMover(BaseModel):
    """Ticker whose ARF score or decile moved beyond configured thresholds."""

    model_config = ConfigDict(extra="forbid")

    ticker: str
    name: str | None = None
    leg: str
    cohort: str = "core"
    layer: str | None = None
    arf_prev: float | None = Field(default=None, allow_inf_nan=False)
    arf_curr: float | None = Field(default=None, allow_inf_nan=False)
    arf_delta: float | None = Field(default=None, allow_inf_nan=False)
    decile_prev: int | None = None
    decile_curr: int | None = None
    decile_delta: int | None = None
    direction: Literal["up", "down", "flat"] = "flat"


class LegDelta(BaseModel):
    """Core-cohort cross-sectional summary delta for one leg."""

    model_config = ConfigDict(extra="forbid")

    leg: str
    company_count: int = Field(ge=0)
    median_arf_prev: float | None = Field(default=None, allow_inf_nan=False)
    median_arf_curr: float | None = Field(default=None, allow_inf_nan=False)
    median_arf_delta: float | None = Field(default=None, allow_inf_nan=False)
    median_growth_gap_delta: float | None = Field(default=None, allow_inf_nan=False)
    froth_count_prev: int = Field(default=0, ge=0)
    froth_count_curr: int = Field(default=0, ge=0)
    froth_count_delta: int = 0
    solvency_count_prev: int = Field(default=0, ge=0)
    solvency_count_curr: int = Field(default=0, ge=0)
    solvency_count_delta: int = 0


class WeeklyDelta(BaseModel):
    """Complete deterministic diff between two ARF snapshot dates."""

    model_config = ConfigDict(extra="forbid")

    as_of_date: date
    previous_as_of_date: date
    min_arf_move: float = Field(ge=0.0, le=100.0, allow_inf_nan=False)
    min_decile_move: int = Field(ge=1, le=9)
    solvency_entered: list[FlagTransition] = Field(default_factory=list)
    solvency_exited: list[FlagTransition] = Field(default_factory=list)
    froth_entered: list[FlagTransition] = Field(default_factory=list)
    froth_exited: list[FlagTransition] = Field(default_factory=list)
    movers: list[ScoreMover] = Field(default_factory=list)
    leg_deltas: list[LegDelta] = Field(default_factory=list)


_EXPECTED_SNAPSHOT_COLS = (
    "ticker",
    "as_of_date",
    "name",
    "leg",
    "cohort",
    "layer",
    "arf",
    "decile",
    "froth_flag",
    "solvency_stress_flag",
    "net_debt_to_ebitda",
    "interest_coverage",
    "ps_ratio",
    "roe",
    "implied_growth_gap",
)


def _is_bool_like(value: object) -> bool:
    return isinstance(value, bool) or type(value).__name__ in ("bool", "bool_")


def _opt_float(value: object) -> float | None:
    if value is None or value is pd.NA or value is pd.NaT:
        return None
    if _is_bool_like(value):
        return None
    try:
        if pd.isna(value):
            return None
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return 0.0 if num == 0.0 else num


def _opt_int(value: object) -> int | None:
    num = _opt_float(value)
    if num is None:
        return None
    return int(round(num))


def _opt_bool(value: object) -> bool:
    if value is None or value is pd.NA or value is pd.NaT:
        return False
    try:
        if pd.isna(value):
            return False
    except (TypeError, ValueError):
        pass
    return bool(value)


def _opt_str(value: object) -> str | None:
    if value is None or value is pd.NA or value is pd.NaT:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    return text if text else None


def _to_date(value: object) -> date:
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    result = float(statistics.median(values))
    if not math.isfinite(result):
        return None
    return 0.0 if result == 0.0 else result


def _available_columns(conn: duckdb.DuckDBPyConnection, table: str) -> set[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'main' AND table_name = ?",
        [table],
    ).fetchall()
    return {str(row[0]) for row in rows}


def _select_exprs(available: set[str]) -> str:
    exprs: list[str] = []
    for col in _EXPECTED_SNAPSHOT_COLS:
        if col == "cohort":
            exprs.append("COALESCE(cohort, 'core') AS cohort" if "cohort" in available else "'core' AS cohort")
        elif col in available:
            exprs.append(col)
        else:
            exprs.append(f"NULL AS {col}")
    return ", ".join(exprs)


def _build_transition(prev_row: dict[str, Any], curr_row: dict[str, Any]) -> FlagTransition:
    return FlagTransition(
        ticker=str(curr_row["ticker"]),
        name=_opt_str(curr_row.get("name")) or _opt_str(prev_row.get("name")),
        leg=str(curr_row["leg"]),
        cohort=_opt_str(curr_row.get("cohort")) or "core",
        layer=_opt_str(curr_row.get("layer")) or _opt_str(prev_row.get("layer")),
        arf_prev=_opt_float(prev_row.get("arf")),
        arf_curr=_opt_float(curr_row.get("arf")),
        decile_prev=_opt_int(prev_row.get("decile")),
        decile_curr=_opt_int(curr_row.get("decile")),
        net_debt_to_ebitda=_opt_float(curr_row.get("net_debt_to_ebitda")),
        interest_coverage=_opt_float(curr_row.get("interest_coverage")),
        ps_ratio=_opt_float(curr_row.get("ps_ratio")),
        roe=_opt_float(curr_row.get("roe")),
    )


def _load_leg_rows(
    conn: duckdb.DuckDBPyConnection,
    prev_date: date,
    curr_date: date,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    available = _available_columns(conn, "snapshots")
    if "ticker" not in available or "as_of_date" not in available or "leg" not in available:
        raise ValueError("snapshots view/table missing required columns: ticker, as_of_date, leg")

    select_sql = _select_exprs(available)
    cohort_clause = (
        "AND COALESCE(cohort, 'core') IN ('core', 'newcomer')" if "cohort" in available else ""
    )
    frame = conn.execute(
        f"""
        SELECT {select_sql}
        FROM snapshots
        WHERE as_of_date IN (?, ?)
          AND leg IN ('US', 'China')
          {cohort_clause}
        ORDER BY as_of_date ASC, leg ASC, ticker ASC
        """,
        [prev_date, curr_date],
    ).fetchdf()

    prev_rows: list[dict[str, Any]] = []
    curr_rows: list[dict[str, Any]] = []
    for raw in frame.to_dict(orient="records"):
        row = {str(k): v for k, v in raw.items()}
        row_date = _to_date(row["as_of_date"])
        row["cohort"] = _opt_str(row.get("cohort")) or "core"
        if row_date == prev_date:
            prev_rows.append(row)
        elif row_date == curr_date:
            curr_rows.append(row)
    return prev_rows, curr_rows


def compute_weekly_delta(
    conn: duckdb.DuckDBPyConnection,
    *,
    as_of: date | None = None,
    previous_as_of: date | None = None,
    min_arf_move: float = 10.0,
    min_decile_move: int = 2,
) -> WeeklyDelta:
    """Compute deterministic flag transitions, movers, and leg summary deltas."""
    if _is_bool_like(min_arf_move) or not math.isfinite(float(min_arf_move)):
        raise ValueError("min_arf_move must be a finite number between 0 and 100")
    arf_threshold = float(min_arf_move)
    if arf_threshold < 0.0 or arf_threshold > 100.0:
        raise ValueError("min_arf_move must be between 0 and 100")
    if _is_bool_like(min_decile_move) or not (1 <= int(min_decile_move) <= 9):
        raise ValueError("min_decile_move must be an integer between 1 and 9")
    decile_threshold = int(min_decile_move)

    raw_dates = conn.execute(
        "SELECT DISTINCT as_of_date FROM snapshots ORDER BY as_of_date ASC"
    ).fetchall()
    dates = sorted({_to_date(row[0]) for row in raw_dates if row[0] is not None})
    if len(dates) < 2:
        raise ValueError("At least 2 snapshot dates are required to compute a weekly delta")

    if as_of is None:
        curr_date = dates[-1]
    else:
        curr_date = as_of
        if curr_date not in dates:
            raise ValueError(f"Snapshot date {curr_date.isoformat()} not found in snapshots")

    if previous_as_of is None:
        prior_dates = [d for d in dates if d < curr_date]
        if not prior_dates:
            raise ValueError(f"No snapshot date precedes {curr_date.isoformat()}")
        prev_date = prior_dates[-1]
    else:
        prev_date = previous_as_of
        if prev_date not in dates:
            raise ValueError(
                f"Previous snapshot date {prev_date.isoformat()} not found in snapshots"
            )
        if prev_date >= curr_date:
            raise ValueError("previous_as_of must be strictly earlier than as_of")

    prev_rows, curr_rows = _load_leg_rows(conn, prev_date, curr_date)
    prev_map = {str(r["ticker"]).upper(): r for r in prev_rows}
    curr_map = {str(r["ticker"]).upper(): r for r in curr_rows}
    common_tickers = sorted(set(prev_map) & set(curr_map))

    solvency_entered: list[FlagTransition] = []
    solvency_exited: list[FlagTransition] = []
    froth_entered: list[FlagTransition] = []
    froth_exited: list[FlagTransition] = []
    movers: list[ScoreMover] = []

    for key in common_tickers:
        prev_r = prev_map[key]
        curr_r = curr_map[key]

        prev_solv = _opt_bool(prev_r.get("solvency_stress_flag"))
        curr_solv = _opt_bool(curr_r.get("solvency_stress_flag"))
        if not prev_solv and curr_solv:
            solvency_entered.append(_build_transition(prev_r, curr_r))
        elif prev_solv and not curr_solv:
            solvency_exited.append(_build_transition(prev_r, curr_r))

        prev_froth = _opt_bool(prev_r.get("froth_flag"))
        curr_froth = _opt_bool(curr_r.get("froth_flag"))
        if not prev_froth and curr_froth:
            froth_entered.append(_build_transition(prev_r, curr_r))
        elif prev_froth and not curr_froth:
            froth_exited.append(_build_transition(prev_r, curr_r))

        arf_prev = _opt_float(prev_r.get("arf"))
        arf_curr = _opt_float(curr_r.get("arf"))
        arf_delta = (
            round(arf_curr - arf_prev, 4)
            if arf_prev is not None and arf_curr is not None
            else None
        )
        dec_prev = _opt_int(prev_r.get("decile"))
        dec_curr = _opt_int(curr_r.get("decile"))
        dec_delta = (
            dec_curr - dec_prev if dec_prev is not None and dec_curr is not None else None
        )

        big_arf = arf_delta is not None and arf_delta != 0 and abs(arf_delta) >= arf_threshold
        big_dec = dec_delta is not None and dec_delta != 0 and abs(dec_delta) >= decile_threshold
        if big_arf or big_dec:
            if arf_delta is not None and arf_delta != 0:
                direction: Literal["up", "down", "flat"] = "up" if arf_delta > 0 else "down"
            elif dec_delta is not None and dec_delta != 0:
                # Lower decile number (e.g. D5 -> D2) means higher ARF rank.
                direction = "up" if dec_delta < 0 else "down"
            else:
                direction = "flat"

            movers.append(
                ScoreMover(
                    ticker=str(curr_r["ticker"]),
                    name=_opt_str(curr_r.get("name")) or _opt_str(prev_r.get("name")),
                    leg=str(curr_r["leg"]),
                    cohort=_opt_str(curr_r.get("cohort")) or "core",
                    layer=_opt_str(curr_r.get("layer")) or _opt_str(prev_r.get("layer")),
                    arf_prev=arf_prev,
                    arf_curr=arf_curr,
                    arf_delta=0.0 if arf_delta == 0.0 else arf_delta,
                    decile_prev=dec_prev,
                    decile_curr=dec_curr,
                    decile_delta=dec_delta,
                    direction=direction,
                )
            )

    def _transition_sort_key(item: FlagTransition) -> tuple[str, float, str]:
        return (item.leg, -(item.arf_curr if item.arf_curr is not None else -1.0), item.ticker)

    solvency_entered.sort(key=_transition_sort_key)
    solvency_exited.sort(key=_transition_sort_key)
    froth_entered.sort(key=_transition_sort_key)
    froth_exited.sort(key=_transition_sort_key)
    movers.sort(
        key=lambda m: (
            -(abs(m.arf_delta) if m.arf_delta is not None else -1.0),
            m.ticker,
        )
    )

    leg_deltas: list[LegDelta] = []
    for leg in ("US", "China"):
        prev_core = [r for r in prev_rows if r["leg"] == leg and r["cohort"] == "core"]
        curr_core = [r for r in curr_rows if r["leg"] == leg and r["cohort"] == "core"]

        med_arf_prev = _median(
            [v for r in prev_core if (v := _opt_float(r.get("arf"))) is not None]
        )
        med_arf_curr = _median(
            [v for r in curr_core if (v := _opt_float(r.get("arf"))) is not None]
        )
        med_arf_delta = (
            round(med_arf_curr - med_arf_prev, 4)
            if med_arf_prev is not None and med_arf_curr is not None
            else None
        )

        med_gap_prev = _median(
            [v for r in prev_core if (v := _opt_float(r.get("implied_growth_gap"))) is not None]
        )
        med_gap_curr = _median(
            [v for r in curr_core if (v := _opt_float(r.get("implied_growth_gap"))) is not None]
        )
        med_gap_delta = (
            round(med_gap_curr - med_gap_prev, 6)
            if med_gap_prev is not None and med_gap_curr is not None
            else None
        )

        froth_prev = sum(1 for r in prev_core if _opt_bool(r.get("froth_flag")))
        froth_curr = sum(1 for r in curr_core if _opt_bool(r.get("froth_flag")))
        solv_prev = sum(1 for r in prev_core if _opt_bool(r.get("solvency_stress_flag")))
        solv_curr = sum(1 for r in curr_core if _opt_bool(r.get("solvency_stress_flag")))

        leg_deltas.append(
            LegDelta(
                leg=leg,
                company_count=len(curr_core),
                median_arf_prev=med_arf_prev,
                median_arf_curr=med_arf_curr,
                median_arf_delta=0.0 if med_arf_delta == 0.0 else med_arf_delta,
                median_growth_gap_delta=0.0 if med_gap_delta == 0.0 else med_gap_delta,
                froth_count_prev=froth_prev,
                froth_count_curr=froth_curr,
                froth_count_delta=froth_curr - froth_prev,
                solvency_count_prev=solv_prev,
                solvency_count_curr=solv_curr,
                solvency_count_delta=solv_curr - solv_prev,
            )
        )

    return WeeklyDelta(
        as_of_date=curr_date,
        previous_as_of_date=prev_date,
        min_arf_move=arf_threshold,
        min_decile_move=decile_threshold,
        solvency_entered=solvency_entered,
        solvency_exited=solvency_exited,
        froth_entered=froth_entered,
        froth_exited=froth_exited,
        movers=movers,
        leg_deltas=leg_deltas,
    )


def _fmt_cell(value: object) -> str:
    if value is None:
        return "—"
    text = (
        str(value)
        .replace("\r\n", " ")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("\\", "\\\\")
        .replace("|", "\\|")
        .strip()
    )
    return text if text else "—"


def _fmt_num(value: float | None, decimals: int = 1, signed: bool = False) -> str:
    if value is None:
        return "—"
    fmt = f"{{:{'+' if signed else ''}.{decimals}f}}"
    return fmt.format(0.0 if value == 0.0 else value)


def _fmt_int_delta(value: int) -> str:
    return f"{value:+d}"


def _fmt_decile_pair(prev_d: int | None, curr_d: int | None) -> str:
    if prev_d is None and curr_d is None:
        return "—"
    p = f"D{prev_d}" if prev_d is not None else "—"
    c = f"D{curr_d}" if curr_d is not None else "—"
    return f"{p} → {c}"


def _render_transition_table(
    items: list[FlagTransition],
    *,
    lang: Literal["en", "zh"],
    empty_label: str,
) -> list[str]:
    if not items:
        return [empty_label, ""]

    if lang == "zh":
        lines = [
            "| 代码 | 名称 | 市场 | 层次 | ARF (前 → 现) | 分位 | 净债务/EBITDA | 利息覆盖 | P/S | ROE |",
            "| :--- | :--- | :--- | :--- | :---: | :---: | ---: | ---: | ---: | ---: |",
        ]
    else:
        lines = [
            "| Ticker | Name | Leg | Layer | ARF (Prev → Curr) | Decile | Net Debt/EBITDA | Int. Cov. | P/S | ROE |",
            "| :--- | :--- | :--- | :--- | :---: | :---: | ---: | ---: | ---: | ---: |",
        ]

    for item in items:
        roe_pct = f"{item.roe * 100:.1f}%" if item.roe is not None else "—"
        arf_pair = f"{_fmt_num(item.arf_prev)} → {_fmt_num(item.arf_curr)}"
        lines.append(
            f"| `{_fmt_cell(item.ticker)}` "
            f"| {_fmt_cell(item.name)} "
            f"| {_fmt_cell(item.leg)} "
            f"| {_fmt_cell(item.layer)} "
            f"| {arf_pair} "
            f"| {_fmt_decile_pair(item.decile_prev, item.decile_curr)} "
            f"| {_fmt_num(item.net_debt_to_ebitda)} "
            f"| {_fmt_num(item.interest_coverage)} "
            f"| {_fmt_num(item.ps_ratio)} "
            f"| {roe_pct} |"
        )
    lines.append("")
    return lines


def render_weekly_briefing_markdown(
    delta: WeeklyDelta,
    *,
    lang: Literal["en", "zh"] = "en",
) -> str:
    """Render a crisp Monday SFO weekly briefing in English or Chinese."""
    if lang not in ("en", "zh"):
        raise ValueError(f"Unsupported language {lang!r}; expected 'en' or 'zh'")

    if lang == "zh":
        lines = [
            f"# ARF 2.0 周度简报：{delta.as_of_date.isoformat()}",
            "",
            f"- **对比区间：** `{delta.previous_as_of_date.isoformat()}` → `{delta.as_of_date.isoformat()}`",
            f"- **异动阈值：** `|ΔARF| ≥ {delta.min_arf_move:.1f}` 或 `|Δ分位| ≥ {delta.min_decile_move}`",
            "",
            "## 市场总览（核心池）",
            "",
            "| 市场 | 核心家数 | ARF 中位数 (前 → 现) | ΔARF 中位数 | 隐含增长差 Δ (pp) | 泡沫标记 (前 → 现 / Δ) | 偿债压力 (前 → 现 / Δ) |",
            "| :--- | ---: | :---: | ---: | ---: | :---: | :---: |",
        ]
        for ld in delta.leg_deltas:
            gap_pp = (
                _fmt_num(ld.median_growth_gap_delta * 100.0, decimals=1, signed=True)
                if ld.median_growth_gap_delta is not None
                else "—"
            )
            lines.append(
                f"| {ld.leg} | {ld.company_count} "
                f"| {_fmt_num(ld.median_arf_prev)} → {_fmt_num(ld.median_arf_curr)} "
                f"| {_fmt_num(ld.median_arf_delta, signed=True)} "
                f"| {gap_pp} "
                f"| {ld.froth_count_prev} → {ld.froth_count_curr} ({_fmt_int_delta(ld.froth_count_delta)}) "
                f"| {ld.solvency_count_prev} → {ld.solvency_count_curr} ({_fmt_int_delta(ld.solvency_count_delta)}) |"
            )
        lines.extend(["", "## 偿债压力标记（S-Flag）变动", "", "### 新进入 S-Flag"])
        lines.extend(_render_transition_table(delta.solvency_entered, lang="zh", empty_label="_本期无新进入。_"))
        lines.append("### 退出 S-Flag")
        lines.extend(_render_transition_table(delta.solvency_exited, lang="zh", empty_label="_本期无退出。_"))

        lines.extend(["## 泡沫标记（Froth Flag）变动", "", "### 新进入泡沫区"])
        lines.extend(_render_transition_table(delta.froth_entered, lang="zh", empty_label="_本期无新进入。_"))
        lines.append("### 退出泡沫区")
        lines.extend(_render_transition_table(delta.froth_exited, lang="zh", empty_label="_本期无退出。_"))

        lines.extend(["## 显著分数与分位异动", ""])
        if not delta.movers:
            lines.extend(["_本期无达到阈值的异动标的。_", ""])
        else:
            lines.extend([
                "| 代码 | 名称 | 市场 | 层次 | ARF (前 → 现) | ΔARF | 分位 | 方向 |",
                "| :--- | :--- | :--- | :--- | :---: | ---: | :---: | :---: |",
            ])
            for m in delta.movers:
                arrow = {"up": "▲ 上行", "down": "▼ 下行", "flat": "— 持平"}[m.direction]
                lines.append(
                    f"| `{_fmt_cell(m.ticker)}` | {_fmt_cell(m.name)} | {_fmt_cell(m.leg)} "
                    f"| {_fmt_cell(m.layer)} "
                    f"| {_fmt_num(m.arf_prev)} → {_fmt_num(m.arf_curr)} "
                    f"| {_fmt_num(m.arf_delta, signed=True)} "
                    f"| {_fmt_decile_pair(m.decile_prev, m.decile_curr)} | {arrow} |"
                )
            lines.append("")

        lines.extend([
            "---",
            "_由 ARF 2.0 确定性差分引擎生成，全部指标与状态迁移均在 LLM 之外计算。_",
        ])
        return "\n".join(lines).rstrip() + "\n"

    lines = [
        f"# ARF 2.0 Monday SFO Briefing: {delta.as_of_date.isoformat()}",
        "",
        f"- **Window:** `{delta.previous_as_of_date.isoformat()}` → `{delta.as_of_date.isoformat()}`",
        f"- **Mover Thresholds:** `|ΔARF| ≥ {delta.min_arf_move:.1f}` or `|ΔDecile| ≥ {delta.min_decile_move}`",
        "",
        "## Leg Summary (Core Cohort)",
        "",
        "| Leg | Core Count | Median ARF (Prev → Curr) | Δ Median ARF | Δ Growth Gap (pp) | Froth (Prev → Curr / Δ) | S-Flag (Prev → Curr / Δ) |",
        "| :--- | ---: | :---: | ---: | ---: | :---: | :---: |",
    ]
    for ld in delta.leg_deltas:
        gap_pp = (
            _fmt_num(ld.median_growth_gap_delta * 100.0, decimals=1, signed=True)
            if ld.median_growth_gap_delta is not None
            else "—"
        )
        lines.append(
            f"| {ld.leg} | {ld.company_count} "
            f"| {_fmt_num(ld.median_arf_prev)} → {_fmt_num(ld.median_arf_curr)} "
            f"| {_fmt_num(ld.median_arf_delta, signed=True)} "
            f"| {gap_pp} "
            f"| {ld.froth_count_prev} → {ld.froth_count_curr} ({_fmt_int_delta(ld.froth_count_delta)}) "
            f"| {ld.solvency_count_prev} → {ld.solvency_count_curr} ({_fmt_int_delta(ld.solvency_count_delta)}) |"
        )

    lines.extend(["", "## Solvency Stress (S-Flag) Transitions", "", "### Newly Entered"])
    lines.extend(_render_transition_table(delta.solvency_entered, lang="en", empty_label="_None._"))
    lines.append("### Exited")
    lines.extend(_render_transition_table(delta.solvency_exited, lang="en", empty_label="_None._"))

    lines.extend(["## Froth Flag Transitions", "", "### Newly Entered"])
    lines.extend(_render_transition_table(delta.froth_entered, lang="en", empty_label="_None._"))
    lines.append("### Exited")
    lines.extend(_render_transition_table(delta.froth_exited, lang="en", empty_label="_None._"))

    lines.extend(["## Major Score & Decile Movers", ""])
    if not delta.movers:
        lines.extend(["_No tickers crossed the configured mover thresholds._", ""])
    else:
        lines.extend([
            "| Ticker | Name | Leg | Layer | ARF (Prev → Curr) | ΔARF | Decile | Dir |",
            "| :--- | :--- | :--- | :--- | :---: | ---: | :---: | :---: |",
        ])
        for m in delta.movers:
            arrow = {"up": "▲ Up", "down": "▼ Down", "flat": "— Flat"}[m.direction]
            lines.append(
                f"| `{_fmt_cell(m.ticker)}` | {_fmt_cell(m.name)} | {_fmt_cell(m.leg)} "
                f"| {_fmt_cell(m.layer)} "
                f"| {_fmt_num(m.arf_prev)} → {_fmt_num(m.arf_curr)} "
                f"| {_fmt_num(m.arf_delta, signed=True)} "
                f"| {_fmt_decile_pair(m.decile_prev, m.decile_curr)} | {arrow} |"
            )
        lines.append("")

    lines.extend([
        "---",
        "_Generated deterministically by the ARF 2.0 Weekly Delta engine. "
        "All transitions and deltas are computed outside any LLM._",
    ])
    return "\n".join(lines).rstrip() + "\n"


def _parse_iso_date(value: str) -> date:
    return date.fromisoformat(value)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compute deterministic ARF 2.0 weekly deltas and render a Monday SFO briefing"
    )
    parser.add_argument("--as-of", type=_parse_iso_date, default=None)
    parser.add_argument("--previous-as-of", type=_parse_iso_date, default=None)
    parser.add_argument("--db", type=Path, default=Path("data/arf.db"))
    parser.add_argument("--lang", choices=("en", "zh"), default="en")
    parser.add_argument("--min-arf-move", type=float, default=10.0)
    parser.add_argument("--min-decile-move", type=int, default=2)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()

    if not args.db.exists():
        raise FileNotFoundError(f"ARF DuckDB database not found at {args.db}")

    conn = duckdb.connect(str(args.db), read_only=True)
    try:
        delta = compute_weekly_delta(
            conn,
            as_of=args.as_of,
            previous_as_of=args.previous_as_of,
            min_arf_move=args.min_arf_move,
            min_decile_move=args.min_decile_move,
        )
    finally:
        conn.close()

    markdown = render_weekly_briefing_markdown(delta, lang=args.lang)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(markdown, encoding="utf-8")
    else:
        print(markdown, end="")


if __name__ == "__main__":
    main()
