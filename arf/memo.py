"""Deterministic Q1 2027 flagship-memo data-pack exporter."""

from __future__ import annotations

import argparse
import contextlib
import csv
import json
import math
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal

import duckdb
import pandas as pd
import yaml
from pydantic import BaseModel, ConfigDict, Field

from arf.config import load_universe
from arf.db import init_db
from arf.diligence import DiligenceCriterion, DiligenceScorecard
from arf.memo_render import (
    DEFAULT_VALUE_CHAIN_PATH,
    default_shock_scenarios,
    render_flagship_memo_html,
)


class SkillTemplate(BaseModel):
    """Strictly validated reusable investment workflow template."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: Literal["diligence", "memo", "governance"]
    purpose: str = Field(min_length=1)
    version: str = Field(default="1.0")
    inputs: list[str] = Field(default_factory=list)
    outputs: list[str] = Field(default_factory=list)
    workflow: list[str] = Field(default_factory=list)
    guardrails: list[str] = Field(default_factory=list)


WetLabCriterion = DiligenceCriterion


WetLabScorecard = DiligenceScorecard


def load_skill_templates(directory: Path) -> list[SkillTemplate | DiligenceScorecard]:
    """Load and strictly validate every YAML template in a skills directory."""

    templates: list[SkillTemplate | DiligenceScorecard] = []
    seen_ids: set[str] = set()
    for path in sorted(directory.glob("*.yaml")):
        with path.open(encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"{path}: skill template must be a YAML mapping")
        if "criteria" in raw:
            template: SkillTemplate | DiligenceScorecard = DiligenceScorecard.model_validate(raw)
        else:
            template = SkillTemplate.model_validate(raw)
        if template.id in seen_ids:
            raise ValueError(f"{path}: duplicate template id {template.id!r}")
        seen_ids.add(template.id)
        templates.append(template)
    if not templates:
        raise ValueError(f"No skill templates found in {directory}")
    return templates


def _clean_scalar(value: object) -> object:
    if value is None:
        return None
    if value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, pd.Timestamp):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, pd.Series):
        return value.to_dict()
    if hasattr(value, "item") and not isinstance(value, (bytes, bytearray)):
        with contextlib.suppress(ValueError, TypeError):
            value = value.item()
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float):
        if pd.isna(value) or not math.isfinite(value):
            return None
        return 0.0 if value == 0.0 else value
    return value


def _records(frame: pd.DataFrame) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for record in frame.to_dict(orient="records"):
        records.append({str(k): _clean_scalar(v) for k, v in record.items()})
    return records


def _write_csv(path: Path, frame: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = list(frame.columns)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for record in _records(frame):
            writer.writerow(record)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def resolve_as_of(
    conn: duckdb.DuckDBPyConnection,
    as_of: date | None = None,
) -> date:
    if as_of is not None:
        row = conn.execute(
            "SELECT 1 FROM snapshots WHERE as_of_date = ? LIMIT 1",
            [as_of],
        ).fetchone()
        if row is None:
            raise ValueError(f"No snapshot exists for {as_of.isoformat()}")
        return as_of
    row = conn.execute("SELECT MAX(as_of_date) FROM snapshots").fetchone()
    if row is None or row[0] is None:
        raise ValueError("Snapshots table is empty")
    return row[0]


def build_three_pole_table(
    conn: duckdb.DuckDBPyConnection,
    as_of: date,
) -> pd.DataFrame:
    frame = conn.execute(
        """
        SELECT
            leg,
            COALESCE(cohort, 'core') AS cohort,
            COUNT(*) AS company_count,
            MEDIAN(arf) AS median_arf,
            MEDIAN(v_score) AS median_v_score,
            MEDIAN(e_score) AS median_e_score,
            CAST(SUM(CASE WHEN froth_flag THEN 1 ELSE 0 END) AS BIGINT) AS froth_count,
            CAST(SUM(CASE WHEN solvency_stress_flag THEN 1 ELSE 0 END) AS BIGINT) AS s_flag_count
        FROM snapshots
        WHERE as_of_date = ?
          AND leg IN ('US', 'China', 'Europe-ref')
        GROUP BY leg, COALESCE(cohort, 'core')
        ORDER BY leg, cohort
        """,
        [as_of],
    ).fetchdf()
    for column in ("cohort",):
        frame[column] = frame[column].fillna("core")
    return frame


def build_froth_solvency_matrix(
    conn: duckdb.DuckDBPyConnection,
    as_of: date,
) -> pd.DataFrame:
    return conn.execute(
        """
        SELECT
            leg,
            COALESCE(froth_flag, FALSE) AS froth,
            COALESCE(solvency_stress_flag, FALSE) AS solvency_stress,
            COUNT(*) AS company_count,
            ROUND(MEDIAN(arf), 6) AS median_arf
        FROM snapshots
        WHERE as_of_date = ?
          AND leg IN ('US', 'China')
          AND COALESCE(cohort, 'core') IN ('core', 'newcomer')
        GROUP BY leg, froth, solvency_stress
        ORDER BY leg, froth DESC, solvency_stress DESC
        """,
        [as_of],
    ).fetchdf()


def build_theme_cohort_table(
    conn: duckdb.DuckDBPyConnection,
    as_of: date,
    universe_path: Path = Path("config/universe.yaml"),
) -> pd.DataFrame:
    if not universe_path.exists():
        return pd.DataFrame(
            columns=["theme", "leg", "company_count", "median_arf", "s_flag_count"]
        )
    universe = load_universe(universe_path)
    theme_by_ticker = {
        entry.ticker: sorted(entry.themes)
        for entry in universe
        if entry.themes
    }
    snapshots = conn.execute(
        "SELECT * FROM snapshots WHERE as_of_date = ?",
        [as_of],
    ).fetchdf()
    if snapshots.empty:
        return pd.DataFrame(
            columns=["theme", "leg", "company_count", "median_arf", "s_flag_count"]
        )
    exploded = snapshots.assign(
        theme=snapshots["ticker"].map(theme_by_ticker)
    ).explode("theme")
    exploded = exploded[exploded["theme"].notna() & (exploded["theme"] != "")]
    rows = []
    for (theme, leg), group in exploded.groupby(
        ["theme", "leg"], sort=True
    ):
        rows.append(
            {
                "theme": theme,
                "leg": leg,
                "company_count": len(group),
                "median_arf": round(float(group["arf"].median()), 6)
                if group["arf"].notna().any()
                else None,
                "s_flag_count": int(
                    group["solvency_stress_flag"].fillna(False).astype(bool).sum()
                ),
            }
        )
    return pd.DataFrame(
        rows,
        columns=["theme", "leg", "company_count", "median_arf", "s_flag_count"],
    ).sort_values(["theme", "leg"], kind="stable")


def build_vertical_scurve_table(
    conn: duckdb.DuckDBPyConnection,
    as_of: date,
) -> pd.DataFrame:
    return conn.execute(
        """
        SELECT
            leg,
            layer,
            COUNT(*) AS company_count,
            ROUND(MEDIAN(arf), 6) AS median_arf,
            ROUND(MEDIAN(revenue_3yr_cagr), 6) AS median_revenue_3yr_cagr,
            ROUND(
                MEDIAN(
                    CASE
                        WHEN free_cash_flow IS NULL OR NOT isfinite(free_cash_flow) THEN NULL
                        WHEN financial_fx_usd IS NOT NULL
                             AND isfinite(financial_fx_usd)
                             AND financial_fx_usd > 0
                            THEN free_cash_flow / financial_fx_usd
                        WHEN (financial_currency IS NULL OR financial_currency = currency)
                             AND fx_rate_usd IS NOT NULL
                             AND isfinite(fx_rate_usd)
                             AND fx_rate_usd > 0
                            THEN free_cash_flow / fx_rate_usd
                        WHEN COALESCE(financial_currency, currency, 'USD') = 'USD'
                            THEN free_cash_flow
                        ELSE NULL
                    END
                ),
                6
            ) AS median_free_cash_flow_usd,
            CAST(SUM(CASE WHEN froth_flag THEN 1 ELSE 0 END) AS BIGINT) AS froth_count,
            CAST(SUM(CASE WHEN solvency_stress_flag THEN 1 ELSE 0 END) AS BIGINT) AS s_flag_count
        FROM snapshots
        WHERE as_of_date = ?
          AND leg IN ('US', 'China')
          AND COALESCE(cohort, 'core') = 'core'
          AND layer IS NOT NULL
        GROUP BY leg, layer
        ORDER BY leg, layer
        """,
        [as_of],
    ).fetchdf()


_FLAGGED_NAMES_COLUMNS = [
    "ticker",
    "name",
    "leg",
    "cohort",
    "layer",
    "arf",
    "decile",
    "froth_flag",
    "solvency_stress_flag",
    "roe",
    "ps_ratio",
    "net_debt_to_ebitda",
    "interest_coverage",
]


def build_flagged_names_table(
    conn: duckdb.DuckDBPyConnection,
    as_of: date,
) -> pd.DataFrame:
    """Return US/China rows flagged for Froth or Solvency Stress."""

    frame = conn.execute(
        """
        SELECT
            ticker,
            name,
            leg,
            COALESCE(cohort, 'core') AS cohort,
            layer,
            arf,
            decile,
            COALESCE(froth_flag, FALSE) AS froth_flag,
            COALESCE(solvency_stress_flag, FALSE) AS solvency_stress_flag,
            roe,
            ps_ratio,
            net_debt_to_ebitda,
            interest_coverage
        FROM snapshots
        WHERE as_of_date = ?
          AND leg IN ('US', 'China')
          AND COALESCE(cohort, 'core') IN ('core', 'newcomer')
          AND (
              COALESCE(froth_flag, FALSE) = TRUE
              OR COALESCE(solvency_stress_flag, FALSE) = TRUE
          )
        ORDER BY
            COALESCE(solvency_stress_flag, FALSE) DESC,
            COALESCE(froth_flag, FALSE) DESC,
            arf DESC NULLS LAST,
            ticker ASC
        """,
        [as_of],
    ).fetchdf()
    if frame.empty:
        return pd.DataFrame(columns=_FLAGGED_NAMES_COLUMNS)
    return frame[_FLAGGED_NAMES_COLUMNS]


def build_value_chain_table(
    conn: duckdb.DuckDBPyConnection,
    as_of: date,
) -> pd.DataFrame:
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT table_name FROM information_schema.tables"
        ).fetchall()
    }
    if "value_chain_snapshot" not in tables:
        return pd.DataFrame(
            columns=["leg", "layer", "layer_name", "market_cap_usd"]
        )
    return conn.execute(
        """
        SELECT leg, layer, layer_name, market_cap_usd
        FROM value_chain_snapshot
        WHERE as_of_date = ?
        ORDER BY leg, layer
        """,
        [as_of],
    ).fetchdf()


def render_memo_markdown(
    as_of: date,
    three_pole: pd.DataFrame,
    froth_solvency: pd.DataFrame,
    themes: pd.DataFrame,
    vertical_scurves: pd.DataFrame,
    value_chain: pd.DataFrame,
) -> str:
    lines = [
        "# Q1 2027 Flagship Memo Data Pack",
        "",
        f"Snapshot date: **{as_of.isoformat()}**",
        "",
        "## 3-Pole Comparison",
        "",
    ]
    lines.extend(_markdown_table(three_pole))
    lines.extend(["", "## S-Flag vs. Froth Matrix", ""])
    lines.extend(_markdown_table(froth_solvency))
    lines.extend(["", "## Theme Cohort Summary", ""])
    lines.extend(_markdown_table(themes))
    lines.extend(["", "## Solvency and Vertical S-Curves", ""])
    lines.extend(_markdown_table(vertical_scurves))
    if not value_chain.empty:
        lines.extend(["", "## Value-Chain Market-Cap Snapshot", ""])
        lines.extend(_markdown_table(value_chain))
    return "\n".join(lines).rstrip() + "\n"


def _markdown_table(frame: pd.DataFrame) -> list[str]:
    if frame.empty:
        return ["_No rows._"]
    columns = [str(column) for column in frame.columns]
    lines = [
        "| " + " | ".join(columns) + " |",
        "| " + " | ".join("---" for _ in columns) + " |",
    ]
    for record in _records(frame):
        values = []
        for column in columns:
            value = record[column]
            if value is None:
                values.append("")
            elif isinstance(value, float):
                values.append(f"{value:.6f}".rstrip("0").rstrip("."))
            else:
                text = (
                    str(value)
                    .replace("\r\n", " ")
                    .replace("\r", " ")
                    .replace("\n", " ")
                    .replace("\\", "\\\\")
                    .replace("|", "\\|")
                )
                values.append(text)
        lines.append("| " + " | ".join(values) + " |")
    return lines


def export_memo_data_pack(
    conn: duckdb.DuckDBPyConnection,
    output_dir: Path,
    as_of: date | None = None,
    universe_path: Path = Path("config/universe.yaml"),
    skills_path: Path = Path("config/skills"),
    *,
    emit_html: bool = True,
    lang: Literal["en", "zh"] = "en",
    include_tearsheet: bool = True,
    value_chain_path: Path = DEFAULT_VALUE_CHAIN_PATH,
) -> dict[str, str]:
    """Export reproducible memo artifacts and return their paths."""

    resolved = resolve_as_of(conn, as_of)
    three_pole = build_three_pole_table(conn, resolved)
    froth_solvency = build_froth_solvency_matrix(conn, resolved)
    themes = build_theme_cohort_table(conn, resolved, universe_path)
    vertical_scurves = build_vertical_scurve_table(conn, resolved)
    value_chain = build_value_chain_table(conn, resolved)

    templates = load_skill_templates(skills_path)
    templates_payload = [template.model_dump(mode="json") for template in templates]

    output_dir.mkdir(parents=True, exist_ok=True)
    stem = f"arf_memo_{resolved.isoformat()}"
    paths: dict[str, str] = {}

    tables = {
        "three_pole": three_pole,
        "froth_solvency": froth_solvency,
        "theme_cohorts": themes,
        "vertical_scurves": vertical_scurves,
        "value_chain": value_chain,
    }
    for name, frame in tables.items():
        path = output_dir / f"{stem}_{name}.csv"
        _write_csv(path, frame)
        paths[name] = str(path)

    payload = {
        "as_of_date": resolved.isoformat(),
        "three_pole": _records(three_pole),
        "froth_solvency": _records(froth_solvency),
        "theme_cohorts": _records(themes),
        "vertical_scurves": _records(vertical_scurves),
        "value_chain": _records(value_chain),
        "skills": templates_payload,
    }
    json_path = output_dir / f"{stem}.json"
    _write_json(json_path, payload)
    paths["json"] = str(json_path)

    markdown_path = output_dir / f"{stem}.md"
    markdown_path.write_text(
        render_memo_markdown(
            resolved,
            three_pole,
            froth_solvency,
            themes,
            vertical_scurves,
            value_chain,
        ),
        encoding="utf-8",
    )
    paths["markdown"] = str(markdown_path)

    if emit_html:
        flagged_names = build_flagged_names_table(conn, resolved)
        shock_scenarios = default_shock_scenarios(value_chain_path)
        html_path = output_dir / f"{stem}_{lang}.html"
        html_path.write_text(
            render_flagship_memo_html(
                resolved,
                three_pole,
                froth_solvency,
                themes,
                vertical_scurves,
                value_chain,
                flagged_names,
                lang=lang,
                include_tearsheet=include_tearsheet,
                shock_scenarios=shock_scenarios,
            ),
            encoding="utf-8",
        )
        paths["html"] = str(html_path)
    return paths


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export the ARF Q1 2027 flagship-memo data pack"
    )
    parser.add_argument("--as-of", type=date.fromisoformat)
    parser.add_argument("--db", type=Path, default=Path("data/arf.db"))
    parser.add_argument("--output", type=Path, default=Path("reports/memo"))
    parser.add_argument("--universe", type=Path, default=Path("config/universe.yaml"))
    parser.add_argument("--skills", type=Path, default=Path("config/skills"))
    parser.add_argument("--lang", choices=("en", "zh"), default="en")
    parser.add_argument("--no-html", action="store_true")
    parser.add_argument("--no-tearsheet", action="store_true")
    parser.add_argument(
        "--value-chain", type=Path, default=DEFAULT_VALUE_CHAIN_PATH
    )
    args = parser.parse_args()

    conn = init_db(args.db)
    try:
        paths = export_memo_data_pack(
            conn,
            args.output,
            args.as_of,
            args.universe,
            args.skills,
            emit_html=not args.no_html,
            lang=args.lang,
            include_tearsheet=not args.no_tearsheet,
            value_chain_path=args.value_chain,
        )
    finally:
        conn.close()
    for kind, path in paths.items():
        print(f"{kind}: {path}")


if __name__ == "__main__":
    main()
