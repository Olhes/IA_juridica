"""Minimal, dependency-free object storage adapters (local filesystem & GCS).

Designed for portability: callers depend only on `ObjectStore`. Adding an
S3-compatible adapter (R2, MinIO, AWS S3) requires registering one backend
in `build_object_store` without touching business logic.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Protocol, runtime_checkable
from urllib.parse import quote

import httpx


@runtime_checkable
class ObjectStore(Protocol):
    """Provider-agnostic binary object storage contract."""

    def put_bytes(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> str: ...

    def get_bytes(self, key: str) -> bytes: ...

    def delete(self, key: str) -> None: ...

    def list_keys(self, prefix: str = "") -> list[str]: ...


def _normalize_key(key: str) -> str:
    cleaned = key.replace("\\", "/").lstrip("/")
    if not cleaned or ".." in cleaned.split("/"):
        raise ValueError(f"Invalid object storage key: {key!r}")
    return cleaned


class LocalObjectStore:
    """Filesystem-backed ObjectStore confined to `root_dir` with atomic writes."""

    def __init__(self, root_dir: str | Path) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)

    def _resolve(self, key: str) -> Path:
        normalized = _normalize_key(key)
        target = (self.root_dir / normalized).resolve()
        if target != self.root_dir and self.root_dir not in target.parents:
            raise ValueError(f"Object key escapes storage root: {key!r}")
        return target

    def put_bytes(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> str:
        target = self._resolve(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
        return str(target)

    def get_bytes(self, key: str) -> bytes:
        target = self._resolve(key)
        if not target.is_file():
            raise FileNotFoundError(key)
        return target.read_bytes()

    def delete(self, key: str) -> None:
        target = self._resolve(key)
        target.unlink(missing_ok=True)

    def list_keys(self, prefix: str = "") -> list[str]:
        clean_prefix = prefix.replace("\\", "/").lstrip("/")
        keys: list[str] = []
        for path in self.root_dir.rglob("*"):
            if not path.is_file() or path.name.endswith(".tmp"):
                continue
            rel = path.relative_to(self.root_dir).as_posix()
            if not clean_prefix or rel.startswith(clean_prefix):
                keys.append(rel)
        return sorted(keys)


def _default_gcp_access_token() -> str:
    """Fetch an OAuth2 access token from env or the GCE/Cloud Run metadata server."""
    env_token = os.getenv("GCS_ACCESS_TOKEN", "").strip()
    if env_token:
        return env_token
    resp = httpx.get(
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"},
        timeout=5.0,
    )
    resp.raise_for_status()
    return str(resp.json()["access_token"])


class GcsObjectStore:
    """Zero-SDK Google Cloud Storage adapter using the standard JSON API over httpx."""

    def __init__(
        self,
        bucket: str,
        *,
        prefix: str = "",
        token_provider: Callable[[], str] | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        clean_bucket = bucket.strip().removeprefix("gs://").strip("/")
        if not clean_bucket:
            raise ValueError("GCS bucket name is required")
        self.bucket = clean_bucket
        self.prefix = prefix.strip("/")
        self._token_provider = token_provider or _default_gcp_access_token
        self._client = client

    def _full_key(self, key: str) -> str:
        normalized = _normalize_key(key)
        return f"{self.prefix}/{normalized}" if self.prefix else normalized

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._token_provider()}"}
        if extra:
            headers.update(extra)
        return headers

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        if self._client is not None:
            return self._client.request(method, url, **kwargs)
        with httpx.Client(timeout=30.0) as client:
            return client.request(method, url, **kwargs)

    def put_bytes(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> str:
        full_key = self._full_key(key)
        url = (
            f"https://storage.googleapis.com/upload/storage/v1/b/{quote(self.bucket, safe='')}/o"
            f"?uploadType=media&name={quote(full_key, safe='')}"
        )
        resp = self._request("POST", url, content=data, headers=self._headers({"Content-Type": content_type}))
        resp.raise_for_status()
        return f"gs://{self.bucket}/{full_key}"

    def get_bytes(self, key: str) -> bytes:
        full_key = self._full_key(key)
        url = (
            f"https://storage.googleapis.com/storage/v1/b/{quote(self.bucket, safe='')}"
            f"/o/{quote(full_key, safe='')}?alt=media"
        )
        resp = self._request("GET", url, headers=self._headers())
        if resp.status_code == 404:
            raise FileNotFoundError(full_key)
        resp.raise_for_status()
        return resp.content

    def delete(self, key: str) -> None:
        full_key = self._full_key(key)
        url = (
            f"https://storage.googleapis.com/storage/v1/b/{quote(self.bucket, safe='')}"
            f"/o/{quote(full_key, safe='')}"
        )
        resp = self._request("DELETE", url, headers=self._headers())
        if resp.status_code not in (200, 204, 404):
            resp.raise_for_status()

    def list_keys(self, prefix: str = "") -> list[str]:
        clean_prefix = prefix.replace("\\", "/").lstrip("/")
        combined = f"{self.prefix}/{clean_prefix}" if self.prefix and clean_prefix else (self.prefix or clean_prefix)
        url = f"https://storage.googleapis.com/storage/v1/b/{quote(self.bucket, safe='')}/o"
        params = {"prefix": combined} if combined else {}
        resp = self._request("GET", url, params=params, headers=self._headers())
        resp.raise_for_status()
        items = resp.json().get("items") or []
        strip_prefix = f"{self.prefix}/" if self.prefix else ""
        keys = [
            item["name"].removeprefix(strip_prefix)
            for item in items
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        ]
        return sorted(keys)


def build_object_store(
    backend: str | None = None,
    *,
    local_dir: str | Path | None = None,
    bucket: str | None = None,
    prefix: str | None = None,
) -> ObjectStore:
    """Build the configured ObjectStore without coupling callers to a cloud vendor."""
    selected = (backend or os.getenv("OBJECT_STORAGE_BACKEND", "local")).strip().lower()
    if selected == "local":
        root = local_dir or os.getenv("OBJECT_STORAGE_LOCAL_DIR", "./data/objects")
        return LocalObjectStore(root)
    if selected == "gcs":
        resolved_bucket = bucket or os.getenv("OBJECT_STORAGE_BUCKET", "")
        resolved_prefix = prefix if prefix is not None else os.getenv("OBJECT_STORAGE_PREFIX", "")
        return GcsObjectStore(resolved_bucket, prefix=resolved_prefix)
    raise ValueError(f"Unsupported OBJECT_STORAGE_BACKEND: {selected!r} (expected 'local' or 'gcs')")
