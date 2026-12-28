"""Tests for scripts/publish_cio_book.py and the GCS publish → load round trip."""
from __future__ import annotations

from pathlib import Path

from arf.cio_book import book_held_tickers, load_cio_book, reset_cio_book_cache
from scripts import publish_cio_book
from tests.gcs_fakes import install_fake_bucket

BOOK_YAML = """schema_version: 1
holdings:
  - ticker: nvda
    leg: US
"""


def test_dry_run_validates_without_upload(tmp_path: Path, monkeypatch):
    book = tmp_path / "cio_book.yaml"
    book.write_text(BOOK_YAML, encoding="utf-8")
    calls: list[tuple] = []
    monkeypatch.setattr(
        publish_cio_book.storage,
        "upload_bytes",
        lambda *a, **k: calls.append((a, k)) or 1,
    )
    assert publish_cio_book.main(["--path", str(book), "--dry-run"]) == 0
    assert calls == []


def test_invalid_book_refuses_upload(tmp_path: Path, monkeypatch):
    book = tmp_path / "cio_book.yaml"
    book.write_text(
        "schema_version: 1\nholdings:\n  - ticker: nvda\n    cost_basis: -5\n",
        encoding="utf-8",
    )
    calls: list[tuple] = []
    monkeypatch.setattr(
        publish_cio_book.storage,
        "upload_bytes",
        lambda *a, **k: calls.append((a, k)) or 1,
    )
    assert publish_cio_book.main(["--path", str(book)]) == 1
    assert calls == []


def test_missing_file_returns_2(tmp_path: Path):
    assert publish_cio_book.main(["--path", str(tmp_path / "nope.yaml")]) == 2


def test_publish_uploads_bytes_with_expected_object(tmp_path: Path, monkeypatch):
    book = tmp_path / "cio_book.yaml"
    book.write_text(BOOK_YAML, encoding="utf-8")
    monkeypatch.setenv("GCS_BUCKET", "custom-bucket")
    monkeypatch.setenv("CIO_BOOK_GCS_OBJECT", "custom/book.yaml")
    captured: dict = {}

    def _fake_upload(object_name, data, **kwargs):
        captured["object_name"] = object_name
        captured["data"] = data
        captured["kwargs"] = kwargs
        return 9

    monkeypatch.setattr(publish_cio_book.storage, "upload_bytes", _fake_upload)
    assert publish_cio_book.main(["--path", str(book)]) == 0
    assert captured["object_name"] == "custom/book.yaml"
    assert captured["data"] == book.read_bytes()
    assert captured["kwargs"]["bucket_name"] == "custom-bucket"
    assert captured["kwargs"]["content_type"] == "application/yaml"


def test_publish_roundtrip_is_picked_up_by_gcs_loader(tmp_path: Path, monkeypatch):
    """Publishing through the real storage path updates what load_cio_book() serves."""
    import tempfile

    store: dict = {}
    install_fake_bucket(monkeypatch, store)
    monkeypatch.setenv("DATA_SOURCE", "gcs")
    monkeypatch.setenv("GCS_BUCKET", "test-bucket")
    for key in ("OUTPUT_TARGET", "GCS_HMAC_KEY", "GCS_HMAC_SECRET", "CIO_BOOK_GCS_OBJECT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    reset_cio_book_cache()

    # Nothing published yet -> baked default book.
    baked = load_cio_book()
    assert baked is not None
    assert len(baked.portfolios) == 2

    book = tmp_path / "cio_book.yaml"
    book.write_text(BOOK_YAML, encoding="utf-8")
    assert publish_cio_book.main(["--path", str(book), "--bucket", "test-bucket"]) == 0

    published = load_cio_book()
    assert published is not None
    assert book_held_tickers(published) == ["NVDA"]
    assert len(published.portfolios) == 0
    reset_cio_book_cache()


def test_is_git_dirty_outside_repo_is_false(tmp_path: Path):
    assert publish_cio_book.is_git_dirty(tmp_path / "not_tracked.yaml") is False
