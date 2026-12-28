"""Publish config/cio_book.yaml to GCS so portfolio rotations ship without an image deploy.

The webapp and pipeline images bake a copy of ``config/cio_book.yaml`` as an
offline fallback, but in GCS mode they load the *published* object
(``gs://<bucket>/config/cio_book.yaml``, overridable via ``CIO_BOOK_GCS_OBJECT``)
first, cached per object generation. Publishing a new object therefore takes
effect on the next load with no Cloud Build, no image rebuild, and no service
restart.

Git stays the source of truth: edit ``config/cio_book.yaml``, commit it, then run
this script. The file is validated with the same strict loader the app and
pipeline use (ledger invariants, trade-log reconciliation, cross-currency FX
rules) and is never uploaded if it fails validation.

Usage:
    python scripts/publish_cio_book.py --dry-run   # validate + show summary only
    python scripts/publish_cio_book.py             # validate + upload to GCS

Auth: same as the rest of the repo's GCS tooling — Application Default
Credentials (``gcloud auth application-default login``) or GCS HMAC credentials
in ``GCS_HMAC_KEY`` / ``GCS_HMAC_SECRET``. Bucket defaults to ``GCS_BUCKET`` or
``arf-data-ai-rf``; override with ``--bucket``.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from arf import storage
from arf.cio_book import CIOBook, load_cio_book

DEFAULT_BUCKET = "arf-data-ai-rf"
DEFAULT_OBJECT = "config/cio_book.yaml"
DEFAULT_PATH = Path(__file__).resolve().parents[1] / "config" / "cio_book.yaml"


def summarize(book: CIOBook) -> str:
    """Short human-readable summary of what the book contains."""
    lines: list[str] = []
    for portfolio in book.portfolios:
        lines.append(
            f"  {portfolio.id} ({portfolio.currency}): {len(portfolio.holdings)} holdings · "
            f"cash {portfolio.cash_reserve:,.2f} · realized {portfolio.realized_pnl:,.2f} · "
            f"{len(portfolio.trade_log)} trade(s)"
        )
    lines.append(
        f"  top-level holdings: {len(book.holdings)} · watchlist: {len(book.watchlist)}"
    )
    return "\n".join(lines)


def is_git_dirty(path: Path) -> bool:
    """True when *path* has uncommitted changes; False when clean or git is unavailable."""
    repo_root = Path(__file__).resolve().parents[1]
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain", "--", str(path.resolve())],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False
    return bool(result.stdout.strip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate and publish config/cio_book.yaml to GCS (no redeploy needed)."
    )
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_PATH,
        help=f"Local CIO book YAML to publish (default: {DEFAULT_PATH})",
    )
    parser.add_argument(
        "--bucket",
        default=os.getenv("GCS_BUCKET", "").strip() or DEFAULT_BUCKET,
        help=f"GCS bucket (default: $GCS_BUCKET or {DEFAULT_BUCKET})",
    )
    parser.add_argument(
        "--object",
        dest="object_name",
        default=os.getenv("CIO_BOOK_GCS_OBJECT", "").strip() or DEFAULT_OBJECT,
        help=f"GCS object key (default: $CIO_BOOK_GCS_OBJECT or {DEFAULT_OBJECT})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and print the summary without uploading",
    )
    args = parser.parse_args(argv)

    path: Path = args.path
    if not path.exists():
        print(f"error: {path} not found", file=sys.stderr)
        return 2

    try:
        book = load_cio_book(path)
    except Exception as exc:  # ValidationError / ValueError / YAMLError
        print(f"error: {path} failed validation — not published:\n{exc}", file=sys.stderr)
        return 1
    if book is None:
        print(f"error: {path} could not be loaded", file=sys.stderr)
        return 2

    print(f"Validated {path}:")
    print(summarize(book))

    if is_git_dirty(path):
        print(
            "warning: this file has uncommitted changes — commit it so git stays the source of truth",
            file=sys.stderr,
        )

    if args.dry_run:
        print(f"dry-run: would upload {path} -> gs://{args.bucket}/{args.object_name}")
        return 0

    data = path.read_bytes()
    try:
        generation = storage.upload_bytes(
            args.object_name,
            data,
            content_type="application/yaml",
            cache_control="no-store",
            bucket_name=args.bucket,
        )
    except Exception as exc:  # noqa: BLE001 — report every upload failure clearly
        print(f"error: upload to gs://{args.bucket}/{args.object_name} failed: {exc}", file=sys.stderr)
        return 1

    print(
        f"Published gs://{args.bucket}/{args.object_name} (gen={generation}). "
        "The webapp and pipeline pick it up on their next CIO book load — no redeploy needed."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
