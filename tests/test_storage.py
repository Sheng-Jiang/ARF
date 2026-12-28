"""Unit tests for GCS storage helpers and HMAC interoperability."""
from unittest.mock import MagicMock, patch

import pytest

from arf import storage


@pytest.fixture(autouse=True)
def _reset_env(monkeypatch):
    for key in (
        "OUTPUT_TARGET",
        "DATA_SOURCE",
        "GCS_BUCKET",
        "GCS_DB_OBJECT",
        "GCS_PREFIX",
        "GCS_HMAC_KEY",
        "GCS_HMAC_SECRET",
        "GCS_ACCESS_KEY",
        "GCS_SECRET_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    storage.reset_downloaded_generations()


def test_is_gcs_mode(monkeypatch):
    assert not storage.is_gcs_mode()
    monkeypatch.setenv("OUTPUT_TARGET", "gcs")
    assert storage.is_gcs_mode()
    monkeypatch.setenv("OUTPUT_TARGET", "local")
    monkeypatch.setenv("DATA_SOURCE", "gcs")
    assert storage.is_gcs_mode()


def test_get_hmac_credentials(monkeypatch):
    assert storage._get_hmac_credentials() is None

    monkeypatch.setenv("GCS_HMAC_KEY", "test-key")
    monkeypatch.setenv("GCS_HMAC_SECRET", "test-secret")
    assert storage._get_hmac_credentials() == ("test-key", "test-secret")

    # Ambient AWS credentials must not silently select the GCS HMAC path.
    monkeypatch.delenv("GCS_HMAC_KEY")
    monkeypatch.delenv("GCS_HMAC_SECRET")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "aws-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    assert storage._get_hmac_credentials() is None


def test_hmac_headers(monkeypatch):
    monkeypatch.setenv("GCS_HMAC_KEY", "my-key")
    monkeypatch.setenv("GCS_HMAC_SECRET", "my-secret")
    headers = storage._hmac_headers("GET", "test-bucket", "test-obj")
    assert "Authorization" in headers
    assert headers["Authorization"].startswith("AWS my-key:")
    assert "Date" in headers


def test_download_db_hmac(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTPUT_TARGET", "gcs")
    monkeypatch.setenv("GCS_BUCKET", "test-bucket")
    monkeypatch.setenv("GCS_HMAC_KEY", "my-key")
    monkeypatch.setenv("GCS_HMAC_SECRET", "my-secret")

    local_db = tmp_path / "arf.db"

    # 404 test
    with patch("requests.head") as mock_head:
        mock_head.return_value.__enter__.return_value.status_code = 404
        assert not storage.download_db_if_present(local_db)
        assert not local_db.exists()

    # 200 hit test
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.iter_content.return_value = [b"duckdb", b"data"]

    with patch("requests.head") as mock_head, patch("requests.get") as mock_get:
        mock_head.return_value.__enter__.return_value.status_code = 200
        mock_get.return_value.__enter__.return_value = mock_resp
        assert storage.download_db_if_present(local_db)
        assert local_db.exists()
        assert local_db.read_bytes() == b"duckdbdata"
        # Atomic rename: no partial file left behind
        assert not local_db.with_name("arf.db.part").exists()


def test_download_refuses_to_start_fresh_on_auth_failure(tmp_path, monkeypatch):
    """A 403 must abort, not silently fall back to a fresh DB (which would
    later be uploaded over the real one)."""
    monkeypatch.setenv("OUTPUT_TARGET", "gcs")
    monkeypatch.setenv("GCS_BUCKET", "test-bucket")
    monkeypatch.setenv("GCS_HMAC_KEY", "bad-key")
    monkeypatch.setenv("GCS_HMAC_SECRET", "bad-secret")

    local_db = tmp_path / "arf.db"
    with patch("requests.head") as mock_head:
        mock_head.return_value.__enter__.return_value.status_code = 403
        with pytest.raises(RuntimeError, match="refusing to start a fresh DB"):
            storage.download_db_if_present(local_db)
    assert not local_db.exists()


def test_download_failure_leaves_no_partial_file(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTPUT_TARGET", "gcs")
    monkeypatch.setenv("GCS_BUCKET", "test-bucket")
    monkeypatch.setenv("GCS_HMAC_KEY", "my-key")
    monkeypatch.setenv("GCS_HMAC_SECRET", "my-secret")

    local_db = tmp_path / "arf.db"
    bad_resp = MagicMock()
    bad_resp.iter_content.side_effect = OSError("connection reset")

    with patch("requests.head") as mock_head, patch("requests.get") as mock_get:
        mock_head.return_value.__enter__.return_value.status_code = 200
        mock_get.return_value.__enter__.return_value = bad_resp
        with pytest.raises(OSError):
            storage.download_db_if_present(local_db)

    assert not local_db.exists()
    assert not local_db.with_name("arf.db.part").exists()


def test_upload_db_hmac(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTPUT_TARGET", "gcs")
    monkeypatch.setenv("GCS_BUCKET", "test-bucket")
    monkeypatch.setenv("GCS_HMAC_KEY", "my-key")
    monkeypatch.setenv("GCS_HMAC_SECRET", "my-secret")

    local_db = tmp_path / "arf.db"
    local_db.write_bytes(b"content to upload")

    with patch("requests.put") as mock_put:
        mock_put.return_value.status_code = 200
        storage.upload_db(local_db)
        assert mock_put.called
        call_url = mock_put.call_args[0][0]
        assert call_url == "https://storage.googleapis.com/test-bucket/arf.db"


def test_upload_artifact_hmac(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTPUT_TARGET", "gcs")
    monkeypatch.setenv("GCS_BUCKET", "test-bucket")
    monkeypatch.setenv("GCS_PREFIX", "prod/snapshots")
    monkeypatch.setenv("GCS_HMAC_KEY", "my-key")
    monkeypatch.setenv("GCS_HMAC_SECRET", "my-secret")

    artifact = tmp_path / "arf_2026-10-21.parquet"
    artifact.write_bytes(b"parquet bytes")

    with patch("requests.put") as mock_put:
        mock_put.return_value.status_code = 200
        storage.upload_artifact(artifact, "arf_2026-10-21.parquet")
        assert mock_put.called
        call_url = mock_put.call_args[0][0]
        assert call_url == "https://storage.googleapis.com/test-bucket/prod/snapshots/arf_2026-10-21.parquet"


def test_native_gcs_download_and_upload_generation_match(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTPUT_TARGET", "gcs")
    monkeypatch.setenv("GCS_BUCKET", "test-bucket")

    local_db = tmp_path / "arf.db"
    fake_blob = MagicMock()
    fake_blob.exists.return_value = True
    fake_blob.generation = 42
    fake_blob.bucket.name = "test-bucket"

    def _download(path: str):
        from pathlib import Path

        Path(path).write_bytes(b"duckdb-bytes")

    fake_blob.download_to_filename.side_effect = _download
    fake_bucket = MagicMock()
    fake_bucket.blob.return_value = fake_blob

    with patch("arf.storage._bucket", return_value=fake_bucket):
        assert storage.download_db_if_present(local_db) is True
        assert local_db.read_bytes() == b"duckdb-bytes"
        assert not local_db.with_name("arf.db.part").exists()
        assert storage.get_downloaded_generation(local_db) == 42

        fake_blob.generation = 43
        storage.upload_db(local_db)
        fake_blob.upload_from_filename.assert_called_once_with(
            str(local_db), if_generation_match=42
        )
        assert storage.get_downloaded_generation(local_db) == 43


def test_native_gcs_missing_db_uses_generation_zero(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTPUT_TARGET", "gcs")
    monkeypatch.setenv("GCS_BUCKET", "test-bucket")

    local_db = tmp_path / "arf.db"
    fake_blob = MagicMock()
    fake_blob.exists.return_value = False
    fake_blob.generation = None
    fake_blob.bucket.name = "test-bucket"
    fake_bucket = MagicMock()
    fake_bucket.blob.return_value = fake_blob

    with patch("arf.storage._bucket", return_value=fake_bucket):
        assert storage.download_db_if_present(local_db) is False
        assert storage.get_downloaded_generation(local_db) == 0

        local_db.write_bytes(b"new-db")
        storage.upload_db(local_db)
        fake_blob.upload_from_filename.assert_called_once_with(
            str(local_db), if_generation_match=0
        )


def test_native_gcs_upload_conflict_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTPUT_TARGET", "gcs")
    monkeypatch.setenv("GCS_BUCKET", "test-bucket")

    class PreconditionFailed(Exception):
        code = 412

    local_db = tmp_path / "arf.db"
    local_db.write_bytes(b"stale-db")
    fake_blob = MagicMock()
    fake_blob.upload_from_filename.side_effect = PreconditionFailed("mismatch")
    fake_bucket = MagicMock()
    fake_bucket.blob.return_value = fake_blob

    with (
        patch("arf.storage._bucket", return_value=fake_bucket),
        pytest.raises(storage.GCSGenerationConflictError, match="generation 7"),
    ):
        storage.upload_db(local_db, expected_generation=7)


def test_hmac_generation_locking_roundtrip_and_404(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTPUT_TARGET", "gcs")
    monkeypatch.setenv("GCS_BUCKET", "test-bucket")
    monkeypatch.setenv("GCS_HMAC_KEY", "my-key")
    monkeypatch.setenv("GCS_HMAC_SECRET", "my-secret")

    local_db = tmp_path / "arf.db"

    # 404 records expected generation 0
    with patch("requests.head") as mock_head:
        mock_head.return_value.__enter__.return_value.status_code = 404
        assert storage.download_db_if_present(local_db) is False
        assert storage.get_downloaded_generation(local_db) == 0

    # 200 captures x-goog-generation (preferring GET header)
    mock_get_resp = MagicMock()
    mock_get_resp.status_code = 200
    mock_get_resp.headers = {"x-goog-generation": "101"}
    mock_get_resp.iter_content.return_value = [b"duckdb"]
    with patch("requests.head") as mock_head, patch("requests.get") as mock_get:
        head_resp = mock_head.return_value.__enter__.return_value
        head_resp.status_code = 200
        head_resp.headers = {"x-goog-generation": "100"}
        mock_get.return_value.__enter__.return_value = mock_get_resp
        assert storage.download_db_if_present(local_db) is True
        assert storage.get_downloaded_generation(local_db) == 101

    # PUT sends x-goog-if-generation-match and records updated generation
    with patch("requests.put") as mock_put:
        mock_put.return_value.status_code = 200
        mock_put.return_value.headers = {"x-goog-generation": "102"}
        storage.upload_db(local_db)
        sent_headers = mock_put.call_args.kwargs["headers"]
        assert sent_headers["x-goog-if-generation-match"] == "101"
        assert storage.get_downloaded_generation(local_db) == 102


def test_hmac_upload_412_raises_without_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTPUT_TARGET", "gcs")
    monkeypatch.setenv("GCS_BUCKET", "test-bucket")
    monkeypatch.setenv("GCS_HMAC_KEY", "my-key")
    monkeypatch.setenv("GCS_HMAC_SECRET", "my-secret")

    local_db = tmp_path / "arf.db"
    local_db.write_bytes(b"stale-db")
    with patch("requests.put") as mock_put:
        mock_put.return_value.status_code = 412
        mock_put.return_value.headers = {}
        with pytest.raises(storage.GCSGenerationConflictError, match="generation 55"):
            storage.upload_db(local_db, expected_generation=55)
        assert mock_put.call_count == 1


def test_fetch_object_and_upload_bytes_hmac(monkeypatch):
    monkeypatch.setenv("GCS_BUCKET", "test-bucket")
    monkeypatch.setenv("GCS_HMAC_KEY", "my-key")
    monkeypatch.setenv("GCS_HMAC_SECRET", "my-secret")

    mock_get_resp = MagicMock()
    mock_get_resp.status_code = 200
    mock_get_resp.content = b"schema_version: 1\n"
    mock_get_resp.headers = {"x-goog-generation": "77"}
    with patch("requests.get") as mock_get:
        mock_get.return_value.__enter__.return_value = mock_get_resp
        obj = storage.fetch_object("config/cio_book.yaml")
    assert obj == storage.GCSObject(data=b"schema_version: 1\n", generation=77)
    assert (
        mock_get.call_args[0][0]
        == "https://storage.googleapis.com/test-bucket/config/cio_book.yaml"
    )

    mock_get_resp.status_code = 404
    with patch("requests.get") as mock_get:
        mock_get.return_value.__enter__.return_value = mock_get_resp
        assert storage.fetch_object("config/cio_book.yaml") is None

    mock_put_resp = MagicMock()
    mock_put_resp.status_code = 200
    mock_put_resp.headers = {"x-goog-generation": "78"}
    with patch("requests.put") as mock_put:
        mock_put.return_value.__enter__.return_value = mock_put_resp
        gen = storage.upload_bytes(
            "config/cio_book.yaml", b"book", content_type="application/yaml"
        )
    assert gen == 78
    kwargs = mock_put.call_args.kwargs
    assert kwargs["data"] == b"book"
    assert kwargs["headers"]["Content-Type"] == "application/yaml"
    assert kwargs["headers"]["Cache-Control"] == "no-store"


def test_object_generation_hmac(monkeypatch):
    monkeypatch.setenv("GCS_BUCKET", "test-bucket")
    monkeypatch.setenv("GCS_HMAC_KEY", "my-key")
    monkeypatch.setenv("GCS_HMAC_SECRET", "my-secret")

    head = MagicMock()
    head.__enter__.return_value.status_code = 200
    head.__enter__.return_value.headers = {"x-goog-generation": "12"}
    with patch("requests.head", return_value=head):
        assert storage.get_object_generation("config/cio_book.yaml") == 12

    head.__enter__.return_value.status_code = 404
    with patch("requests.head", return_value=head):
        assert storage.get_object_generation("config/cio_book.yaml") is None


def test_fetch_object_upload_bytes_native(monkeypatch):
    from tests.gcs_fakes import install_fake_bucket

    monkeypatch.setenv("GCS_BUCKET", "test-bucket")
    store = {"config/cio_book.yaml": {"data": b"a: 1\n", "generation": 5}}
    install_fake_bucket(monkeypatch, store)

    assert storage.fetch_object("config/cio_book.yaml") == storage.GCSObject(
        data=b"a: 1\n", generation=5
    )
    assert storage.get_object_generation("config/cio_book.yaml") == 5
    # Leading slash is normalized on both backends.
    assert storage.get_object_generation("/config/cio_book.yaml") == 5
    assert storage.fetch_object("/config/cio_book.yaml") == storage.GCSObject(
        data=b"a: 1\n", generation=5
    )
    assert storage.fetch_object("missing.yaml") is None
    assert storage.get_object_generation("missing.yaml") is None

    gen = storage.upload_bytes(
        "config/cio_book.yaml", b"b: 2\n", content_type="application/yaml"
    )
    assert gen == 6
    assert store["config/cio_book.yaml"]["data"] == b"b: 2\n"
    assert store["config/cio_book.yaml"]["content_type"] == "application/yaml"
    assert store["config/cio_book.yaml"]["cache_control"] == "no-store"
