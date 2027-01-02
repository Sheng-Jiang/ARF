"""Deterministic 5-Stage WriteGate CLI for 10-Point Diligence Scorecards (arf-diligence).

Subcommands:
- `arf-diligence list`: Inspect scorecard templates, criterion IDs, and weights.
- `arf-diligence plan`: Deterministically score a target outside any LLM, attach
  read-only `arf.db` quantitative context, and emit `.dd.json` + `.dd.md` without
  mutating `arf.db`.
- `arf-diligence apply`: Verify SHA-256 digest & Pydantic schema, persist into
  `diligence_assessments` in `arf.db`, and optionally upload `arf.db` to GCS.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
import yaml
from pydantic import ValidationError

from arf import storage
from arf.db import init_db, save_diligence_assessment
from arf.diligence import (
    CRITICAL_VETO_MIN_WEIGHT,
    DEFAULT_SKILLS_DIR,
    DiligenceAssessment,
    evaluate_scorecard,
    extract_snapshot_quant_context,
    load_scorecards,
    render_diligence_memo_markdown,
)


def _canonical_assessment_sha256(assessment: DiligenceAssessment) -> str:
    payload = assessment.model_dump(mode="json")
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)


def _load_json_or_file_mapping(raw: str, flag_name: str) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("@"):
        file_path = Path(text[1:].strip())
        if not file_path.exists():
            raise ValueError(f"{flag_name} file not found: {file_path}")
        content = file_path.read_text(encoding="utf-8")
        if file_path.suffix.lower() in (".yaml", ".yml"):
            parsed = yaml.safe_load(content)
        else:
            parsed = json.loads(content)
    else:
        parsed = json.loads(text)

    if not isinstance(parsed, dict):
        raise ValueError(f"{flag_name} must decode to a JSON/YAML object mapping criterion_id -> value.")
    return parsed


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", value.strip().lower()).strip("_")
    return cleaned or "target"


# ── Subcommand 1: list ────────────────────────────────────────────────────────


def cmd_list(args: argparse.Namespace) -> int:
    try:
        cards = load_scorecards(args.skills)
    except (ValidationError, ValueError, OSError, yaml.YAMLError) as exc:
        print(f"error: unable to load scorecards from {args.skills}: {exc}", file=sys.stderr)
        return 1

    items: list[dict[str, Any]] = []
    for card_id in sorted(cards):
        card = cards[card_id]
        items.append({
            "id": card.id,
            "name": card.name,
            "purpose": card.purpose,
            "version": card.version,
            "scoring_scale": card.scoring_scale,
            "criteria": [
                {
                    "id": c.id,
                    "criterion": c.criterion,
                    "weight": c.weight,
                    "critical_veto_eligible": c.weight >= CRITICAL_VETO_MIN_WEIGHT - 1e-9,
                    "guidance": c.guidance,
                }
                for c in card.criteria
            ],
        })

    if args.format == "json":
        print(json.dumps({"scorecards": items}, ensure_ascii=False, indent=2))
        return 0

    lines: list[str] = []
    for entry in items:
        lines.extend([
            f"=== {entry['id']} — {entry['name']} (v{entry['version']}, scale {entry['scoring_scale']}) ===",
            f"  Purpose: {entry['purpose']}",
            "  Criteria (10):",
        ])
        for c in entry["criteria"]:
            veto_tag = " [VETO >=12% if <=3.0]" if c["critical_veto_eligible"] else ""
            lines.append(
                f"    - {c['id']:<30} {c['weight'] * 100:5.1f}%  {c['criterion']}{veto_tag}"
            )
        lines.append("")
    print("\n".join(lines).rstrip())
    return 0


# ── Subcommand 2: plan ────────────────────────────────────────────────────────


def cmd_plan(args: argparse.Namespace) -> int:
    try:
        cards = load_scorecards(args.skills)
    except (ValidationError, ValueError, OSError, yaml.YAMLError) as exc:
        print(f"error: unable to load scorecards from {args.skills}: {exc}", file=sys.stderr)
        return 1

    card = cards.get(args.scorecard)
    if card is None:
        avail = ", ".join(sorted(cards))
        print(
            f"error: unknown scorecard {args.scorecard!r}. Available scorecards: {avail}",
            file=sys.stderr,
        )
        return 1

    try:
        raw_scores = _load_json_or_file_mapping(args.scores, "--scores")
        notes_map = (
            {str(k): str(v) for k, v in _load_json_or_file_mapping(args.notes, "--notes").items()}
            if args.notes
            else None
        )
    except (ValueError, json.JSONDecodeError, yaml.YAMLError, OSError) as exc:
        print(f"error: invalid --scores / --notes payload: {exc}", file=sys.stderr)
        return 1

    resolved_as_of: date | None = date.fromisoformat(args.as_of) if args.as_of else None
    quant_context: dict[str, object] = {}
    if args.db.exists():
        conn = duckdb.connect(str(args.db), read_only=True)
        try:
            if resolved_as_of is None:
                try:
                    row = conn.execute("SELECT MAX(as_of_date) FROM snapshots").fetchone()
                    if row and row[0] is not None:
                        raw_d = row[0]
                        resolved_as_of = raw_d.date() if isinstance(raw_d, pd.Timestamp) else raw_d
                except duckdb.Error:
                    pass
            if args.ticker:
                quant_context = extract_snapshot_quant_context(
                    conn, args.ticker, as_of_date=resolved_as_of
                )
        finally:
            conn.close()

    as_of = resolved_as_of or date.today()

    try:
        assessment = evaluate_scorecard(
            card,
            target_name=args.target,
            scores=raw_scores,  # type: ignore[arg-type]
            notes=notes_map,
            ticker=args.ticker,
            as_of_date=as_of,
            evaluator=args.evaluator,
            quant_context=quant_context,
            executive_summary=args.summary or "",
        )
    except ValueError as exc:
        print(f"error: scorecard evaluation failed: {exc}", file=sys.stderr)
        return 1

    digest = _canonical_assessment_sha256(assessment)
    slug = _slugify(args.ticker or args.target)
    out_path: Path = (
        args.out
        if args.out is not None
        else Path("data/proposals") / f"{card.id}_{slug}_{as_of.isoformat()}.dd.json"
    )
    md_path = out_path.with_suffix(".md")

    envelope = {
        "schema_version": 1,
        "staged_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "assessment_sha256": digest,
        "assessment": assessment.model_dump(mode="json"),
    }
    memo_md = render_diligence_memo_markdown(assessment)

    _atomic_write_text(out_path, json.dumps(envelope, ensure_ascii=False, indent=2) + "\n")
    _atomic_write_text(md_path, memo_md)

    print(
        f"Staged diligence assessment: {assessment.verdict} "
        f"({assessment.weighted_score:.2f}/10.00, vetoes={len(assessment.critical_vetoes)})"
    )
    print(f"  JSON: {out_path}")
    print(f"  Memo: {md_path}")
    return 0


# ── Subcommand 3: apply ───────────────────────────────────────────────────────


def cmd_apply(args: argparse.Namespace) -> int:
    plan_path: Path = args.plan_path
    if not plan_path.exists():
        print(f"error: diligence plan file not found: {plan_path}", file=sys.stderr)
        return 1

    try:
        raw = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: unable to read JSON from {plan_path}: {exc}", file=sys.stderr)
        return 1

    if not isinstance(raw, dict):
        print(f"error: {plan_path} must contain a JSON object.", file=sys.stderr)
        return 1

    if "assessment" not in raw or not isinstance(raw.get("assessment"), dict):
        print(
            f"error: {plan_path} is not a staged diligence plan envelope "
            "(missing 'assessment' object). Generate it with `arf-diligence plan`.",
            file=sys.stderr,
        )
        return 1

    expected_digest = raw.get("assessment_sha256")
    if not isinstance(expected_digest, str) or not expected_digest.strip():
        print(
            f"error: {plan_path} is missing required 'assessment_sha256' integrity digest. "
            "Re-run `arf-diligence plan` to produce a verified WriteGate envelope.",
            file=sys.stderr,
        )
        return 1

    assessment_raw = raw["assessment"]

    try:
        assessment = DiligenceAssessment.model_validate(assessment_raw)
    except ValidationError as exc:
        print(f"error: DiligenceAssessment validation failed:\n{exc}", file=sys.stderr)
        return 1

    actual_digest = _canonical_assessment_sha256(assessment)
    if expected_digest.strip() != actual_digest:
        print(
            f"error: assessment_sha256 mismatch on {plan_path}!\n"
            f"  expected: {expected_digest}\n"
            f"  actual:   {actual_digest}\n"
            "Staged payload was modified outside `arf-diligence plan`; re-run `arf-diligence plan`.",
            file=sys.stderr,
        )
        return 1

    db_path: Path = args.db
    conn = init_db(db_path)
    try:
        assessment_id = save_diligence_assessment(
            conn,
            assessment,
            assessment_id=args.assessment_id,
        )
    finally:
        conn.close()

    print(
        f"Archived diligence assessment {assessment_id} -> {db_path} "
        f"({assessment.verdict}, {assessment.weighted_score:.2f}/10.00)"
    )

    if args.upload_gcs and storage.is_gcs_mode():
        try:
            storage.upload_db(db_path)
        except Exception as exc:  # noqa: BLE001
            print(
                f"error: saved locally as {assessment_id}, but GCS upload_db failed: {exc}",
                file=sys.stderr,
            )
            return 1
        print(f"Uploaded {db_path} -> GCS")

    return 0


# ── CLI Parser ────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="arf-diligence",
        description="Deterministic 5-Stage WriteGate CLI for 10-Point Diligence Scorecards.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List available 10-point scorecards, criterion IDs, and weights.")
    p_list.add_argument("--skills", type=Path, default=DEFAULT_SKILLS_DIR, help="Scorecards YAML directory.")
    p_list.add_argument("--format", choices=["table", "json"], default="table")

    p_plan = sub.add_parser(
        "plan",
        help="Deterministically evaluate a 10-point scorecard and stage .dd.json + .dd.md without mutating arf.db.",
    )
    p_plan.add_argument("--scorecard", required=True, help="Scorecard ID (e.g. wrapper_red_flag_audit).")
    p_plan.add_argument("--target", required=True, help="Target company or asset name.")
    p_plan.add_argument("--ticker", default=None, help="Optional ticker for arf.db quant_context lookup.")
    p_plan.add_argument("--scores", required=True, help="Criterion scores as inline JSON or @path/to/scores.json.")
    p_plan.add_argument("--notes", default=None, help="Optional evidence notes as inline JSON or @path/to/notes.json.")
    p_plan.add_argument("--summary", default="", help="Optional executive summary.")
    p_plan.add_argument("--evaluator", default="ARF 2.0 Intelligence Desk", help="Evaluator attribution.")
    p_plan.add_argument("--as-of", default=None, help="Assessment date (YYYY-MM-DD).")
    p_plan.add_argument("--skills", type=Path, default=DEFAULT_SKILLS_DIR, help="Scorecards YAML directory.")
    p_plan.add_argument("--db", type=Path, default=Path("data/arf.db"), help="Path to DuckDB for read-only quant context.")
    p_plan.add_argument("--out", type=Path, default=None, help="Output .dd.json path.")

    p_apply = sub.add_parser(
        "apply",
        help="Validate staged .dd.json and append to diligence_assessments in arf.db.",
    )
    p_apply.add_argument("plan_path", type=Path, help="Path to staged .dd.json file.")
    p_apply.add_argument("--db", type=Path, default=Path("data/arf.db"), help="Path to DuckDB.")
    p_apply.add_argument("--assessment-id", default=None, help="Optional custom assessment_id.")
    p_apply.add_argument(
        "--upload-gcs",
        action="store_true",
        help="Upload arf.db to GCS when running in GCS mode.",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "list":
        return cmd_list(args)
    if args.command == "plan":
        return cmd_plan(args)
    if args.command == "apply":
        return cmd_apply(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
