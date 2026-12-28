"""GCS storage helpers for pipeline I/O.

The pipeline writes locally first, then optionally syncs artifacts back to GCS
so the webapp (which reads from `gs://<bucket>/arf.db`) sees the new snapshot.

Configuration via env vars:
    OUTPUT_TARGET   "local" (default) or "gcs"
    GCS_BUCKET      bucket name (required when OUTPUT_TARGET=gcs)
    GCS_DB_OBJECT   object key for the DuckDB file (default "arf.db")
    GCS_PREFIX      prefix for snapshot parquet and reports (default "")
"""
import base64
import hashlib
import hmac
import logging
import mimetypes
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import requests
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

log = logging.getLogger(__name__)

DEFAULT_GCS_ENDPOINT = "https://storage.googleapis.com"

# Last known GCS object generation per resolved local path. Used as an
# optimistic-concurrency guard on native SDK uploads so concurrent jobs
# (daily Asia/US MTM vs. weekly full run) cannot silently clobber each other.
_DOWNLOADED_GENERATIONS: dict[Path, int] = {}


class GCSGenerationConflictError(RuntimeError):
    """Raised when GCS arf.db changed between download and upload (HTTP 412)."""


@dataclass(frozen=True)
class GCSObject:
    """Raw bytes of a small GCS object plus its generation (for cache busting)."""

    data: bytes
    generation: int | None


def get_downloaded_generation(local_path: Path) -> int | None:
    """Return the recorded GCS generation for *local_path*, or ``None``."""
    return _DOWNLOADED_GENERATIONS.get(local_path.resolve())


def reset_downloaded_generations() -> None:
    """Clear recorded GCS object generations (used by tests)."""
    _DOWNLOADED_GENERATIONS.clear()


def is_gcs_mode() -> bool:
    return (
        os.getenv("OUTPUT_TARGET", "local").lower() == "gcs"
        or os.getenv("DATA_SOURCE", "local").lower() == "gcs"
    )


def _get_hmac_credentials() -> tuple[str, str] | None:
    """Return (access_key, secret_key) if GCS HMAC interoperability credentials are set.

    Only GCS-specific names are honoured. Ambient ``AWS_ACCESS_KEY_ID`` /
    ``AWS_SECRET_ACCESS_KEY`` values are deliberately ignored: a developer with
    AWS credentials but GCS mode enabled would otherwise switch this module
    onto an HMAC path with the wrong key and fail (or, worse, start from a
    fresh DB) instead of using Application Default Credentials.
    """
    key = os.getenv("GCS_HMAC_KEY") or os.getenv("GCS_ACCESS_KEY")
    secret = os.getenv("GCS_HMAC_SECRET") or os.getenv("GCS_SECRET_KEY")
    if key and secret and key.strip() and secret.strip():
        return key.strip(), secret.strip()
    return None


def _get_bucket_name() -> str:
    bucket_name = os.getenv("GCS_BUCKET")
    if not bucket_name:
        raise RuntimeError("GCS_BUCKET env var required when OUTPUT_TARGET=gcs")
    return bucket_name.strip()


def _hmac_headers(
    method: str,
    bucket: str,
    object_name: str,
    content_type: str = "",
    content_md5: str = "",
) -> dict[str, str]:
    """Generate AWS/GCS HMAC-SHA1 Authorization headers (S3 V2 interoperability)."""
    creds = _get_hmac_credentials()
    if not creds:
        raise RuntimeError("GCS HMAC credentials not configured")
    access_key, secret_key = creds
    now_str = datetime.now(UTC).strftime("%a, %d %b %Y %H:%M:%S GMT")
    clean_name = object_name.lstrip("/")
    string_to_sign = f"{method}\n{content_md5}\n{content_type}\n{now_str}\n/{bucket}/{clean_name}"
    signature = base64.b64encode(
        hmac.new(secret_key.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha1).digest()
    ).decode("utf-8")
    headers = {
        "Date": now_str,
        "Authorization": f"AWS {access_key}:{signature}",
    }
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _parse_generation_header(headers: object) -> int | None:
    if headers is None or not hasattr(headers, "get"):
        return None
    raw = headers.get("x-goog-generation")
    if isinstance(raw, (str, bytes)):
        try:
            return int(raw)
        except ValueError:
            return None
    return None


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    retry=retry_if_exception_type(requests.RequestException),
    reraise=True,
)
def _hmac_download_file(bucket: str, object_name: str, local_path: Path) -> bool:
    endpoint = os.getenv("GCS_ENDPOINT", DEFAULT_GCS_ENDPOINT).rstrip("/")
    clean_name = object_name.lstrip("/")
    url = f"{endpoint}/{bucket}/{clean_name}"
    key = local_path.resolve()

    head_headers = _hmac_headers("HEAD", bucket, clean_name)
    with requests.head(url, headers=head_headers, timeout=10) as head_resp:
        if head_resp.status_code == 404:
            _DOWNLOADED_GENERATIONS[key] = 0
            log.info("No existing %s in GCS — starting fresh (expected gen 0)", object_name)
            return False
        if head_resp.status_code in (401, 403):
            # Never fall through to "start fresh" on an auth failure: the run
            # would later upload a brand-new DB over the real one.
            raise RuntimeError(
                f"GCS HEAD {url} denied ({head_resp.status_code}); "
                "check GCS_HMAC_KEY/GCS_HMAC_SECRET — refusing to start a fresh DB"
            )
        if head_resp.status_code not in (200, 206):
            head_resp.raise_for_status()
            raise requests.RequestException(
                f"Unexpected GCS HEAD status {head_resp.status_code} for {url}"
            )
        head_gen = _parse_generation_header(getattr(head_resp, "headers", None))

    # Stream to a sibling temp file and swap atomically, so a dropped transfer
    # cannot leave a truncated DuckDB in place of the previous good copy.
    local_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = local_path.with_name(local_path.name + ".part")
    get_gen: int | None = None
    try:
        get_headers = _hmac_headers("GET", bucket, clean_name)
        with requests.get(url, headers=get_headers, stream=True, timeout=60) as resp:
            resp.raise_for_status()
            get_gen = _parse_generation_header(getattr(resp, "headers", None))
            with open(tmp_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
        os.replace(tmp_path, local_path)
    finally:
        tmp_path.unlink(missing_ok=True)

    resolved_gen = get_gen if get_gen is not None else head_gen
    if resolved_gen is not None:
        _DOWNLOADED_GENERATIONS[key] = resolved_gen
    else:
        _DOWNLOADED_GENERATIONS.pop(key, None)
    log.info(
        "Downloaded gs://%s/%s (gen=%s) -> %s (via HMAC)",
        bucket,
        clean_name,
        _DOWNLOADED_GENERATIONS.get(key),
        local_path,
    )
    return True


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    retry=retry_if_exception_type(requests.RequestException),
    reraise=True,
)
def _hmac_upload_file(
    local_path: Path,
    bucket: str,
    object_name: str,
    *,
    if_generation_match: int | None = None,
) -> int | None:
    endpoint = os.getenv("GCS_ENDPOINT", DEFAULT_GCS_ENDPOINT).rstrip("/")
    clean_name = object_name.lstrip("/")
    url = f"{endpoint}/{bucket}/{clean_name}"

    content_type, _ = mimetypes.guess_type(str(local_path))
    content_type = content_type or "application/octet-stream"

    headers = _hmac_headers("PUT", bucket, clean_name, content_type=content_type)
    if if_generation_match is not None:
        headers["x-goog-if-generation-match"] = str(if_generation_match)
    with open(local_path, "rb") as f:
        resp = requests.put(url, data=f, headers=headers, timeout=120)
    if resp.status_code == 412:
        raise GCSGenerationConflictError(
            f"gs://{bucket}/{clean_name} changed since generation {if_generation_match}; "
            "refusing to overwrite"
        )
    resp.raise_for_status()
    new_gen = _parse_generation_header(getattr(resp, "headers", None))
    log.info(
        "Uploaded %s -> gs://%s/%s (gen=%s, via HMAC)",
        local_path,
        bucket,
        clean_name,
        new_gen,
    )
    return new_gen


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    retry=retry_if_exception_type(requests.RequestException),
    reraise=True,
)
def _hmac_fetch_bytes(bucket: str, object_name: str) -> GCSObject | None:
    endpoint = os.getenv("GCS_ENDPOINT", DEFAULT_GCS_ENDPOINT).rstrip("/")
    clean_name = object_name.lstrip("/")
    url = f"{endpoint}/{bucket}/{clean_name}"
    headers = _hmac_headers("GET", bucket, clean_name)
    with requests.get(url, headers=headers, timeout=30) as resp:
        if resp.status_code == 404:
            return None
        if resp.status_code in (401, 403):
            raise RuntimeError(
                f"GCS GET {url} denied ({resp.status_code}); check GCS_HMAC_KEY/GCS_HMAC_SECRET"
            )
        resp.raise_for_status()
        return GCSObject(
            data=resp.content,
            generation=_parse_generation_header(getattr(resp, "headers", None)),
        )


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    retry=retry_if_exception_type(requests.RequestException),
    reraise=True,
)
def _hmac_object_generation(bucket: str, object_name: str) -> int | None:
    endpoint = os.getenv("GCS_ENDPOINT", DEFAULT_GCS_ENDPOINT).rstrip("/")
    clean_name = object_name.lstrip("/")
    url = f"{endpoint}/{bucket}/{clean_name}"
    headers = _hmac_headers("HEAD", bucket, clean_name)
    with requests.head(url, headers=headers, timeout=10) as resp:
        if resp.status_code == 404:
            return None
        if resp.status_code in (401, 403):
            raise RuntimeError(
                f"GCS HEAD {url} denied ({resp.status_code}); check GCS_HMAC_KEY/GCS_HMAC_SECRET"
            )
        resp.raise_for_status()
        return _parse_generation_header(getattr(resp, "headers", None))


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    retry=retry_if_exception_type(requests.RequestException),
    reraise=True,
)
def _hmac_put_bytes(
    bucket: str,
    object_name: str,
    data: bytes,
    content_type: str,
    cache_control: str,
) -> int | None:
    endpoint = os.getenv("GCS_ENDPOINT", DEFAULT_GCS_ENDPOINT).rstrip("/")
    clean_name = object_name.lstrip("/")
    url = f"{endpoint}/{bucket}/{clean_name}"
    headers = _hmac_headers("PUT", bucket, clean_name, content_type=content_type)
    if cache_control:
        headers["Cache-Control"] = cache_control
    with requests.put(url, data=data, headers=headers, timeout=60) as resp:
        if resp.status_code in (401, 403):
            raise RuntimeError(
                f"GCS PUT {url} denied ({resp.status_code}); check GCS_HMAC_KEY/GCS_HMAC_SECRET"
            )
        resp.raise_for_status()
        return _parse_generation_header(getattr(resp, "headers", None))


def _bucket_for(bucket_name: str):
    from google.cloud import storage  # type: ignore[import]
    return storage.Client().bucket(bucket_name)


def _bucket():
    bucket_name = _get_bucket_name()
    return _bucket_for(bucket_name)


def download_db_if_present(local_path: Path) -> bool:
    """Download the existing arf.db from GCS to local_path. Returns True on hit."""
    if not is_gcs_mode():
        return False
    object_name = os.getenv("GCS_DB_OBJECT", "arf.db")
    bucket_name = _get_bucket_name()

    if _get_hmac_credentials():
        return _hmac_download_file(bucket_name, object_name, local_path)

    key = local_path.resolve()
    blob = _bucket().blob(object_name)
    if not blob.exists():
        _DOWNLOADED_GENERATIONS[key] = 0
        log.info("No existing %s in GCS — starting fresh (expected gen 0)", object_name)
        return False

    blob.reload()
    if getattr(blob, "generation", None) is not None:
        _DOWNLOADED_GENERATIONS[key] = int(blob.generation)
    else:
        _DOWNLOADED_GENERATIONS.pop(key, None)

    local_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = local_path.with_name(local_path.name + ".part")
    try:
        blob.download_to_filename(str(tmp_path))
        os.replace(tmp_path, local_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    log.info(
        "Downloaded gs://%s/%s (gen=%s) -> %s",
        blob.bucket.name,
        object_name,
        _DOWNLOADED_GENERATIONS.get(key),
        local_path,
    )
    return True


def _is_precondition_failed(exc: Exception) -> bool:
    return (
        exc.__class__.__name__ == "PreconditionFailed"
        or getattr(exc, "code", None) == 412
    )


def upload_db(
    local_path: Path,
    *,
    expected_generation: int | None = None,
    require_generation_match: bool = True,
) -> None:
    if not is_gcs_mode():
        return
    object_name = os.getenv("GCS_DB_OBJECT", "arf.db")
    bucket_name = _get_bucket_name()

    key = local_path.resolve()
    gen = (
        expected_generation
        if expected_generation is not None
        else _DOWNLOADED_GENERATIONS.get(key)
    )

    if _get_hmac_credentials():
        new_gen = _hmac_upload_file(
            local_path,
            bucket_name,
            object_name,
            if_generation_match=gen if (require_generation_match and gen is not None) else None,
        )
        if new_gen is not None:
            _DOWNLOADED_GENERATIONS[key] = new_gen
        return
    blob = _bucket().blob(object_name)
    try:
        if require_generation_match and gen is not None:
            blob.upload_from_filename(str(local_path), if_generation_match=gen)
        else:
            blob.upload_from_filename(str(local_path))
    except Exception as exc:
        if require_generation_match and gen is not None and _is_precondition_failed(exc):
            raise GCSGenerationConflictError(
                f"gs://{bucket_name}/{object_name} changed since generation {gen}; "
                "refusing to overwrite"
            ) from exc
        raise

    if getattr(blob, "generation", None) is None:
        try:
            blob.reload()
        except Exception:  # noqa: BLE001 — non-fatal refresh after upload
            log.debug("Could not reload blob generation after upload for %s", object_name)
    if getattr(blob, "generation", None) is not None:
        _DOWNLOADED_GENERATIONS[key] = int(blob.generation)
    log.info(
        "Uploaded %s -> gs://%s/%s (gen=%s)",
        local_path,
        blob.bucket.name,
        object_name,
        _DOWNLOADED_GENERATIONS.get(key),
    )


def upload_artifact(local_path: Path, object_name: str) -> None:
    """Upload an arbitrary file (parquet snapshot, report, etc.)."""
    if not is_gcs_mode():
        return
    prefix = os.getenv("GCS_PREFIX", "").strip("/")
    key = f"{prefix}/{object_name}" if prefix else object_name
    bucket_name = _get_bucket_name()

    if _get_hmac_credentials():
        _hmac_upload_file(local_path, bucket_name, key)
        return

    blob = _bucket().blob(key)
    blob.upload_from_filename(str(local_path))
    log.info("Uploaded %s -> gs://%s/%s", local_path, blob.bucket.name, key)


def _is_not_found(exc: Exception) -> bool:
    return (
        exc.__class__.__name__ == "NotFound"
        or getattr(exc, "code", None) == 404
    )


def fetch_object(object_name: str, *, bucket_name: str | None = None) -> GCSObject | None:
    """Fetch a small GCS object into memory.

    Returns ``None`` when the object does not exist. Raises on auth/transport
    errors so callers can distinguish "absent" from "unreachable".
    """
    bucket = bucket_name or _get_bucket_name()
    clean_name = object_name.lstrip("/")
    if _get_hmac_credentials():
        return _hmac_fetch_bytes(bucket, clean_name)

    blob = _bucket_for(bucket).blob(clean_name)
    try:
        blob.reload()
        data = blob.download_as_bytes()
    except Exception as exc:
        if _is_not_found(exc):
            return None
        raise
    generation = getattr(blob, "generation", None)
    return GCSObject(
        data=data,
        generation=int(generation) if generation is not None else None,
    )


def get_object_generation(object_name: str, *, bucket_name: str | None = None) -> int | None:
    """Return the current generation of *object_name* without downloading it.

    Returns ``None`` when the object does not exist.
    """
    bucket = bucket_name or _get_bucket_name()
    clean_name = object_name.lstrip("/")
    if _get_hmac_credentials():
        return _hmac_object_generation(bucket, clean_name)

    blob = _bucket_for(bucket).blob(clean_name)
    try:
        blob.reload()
    except Exception as exc:
        if _is_not_found(exc):
            return None
        raise
    generation = getattr(blob, "generation", None)
    return int(generation) if generation is not None else None


def upload_bytes(
    object_name: str,
    data: bytes,
    *,
    content_type: str = "application/octet-stream",
    cache_control: str = "no-store",
    bucket_name: str | None = None,
) -> int | None:
    """Unconditionally upload raw bytes to ``gs://<bucket>/<object_name>``.

    Intended for small config artifacts (e.g. the CIO book) that are published
    out-of-band without an image rebuild. Returns the new object generation when
    the backend reports one. Does not check :func:`is_gcs_mode` — callers such
    as the publish script explicitly target GCS.
    """
    bucket = bucket_name or _get_bucket_name()
    clean_name = object_name.lstrip("/")
    if _get_hmac_credentials():
        return _hmac_put_bytes(bucket, clean_name, data, content_type, cache_control)

    blob = _bucket_for(bucket).blob(clean_name)
    blob.cache_control = cache_control
    blob.upload_from_string(data, content_type=content_type)
    if getattr(blob, "generation", None) is None:
        try:
            blob.reload()
        except Exception:  # noqa: BLE001 — non-fatal refresh after upload
            log.debug("Could not reload blob generation after upload for %s", clean_name)
    generation = getattr(blob, "generation", None)
    log.info(
        "Uploaded %d bytes -> gs://%s/%s (gen=%s)", len(data), bucket, clean_name, generation
    )
    return int(generation) if generation is not None else None
