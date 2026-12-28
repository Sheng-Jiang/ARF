"""In-memory fake GCS bucket for unit tests exercising the native SDK path."""
from __future__ import annotations

from typing import Any


class NotFound(Exception):
    """Stand-in for google.api_core.exceptions.NotFound (matched by class name)."""

    code = 404


class FakeBlob:
    """Minimal stand-in for google.cloud.storage.Blob backed by a dict."""

    def __init__(self, store: dict[str, dict[str, Any]], name: str) -> None:
        self._store = store
        self.name = name
        self.generation: int | None = None
        self.cache_control: str | None = None

    def exists(self) -> bool:
        return self.name in self._store

    def reload(self) -> None:
        if self.name not in self._store:
            raise NotFound(self.name)
        self.generation = self._store[self.name]["generation"]

    def download_as_bytes(self) -> bytes:
        return self._store[self.name]["data"]

    def upload_from_string(self, data: bytes | str, content_type: str | None = None) -> None:
        payload = data if isinstance(data, bytes) else data.encode("utf-8")
        generation = int(self._store.get(self.name, {}).get("generation", 0)) + 1
        self._store[self.name] = {
            "data": payload,
            "generation": generation,
            "content_type": content_type,
            "cache_control": self.cache_control,
        }
        self.generation = generation


class FakeBucket:
    def __init__(self, store: dict[str, dict[str, Any]]) -> None:
        self.store = store

    def blob(self, name: str) -> FakeBlob:
        return FakeBlob(self.store, name)


def install_fake_bucket(monkeypatch, store: dict[str, dict[str, Any]]) -> FakeBucket:
    """Patch ``arf.storage._bucket_for`` to serve *store* (shared, mutable)."""
    from arf import storage

    bucket = FakeBucket(store)
    monkeypatch.setattr(storage, "_bucket_for", lambda bucket_name: bucket)
    return bucket
