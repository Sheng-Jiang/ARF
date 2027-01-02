"""Deterministic forensic numeric verifier for ARF 2.0 research memos.

Enforces BidAgent Invariants #1 & #2 ("no LLM arithmetic" and "every cited
figure must match the deterministic database within tolerance") on Markdown
memos and WeChat essays before external publication.

Usage:
    python scripts/verify_memo_numbers.py --draft reports/memo/draft.md --db data/arf.db
    python scripts/verify_memo_numbers.py --draft draft.md --db data/arf.db --as-of 2026-12-28 --format json
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import duckdb
from pydantic import BaseModel, ConfigDict, Field

MetricName = Literal["arf", "decile", "roe", "ps_ratio"]

_PLACEHOLDER_CELLS = frozenset({"", "-", "—", "–", "n/a", "na", "null", "none"})
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_AGG_OR_DELTA_HEADER_RE = re.compile(
    r"(?:Δ|\b(?:delta|change|move|median|mean|avg|average|min|max|count)\b)",
    re.IGNORECASE,
)
_COORDINATED_JOIN_RE = re.compile(
    r"^\s*(?:,|/|&|\band\b|\bor\b|、|与|及|和)\s*(?:(?:and|or)\s+)?$",
    re.IGNORECASE,
)
_PRODUCT_VERSION_BEFORE_RE = re.compile(
    r"(?:\b(?:in|under|via|from|by|the|on|for)\s+)$",
    re.IGNORECASE,
)
_PRODUCT_VERSION_AFTER_RE = re.compile(
    r"^(?:'s\b|\s+(?:Intelligence|CIO|Quantitative|Weekly|Read-Only|Desk|Model|"
    r"Pipeline|Engine|System|Framework|Snapshot|Universe|Pack|Memo|Report|Suite|"
    r"Architecture|Operator)\b)"
)

# Inline metric patterns applied after stripping Markdown emphasis (` and *).
# Inequality operators (<, >, <=, >=, ≤, ≥) and numeric ranges (e.g. 21-25, D2-D4)
# are excluded so philosophy rules ("Reject P/S > 30", "NVDA lands in D2-D4") are
# never misclassified as point-in-time snapshot claims.
_ARF_CLAIM_RE = re.compile(
    r"(?<![ΔA-Za-z0-9_])\bARF"
    r"(?:\s+score)?"
    r"(?:\s*(?:[:：=]|of|is|at|为)\s*|\s+)"
    r"~?\s*(-?\d+(?:\.\d+)?)"
    r"(?![A-Za-z0-9_]|\.\d|\s*[–—-]\s*\d|\s*[%％])",
    re.IGNORECASE,
)

_DECILE_WORD_RE = re.compile(
    r"\bdecile(?:\s*(?:[:：=]|of|is|at|为)\s*|\s+)D?(10|[1-9])\b"
    r"(?![A-Za-z0-9_]|\.[A-Za-z0-9]|\s*[–—-]\s*D?\d|\s*(?:→|->)\s*D?(?:10|[1-9])\b)",
    re.IGNORECASE,
)

_DECILE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_–—-])D(10|[1-9])\b"
    r"(?![A-Za-z0-9_]|\.[A-Za-z0-9]|\s*[–—-]\s*D?(?:10|[1-9])\b|\s*(?:→|->)\s*D?(?:10|[1-9])\b)"
)

_ROE_PREFIX_RE = re.compile(
    r"(?<![ΔA-Za-z0-9_])(?:扣非\s*)?\bROE"
    r"(?:\s*(?:[:：=]|of|is|at|为)\s*|\s+)"
    r"~?\s*(-?\d+(?:\.\d+)?)\s*[%％]"
    r"(?!\s*[–—-]\s*\d)",
    re.IGNORECASE,
)

_ROE_SUFFIX_RE = re.compile(
    r"(?<![\d–—-])~?\s*(-?\d+(?:\.\d+)?)\s*[%％]\s*(?:扣非\s*)?\bROE\b",
    re.IGNORECASE,
)

_PS_PREFIX_RE = re.compile(
    r"(?<![ΔA-Za-z0-9_])\bP/S(?:\s+ratio)?"
    r"(?:\s*(?:[:：=]|of|is|at|为)\s*|\s+)"
    r"~?\s*(-?\d+(?:\.\d+)?)\s*[x×]?(?![A-Za-z0-9_]|\.\d|\s*[–—-]\s*\d|\s*[%％])",
    re.IGNORECASE,
)

_PS_SUFFIX_RE = re.compile(
    r"(?<![\d–—-])~?\s*(-?\d+(?:\.\d+)?)\s*[x×]\s*\bP/S\b",
    re.IGNORECASE,
)


class CheckedClaim(BaseModel):
    """Single ticker-metric claim extracted and verified against a snapshot row."""

    model_config = ConfigDict(extra="forbid")

    line_number: int = Field(ge=1)
    ticker: str
    metric: MetricName
    claimed_raw: str
    claimed_value: float | int
    actual_value: float | int | None = None
    tolerance: float = Field(ge=0.0)
    matched: bool
    context: str


class ClaimMismatch(BaseModel):
    """Forensic discrepancy between a Markdown metric claim and DuckDB snapshot."""

    model_config = ConfigDict(extra="forbid")

    line_number: int = Field(ge=1)
    ticker: str
    metric: MetricName
    claimed_raw: str
    claimed_value: float | int
    actual_value: float | int | None = None
    tolerance: float = Field(ge=0.0)
    delta: float | None = None
    context: str
    diagnostic: str


class VerificationReport(BaseModel):
    """Structured result of running forensic verification over a Markdown draft."""

    model_config = ConfigDict(extra="forbid")

    as_of_date: str | None = None
    checked_claims: list[CheckedClaim] = Field(default_factory=list)
    mismatches: list[ClaimMismatch] = Field(default_factory=list)
    passed: bool = True


def _is_bool_like(value: object) -> bool:
    return isinstance(value, bool) or type(value).__name__ in ("bool", "bool_")


def _clean_float(value: object) -> float | None:
    if value is None or _is_bool_like(value):
        return None
    if isinstance(value, Decimal):
        value = float(value)
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return 0.0 if num == 0.0 else num


def _clean_int(value: object) -> int | None:
    num = _clean_float(value)
    if num is None:
        return None
    return int(round(num))


def _strip_md_inline(text: str) -> str:
    """Remove inline Markdown code/emphasis markers while preserving words & numbers."""
    return text.replace("`", "").replace("*", "")


def _compile_ticker_regex(tickers: list[str]) -> re.Pattern[str] | None:
    """Compile a boundary-safe regex matching known universe tickers in uppercase."""
    if not tickers:
        return None
    # Sort longest first so 300308.SZ matches before any shorter prefix.
    ordered = sorted(set(tickers), key=lambda item: (-len(item), item))
    parts: list[str] = []
    for tk in ordered:
        if "." in tk:
            base, suffix = tk.rsplit(".", 1)
            parts.append(rf"{re.escape(base)}\.(?:{re.escape(suffix)}|{re.escape(suffix.lower())})")
        else:
            parts.append(re.escape(tk))
    joined = "|".join(parts)
    return re.compile(rf"(?<![A-Za-z0-9_.])(?P<ticker>{joined})(?![A-Za-z0-9_])")


def _find_tickers(text: str, ticker_re: re.Pattern[str]) -> list[tuple[str, int, int]]:
    matches: list[tuple[str, int, int]] = []
    for match in ticker_re.finditer(text):
        end = match.end()
        # Prevent plain ticker FOO from matching inside FOO.HK when FOO.HK is unknown.
        if "." not in match.group("ticker") and end < len(text) and text[end] == ".":
            tail = text[end + 1 :]
            if re.match(r"^[A-Za-z]{2,4}\b", tail):
                continue
        matches.append((match.group("ticker").upper(), match.start(), end))
    return matches


def _split_prose_clauses(line: str) -> list[str]:
    """Split a prose line into sentences/clauses without breaking decimals or .SZ/.HK tickers."""
    clauses = re.split(
        r"[;；。]|(?<!\b[A-Z0-9])(?<!\d)\.(?=\s+[A-Z`*\(\[\"])",
        line,
    )
    return [c for c in clauses if c.strip()]


def _segment_clause_by_tickers(
    clause: str,
    ticker_re: re.Pattern[str],
) -> list[tuple[list[str], str]]:
    """Bind text spans in a clause to their owning ticker(s)."""
    clean = _strip_md_inline(clause)
    hits = _find_tickers(clean, ticker_re)
    if not hits:
        return []

    unique_tickers = list(dict.fromkeys(tk for tk, _, _ in hits))
    if len(unique_tickers) == 1:
        return [(unique_tickers, clean)]

    # Group adjacent coordinated tickers ("PLTR, LITE, and 688256.SH all sit in D1").
    groups: list[tuple[list[str], int, int]] = []
    curr_tickers = [hits[0][0]]
    curr_start = hits[0][1]
    curr_end = hits[0][2]
    for tk, start, end in hits[1:]:
        between = clean[curr_end:start]
        if _COORDINATED_JOIN_RE.match(between):
            if tk not in curr_tickers:
                curr_tickers.append(tk)
            curr_end = end
        else:
            groups.append((curr_tickers, curr_start, curr_end))
            curr_tickers = [tk]
            curr_start = start
            curr_end = end
    groups.append((curr_tickers, curr_start, curr_end))

    if len(groups) == 1:
        return [(groups[0][0], clean)]

    segments: list[tuple[list[str], str]] = []
    for idx, (tks, g_start, _) in enumerate(groups):
        seg_start = 0 if idx == 0 else g_start
        seg_end = groups[idx + 1][1] if idx + 1 < len(groups) else len(clean)
        segments.append((tks, clean[seg_start:seg_end]))
    return segments


def _has_inequality_prefix(text: str, label_end: int, num_start: int) -> bool:
    between = text[label_end:num_start]
    return bool(re.search(r"[<>≤≥]", between))


def _extract_inline_metrics(segment: str) -> list[tuple[MetricName, str, float | int]]:
    """Extract unambiguously labeled (metric, raw_text, value) claims from cleaned text."""
    extracted: list[tuple[int, MetricName, str, float | int]] = []

    for m in _ARF_CLAIM_RE.finditer(segment):
        raw = m.group(0).strip()
        num_str = m.group(1)
        if _has_inequality_prefix(segment, m.start(), m.start(1)):
            continue
        # Guard against product version "ARF 2.0" ("In ARF 2.0, NVDA..." / "ARF 2.0 Desk").
        if num_str in ("2.0", "1.0"):
            before = segment[: m.start()]
            after = segment[m.end() :]
            if _PRODUCT_VERSION_BEFORE_RE.search(before) or _PRODUCT_VERSION_AFTER_RE.search(after):
                continue
        val = float(num_str)
        # Skip 4-digit calendar years like "ARF 2026 review".
        if 1900 <= val <= 2100 and "." not in num_str:
            continue
        # Skip explicit "+" signed deltas like "ARF +12.4".
        between = segment[m.start() : m.start(1)]
        if "+" in between:
            continue
        extracted.append((m.start(), "arf", raw, val))

    decile_spans: list[tuple[int, int]] = []
    for m in _DECILE_WORD_RE.finditer(segment):
        if _has_inequality_prefix(segment, m.start(), m.start(1)):
            continue
        decile_spans.append((m.start(), m.end()))
        extracted.append((m.start(), "decile", m.group(0).strip(), int(m.group(1))))

    for m in _DECILE_TOKEN_RE.finditer(segment):
        if any(s <= m.start() and m.end() <= e for s, e in decile_spans):
            continue
        # Skip range second-half like "D2-D4" where D4 is preceded by "-".
        prefix = segment[max(0, m.start() - 6) : m.start()]
        if re.search(r"D(?:10|[1-9])\s*[–—-]\s*$", prefix):
            continue
        extracted.append((m.start(), "decile", m.group(0).strip(), int(m.group(1))))

    roe_spans: list[tuple[int, int]] = []
    for m in _ROE_PREFIX_RE.finditer(segment):
        if _has_inequality_prefix(segment, m.start(), m.start(1)):
            continue
        between = segment[m.start() : m.start(1)]
        if "+" in between:
            continue
        roe_spans.append((m.start(), m.end()))
        extracted.append((m.start(), "roe", m.group(0).strip(), float(m.group(1))))

    for m in _ROE_SUFFIX_RE.finditer(segment):
        if any(not (m.end() <= s or m.start() >= e) for s, e in roe_spans):
            continue
        prefix = segment[max(0, m.start(1) - 16) : m.start(1)]
        if re.search(r"(?:\d\s*%?\s*[–—-]|[<>≤≥+])\s*~?\s*$", prefix):
            continue
        extracted.append((m.start(), "roe", m.group(0).strip(), float(m.group(1))))

    ps_spans: list[tuple[int, int]] = []
    for m in _PS_PREFIX_RE.finditer(segment):
        if _has_inequality_prefix(segment, m.start(), m.start(1)):
            continue
        between = segment[m.start() : m.start(1)]
        if "+" in between:
            continue
        ps_spans.append((m.start(), m.end()))
        extracted.append((m.start(), "ps_ratio", m.group(0).strip(), float(m.group(1))))

    for m in _PS_SUFFIX_RE.finditer(segment):
        if any(not (m.end() <= s or m.start() >= e) for s, e in ps_spans):
            continue
        prefix = segment[max(0, m.start(1) - 16) : m.start(1)]
        if re.search(r"(?:\d\s*[x×]?\s*[–—-]|[<>≤≥+])\s*~?\s*$", prefix):
            continue
        extracted.append((m.start(), "ps_ratio", m.group(0).strip(), float(m.group(1))))

    extracted.sort(key=lambda item: item[0])
    return [(metric, raw, val) for _, metric, raw, val in extracted]


def _split_table_cells(line: str) -> list[str]:
    stripped = line.strip()
    parts = re.split(r"(?<!\\)\|", stripped)
    if stripped.startswith("|"):
        parts = parts[1:]
    if stripped.endswith("|") and not stripped.endswith(r"\|"):
        parts = parts[:-1]
    return [p.strip() for p in parts]


def _classify_table_header(cell: str) -> MetricName | Literal["ticker"] | None:
    clean = _strip_md_inline(cell).strip()
    if not clean:
        return None
    lower = clean.lower()
    if lower in ("ticker", "symbol", "code", "代码", "股票代码"):
        return "ticker"
    if _AGG_OR_DELTA_HEADER_RE.search(clean):
        return None
    if re.match(r"^arf(?:\s+score|\s*\(.*\))?$", lower) or lower == "arf评分":
        return "arf"
    if re.match(r"^(?:arf\s+)?decile(?:\s*\(.*\))?$", lower) or lower == "分位":
        return "decile"
    if re.match(r"^(?:扣非\s*)?roe(?:\s*\(%?\)|\s*%)?$", lower):
        return "roe"
    if re.match(r"^(?:p/s|ps)(?:\s+ratio|\s*\(.*\))?$", lower) or lower == "市销率":
        return "ps_ratio"
    return None


def _parse_table_metric_cell(metric: MetricName, raw_cell: str) -> tuple[str, float | int] | None:
    clean = _strip_md_inline(raw_cell).strip()
    if clean.lower() in _PLACEHOLDER_CELLS:
        return None
    # Support "Prev → Curr" transition cells (e.g. "45.0 → 61.0" or "D6 → D4").
    if "→" in clean or "->" in clean:
        clean = re.split(r"→|->", clean)[-1].strip()
        if clean.lower() in _PLACEHOLDER_CELLS:
            return None

    if metric == "arf":
        m = re.match(r"^(?:ARF\s*[:=]?\s*)?~?\s*(-?\d+(?:\.\d+)?)$", clean, re.IGNORECASE)
        return (clean, float(m.group(1))) if m else None
    if metric == "decile":
        m = re.match(r"^(?:Decile\s*[:=]?\s*)?D?(10|[1-9])$", clean, re.IGNORECASE)
        return (clean, int(m.group(1))) if m else None
    if metric == "roe":
        m = re.match(r"^(?:ROE\s*[:=]?\s*)?~?\s*(-?\d+(?:\.\d+)?)\s*%?$", clean, re.IGNORECASE)
        return (clean, float(m.group(1))) if m else None
    if metric == "ps_ratio":
        m = re.match(r"^(?:P/S\s*[:=]?\s*)?~?\s*(-?\d+(?:\.\d+)?)\s*[x×]?$", clean, re.IGNORECASE)
        return (clean, float(m.group(1))) if m else None
    return None


def _evaluate_single_claim(
    *,
    line_number: int,
    ticker: str,
    metric: MetricName,
    claimed_raw: str,
    claimed_value: float | int,
    row: dict[str, Any],
    context: str,
    arf_tol: float,
    ratio_tol: float,
    roe_pct_tol: float,
) -> tuple[CheckedClaim, ClaimMismatch | None]:
    trimmed_ctx = context.strip()
    if len(trimmed_ctx) > 180:
        trimmed_ctx = trimmed_ctx[:177] + "..."

    if metric == "arf":
        actual = _clean_float(row.get("arf"))
        tol = arf_tol
        label = "ARF"
        unit = ""
    elif metric == "decile":
        actual = _clean_int(row.get("decile"))
        tol = 0.0
        label = "Decile"
        unit = ""
    elif metric == "roe":
        raw_roe = _clean_float(row.get("roe"))
        actual = round(raw_roe * 100.0, 4) if raw_roe is not None else None
        tol = roe_pct_tol
        label = "ROE"
        unit = "%"
    else:
        actual = _clean_float(row.get("ps_ratio"))
        tol = ratio_tol
        label = "P/S"
        unit = "x"

    if actual is None:
        checked = CheckedClaim(
            line_number=line_number,
            ticker=ticker,
            metric=metric,
            claimed_raw=claimed_raw,
            claimed_value=claimed_value,
            actual_value=None,
            tolerance=tol,
            matched=False,
            context=trimmed_ctx,
        )
        mismatch = ClaimMismatch(
            line_number=line_number,
            ticker=ticker,
            metric=metric,
            claimed_raw=claimed_raw,
            claimed_value=claimed_value,
            actual_value=None,
            tolerance=tol,
            delta=None,
            context=trimmed_ctx,
            diagnostic=(
                f"Line {line_number} [{ticker} {label}]: claimed {claimed_raw!r}, "
                f"but {metric} is NULL/missing in arf.db snapshot — remove ungrounded number."
            ),
        )
        return checked, mismatch

    if metric == "decile":
        matched = int(claimed_value) == int(actual)
        delta = float(int(claimed_value) - int(actual))
        expected_disp = f"D{int(actual)}"
        claimed_disp = f"D{int(claimed_value)}"
        tol_disp = "exact match required"
    else:
        delta = round(float(claimed_value) - float(actual), 4)
        matched = abs(float(claimed_value) - float(actual)) <= tol + 1e-9
        expected_disp = f"{float(actual):.2f}{unit}"
        claimed_disp = f"{float(claimed_value):.2f}{unit}"
        tol_disp = f"tol ±{tol}{unit if unit == '%' else ''}"

    checked = CheckedClaim(
        line_number=line_number,
        ticker=ticker,
        metric=metric,
        claimed_raw=claimed_raw,
        claimed_value=claimed_value,
        actual_value=actual,
        tolerance=tol,
        matched=matched,
        context=trimmed_ctx,
    )
    if matched:
        return checked, None

    mismatch = ClaimMismatch(
        line_number=line_number,
        ticker=ticker,
        metric=metric,
        claimed_raw=claimed_raw,
        claimed_value=claimed_value,
        actual_value=actual,
        tolerance=tol,
        delta=delta,
        context=trimmed_ctx,
        diagnostic=(
            f"Line {line_number} [{ticker} {label}]: claimed {claimed_disp} ({claimed_raw!r}), "
            f"snapshot has {expected_disp} (delta {delta:+.2f}, {tol_disp}). "
            f"Update draft to {expected_disp}."
        ),
    )
    return checked, mismatch


def verify_markdown_claims(
    markdown_text: str,
    snapshot_rows: list[dict[str, Any]],
    *,
    arf_tol: float = 0.6,
    ratio_tol: float = 1.5,
    roe_pct_tol: float = 2.0,
) -> VerificationReport:
    """Verify explicit ticker ARF, Decile, ROE, and P/S claims in Markdown against snapshot rows."""
    by_ticker: dict[str, dict[str, Any]] = {}
    as_of_dates: set[str] = set()
    for row in snapshot_rows:
        raw_tk = row.get("ticker")
        if raw_tk is None:
            continue
        tk = str(raw_tk).strip().upper()
        if not tk:
            continue
        by_ticker[tk] = row
        raw_date = row.get("as_of_date")
        if raw_date is not None and str(raw_date).strip():
            as_of_dates.add(
                raw_date.isoformat() if isinstance(raw_date, date) else str(raw_date).strip()[:10]
            )

    resolved_as_of = next(iter(as_of_dates)) if len(as_of_dates) == 1 else None
    ticker_re = _compile_ticker_regex(list(by_ticker.keys()))
    if ticker_re is None or not markdown_text.strip():
        return VerificationReport(as_of_date=resolved_as_of, passed=True)

    lines = markdown_text.splitlines()
    checked_claims: list[CheckedClaim] = []
    mismatches: list[ClaimMismatch] = []

    in_fence = False
    active_tickers: list[str] = []
    idx = 0
    total = len(lines)

    # Skip leading YAML frontmatter if present.
    if total > 0 and lines[0].strip() == "---":
        for end_fm in range(1, total):
            if lines[end_fm].strip() == "---":
                idx = end_fm + 1
                break

    while idx < total:
        raw_line = lines[idx]
        if _FENCE_RE.match(raw_line):
            in_fence = not in_fence
            active_tickers = []
            idx += 1
            continue
        if in_fence or not raw_line.strip():
            active_tickers = []
            idx += 1
            continue
        stripped_line = raw_line.strip()
        if re.match(r"^(?:#{1,6}\s+|[-*_]{3,}$)", stripped_line):
            # Headings and thematic breaks reset prior paragraph context,
            # though a heading itself can still carry inline ticker claims.
            active_tickers = []

        # Detect Markdown pipe table header + separator row.
        if (
            "|" in raw_line
            and idx + 1 < total
            and _TABLE_SEP_RE.match(lines[idx + 1])
        ):
            active_tickers = []
            headers = _split_table_cells(raw_line)
            col_roles = [_classify_table_header(h) for h in headers]
            idx += 2
            while idx < total and "|" in lines[idx] and lines[idx].strip():
                if _FENCE_RE.match(lines[idx]):
                    break
                row_line = lines[idx]
                line_no = idx + 1
                cells = _split_table_cells(row_line)

                # Identify primary ticker for this table row.
                row_ticker: str | None = None
                for c_idx, cell in enumerate(cells):
                    role = col_roles[c_idx] if c_idx < len(col_roles) else None
                    if role == "ticker":
                        hits = _find_tickers(_strip_md_inline(cell), ticker_re)
                        if len(hits) == 1:
                            row_ticker = hits[0][0]
                            break
                if row_ticker is None:
                    non_metric_text = " | ".join(
                        cell
                        for c_idx, cell in enumerate(cells)
                        if (col_roles[c_idx] if c_idx < len(col_roles) else None)
                        not in ("arf", "decile", "roe", "ps_ratio")
                    )
                    unique_hits = list(
                        dict.fromkeys(
                            tk for tk, _, _ in _find_tickers(_strip_md_inline(non_metric_text), ticker_re)
                        )
                    )
                    if len(unique_hits) == 1:
                        row_ticker = unique_hits[0]

                for c_idx, cell in enumerate(cells):
                    role = col_roles[c_idx] if c_idx < len(col_roles) else None
                    if role in ("arf", "decile", "roe", "ps_ratio"):
                        if row_ticker is None:
                            continue
                        parsed = _parse_table_metric_cell(role, cell)
                        if parsed is None:
                            continue
                        claimed_raw, claimed_val = parsed
                        checked, mismatch = _evaluate_single_claim(
                            line_number=line_no,
                            ticker=row_ticker,
                            metric=role,
                            claimed_raw=claimed_raw,
                            claimed_value=claimed_val,
                            row=by_ticker[row_ticker],
                            context=row_line,
                            arf_tol=arf_tol,
                            ratio_tol=ratio_tol,
                            roe_pct_tol=roe_pct_tol,
                        )
                        checked_claims.append(checked)
                        if mismatch is not None:
                            mismatches.append(mismatch)
                    elif role != "ticker" and cell.strip():
                        clean_cell = _strip_md_inline(cell)
                        cell_hits = _find_tickers(clean_cell, ticker_re)
                        if cell_hits:
                            for clause in _split_prose_clauses(cell):
                                for tks, seg in _segment_clause_by_tickers(clause, ticker_re):
                                    for metric, c_raw, c_val in _extract_inline_metrics(seg):
                                        for tk in tks:
                                            checked, mismatch = _evaluate_single_claim(
                                                line_number=line_no,
                                                ticker=tk,
                                                metric=metric,
                                                claimed_raw=c_raw,
                                                claimed_value=c_val,
                                                row=by_ticker[tk],
                                                context=row_line,
                                                arf_tol=arf_tol,
                                                ratio_tol=ratio_tol,
                                                roe_pct_tol=roe_pct_tol,
                                            )
                                            checked_claims.append(checked)
                                            if mismatch is not None:
                                                mismatches.append(mismatch)
                        elif row_ticker is not None:
                            for metric, c_raw, c_val in _extract_inline_metrics(clean_cell):
                                checked, mismatch = _evaluate_single_claim(
                                    line_number=line_no,
                                    ticker=row_ticker,
                                    metric=metric,
                                    claimed_raw=c_raw,
                                    claimed_value=c_val,
                                    row=by_ticker[row_ticker],
                                    context=row_line,
                                    arf_tol=arf_tol,
                                    ratio_tol=ratio_tol,
                                    roe_pct_tol=roe_pct_tol,
                                )
                                checked_claims.append(checked)
                                if mismatch is not None:
                                    mismatches.append(mismatch)
                idx += 1
            continue

        # Prose / bullet line — carry single-ticker subject across adjacent
        # sentences within the same paragraph so follow-up metric sentences
        # (e.g. "NVDA is expensive. ARF 88.5 and D1.") are verified too.
        line_no = idx + 1
        for clause in _split_prose_clauses(raw_line):
            segments = _segment_clause_by_tickers(clause, ticker_re)
            if segments:
                for tks, seg in segments:
                    for metric, c_raw, c_val in _extract_inline_metrics(seg):
                        for tk in tks:
                            checked, mismatch = _evaluate_single_claim(
                                line_number=line_no,
                                ticker=tk,
                                metric=metric,
                                claimed_raw=c_raw,
                                claimed_value=c_val,
                                row=by_ticker[tk],
                                context=raw_line,
                                arf_tol=arf_tol,
                                ratio_tol=ratio_tol,
                                roe_pct_tol=roe_pct_tol,
                            )
                            checked_claims.append(checked)
                            if mismatch is not None:
                                mismatches.append(mismatch)
                # Retain active ticker only when the clause ended on an
                # unambiguous single ticker subject (or coordinated pair).
                last_tks = segments[-1][0]
                active_tickers = list(last_tks) if len(last_tks) == 1 else []
            elif len(active_tickers) == 1:
                tk = active_tickers[0]
                for metric, c_raw, c_val in _extract_inline_metrics(_strip_md_inline(clause)):
                    checked, mismatch = _evaluate_single_claim(
                        line_number=line_no,
                        ticker=tk,
                        metric=metric,
                        claimed_raw=c_raw,
                        claimed_value=c_val,
                        row=by_ticker[tk],
                        context=raw_line,
                        arf_tol=arf_tol,
                        ratio_tol=ratio_tol,
                        roe_pct_tol=roe_pct_tol,
                    )
                    checked_claims.append(checked)
                    if mismatch is not None:
                        mismatches.append(mismatch)
        idx += 1

    return VerificationReport(
        as_of_date=resolved_as_of,
        checked_claims=checked_claims,
        mismatches=mismatches,
        passed=len(mismatches) == 0,
    )


def load_snapshot_rows(
    db_path: Path,
    as_of: date | None = None,
) -> tuple[date, list[dict[str, Any]]]:
    """Load read-only snapshot rows for *as_of* (or latest date) from DuckDB."""
    if not db_path.exists():
        raise FileNotFoundError(
            f"DuckDB database not found at {db_path}. "
            "Run `python scripts/sync_cloud_data.py --source gcs` first."
        )
    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        latest_row = conn.execute("SELECT MAX(as_of_date) FROM snapshots").fetchone()
        latest = latest_row[0] if latest_row is not None else None
        if latest is None:
            raise ValueError(f"No snapshot rows exist in {db_path} (`snapshots` view is empty).")

        target = as_of or latest
        if as_of is not None:
            exists = conn.execute(
                "SELECT 1 FROM snapshots WHERE as_of_date = ? LIMIT 1",
                [target],
            ).fetchone()
            if exists is None:
                raise ValueError(
                    f"No snapshot found for --as-of {target.isoformat()} in {db_path} "
                    f"(latest available as_of_date is {latest.isoformat()})."
                )

        cursor = conn.execute(
            """
            SELECT ticker, as_of_date, arf, decile, roe, ps_ratio
            FROM snapshots
            WHERE as_of_date = ?
            ORDER BY ticker
            """,
            [target],
        )
        cols = [desc[0] for desc in cursor.description]
        rows = [dict(zip(cols, rec, strict=True)) for rec in cursor.fetchall()]
    finally:
        conn.close()
    return target, rows


def _format_text_report(draft_path: Path, report: VerificationReport) -> str:
    status = "PASS" if report.passed else "FAIL"
    as_of_label = report.as_of_date or "unspecified"
    lines = [
        f"[{status}] Forensic Memo Numeric Verification — {draft_path} (as-of {as_of_label})",
        f"Checked claims: {len(report.checked_claims)} | Mismatches: {len(report.mismatches)}",
    ]
    if not report.passed:
        lines.append("")
        lines.append("Directive Mismatch Diagnostics (fix draft against arf.db before publishing):")
        for item in report.mismatches:
            lines.append(f"  - {item.diagnostic}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Forensically verify Markdown memo ARF/Decile/ROE/P/S claims against arf.db."
    )
    parser.add_argument(
        "--draft",
        type=Path,
        required=True,
        help="Path to the Markdown memo or WeChat draft to verify.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("data/arf.db"),
        help="Path to ARF DuckDB database (default: data/arf.db).",
    )
    parser.add_argument(
        "--as-of",
        type=date.fromisoformat,
        default=None,
        help="Snapshot as-of date (YYYY-MM-DD); defaults to latest snapshot in --db.",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=("text", "json"),
        default="text",
        help="Output format: human-readable text or structured JSON.",
    )
    parser.add_argument("--arf-tol", type=float, default=0.6)
    parser.add_argument("--ratio-tol", type=float, default=1.5)
    parser.add_argument("--roe-pct-tol", type=float, default=2.0)
    args = parser.parse_args(argv)

    if not args.draft.exists():
        print(f"error: draft file not found at {args.draft}", file=sys.stderr)
        return 1

    try:
        resolved_date, rows = load_snapshot_rows(args.db, as_of=args.as_of)
    except (FileNotFoundError, ValueError, duckdb.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    markdown_text = args.draft.read_text(encoding="utf-8")
    report = verify_markdown_claims(
        markdown_text,
        rows,
        arf_tol=args.arf_tol,
        ratio_tol=args.ratio_tol,
        roe_pct_tol=args.roe_pct_tol,
    )
    if report.as_of_date is None:
        report = report.model_copy(update={"as_of_date": resolved_date.isoformat()})

    if args.output_format == "json":
        print(json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2))
    else:
        stream = sys.stdout if report.passed else sys.stderr
        print(_format_text_report(args.draft, report), file=stream)

    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
