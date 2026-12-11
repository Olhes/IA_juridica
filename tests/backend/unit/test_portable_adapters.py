"""Unit tests for portable storage and document processor adapters."""

from __future__ import annotations

import builtins
import json
import sys
from pathlib import Path

import httpx
import pytest

from ingestion.processor_adapter import (
    DocumentProcessorUnavailableError,
    build_document_processor,
)
from storage.object_store import (
    GcsObjectStore,
    LocalObjectStore,
    ObjectStore,
    build_object_store,
)


def test_local_object_store_roundtrip_and_confinement(tmp_path: Path):
    store = LocalObjectStore(tmp_path)
    assert isinstance(store, ObjectStore)

    uri = store.put_bytes("backups/2026-12-11/sat_graph.surql.gz", b"gz-bytes")
    assert Path(uri).is_file()
    assert store.get_bytes("backups/2026-12-11/sat_graph.surql.gz") == b"gz-bytes"
    assert store.list_keys("backups/") == ["backups/2026-12-11/sat_graph.surql.gz"]

    store.delete("backups/2026-12-11/sat_graph.surql.gz")
    assert store.list_keys("backups/") == []
    with pytest.raises(FileNotFoundError):
        store.get_bytes("backups/2026-12-11/sat_graph.surql.gz")

    with pytest.raises(ValueError, match="Invalid object storage key"):
        store.put_bytes("../escape.txt", b"nope")


def test_gcs_object_store_uses_standard_json_api_without_sdk():
    recorded: dict[str, bytes] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer test-token"
        if request.method == "POST" and "/upload/storage/v1/b/dikaria-bkt/o" in str(request.url):
            name = request.url.params["name"]
            recorded[name] = request.content
            return httpx.Response(200, json={"name": name})
        if request.method == "GET" and request.url.params.get("alt") == "media":
            raw_path = request.url.path.split("/o/", 1)[1]
            key = httpx.URL(f"https://x/{raw_path}").path.lstrip("/")
            from urllib.parse import unquote

            decoded = unquote(key)
            if decoded not in recorded:
                return httpx.Response(404)
            return httpx.Response(200, content=recorded[decoded])
        if request.method == "GET" and "/storage/v1/b/dikaria-bkt/o" in str(request.url):
            prefix = request.url.params.get("prefix", "")
            items = [{"name": k} for k in recorded if k.startswith(prefix)]
            return httpx.Response(200, text=json.dumps({"items": items}))
        if request.method == "DELETE":
            from urllib.parse import unquote

            decoded = unquote(request.url.path.split("/o/", 1)[1])
            recorded.pop(decoded, None)
            return httpx.Response(204)
        return httpx.Response(500)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    store = GcsObjectStore(
        "gs://dikaria-bkt",
        prefix="surreal",
        token_provider=lambda: "test-token",
        client=client,
    )
    assert isinstance(store, ObjectStore)

    uri = store.put_bytes("2026-12-11/sat_graph.surql.gz", b"payload")
    assert uri == "gs://dikaria-bkt/surreal/2026-12-11/sat_graph.surql.gz"
    assert store.get_bytes("2026-12-11/sat_graph.surql.gz") == b"payload"
    assert store.list_keys("2026-12-11/") == ["2026-12-11/sat_graph.surql.gz"]

    store.delete("2026-12-11/sat_graph.surql.gz")
    with pytest.raises(FileNotFoundError):
        store.get_bytes("2026-12-11/sat_graph.surql.gz")


def test_build_object_store_selects_backend(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OBJECT_STORAGE_BACKEND", "local")
    monkeypatch.setenv("OBJECT_STORAGE_LOCAL_DIR", str(tmp_path))
    local_store = build_object_store()
    assert isinstance(local_store, LocalObjectStore)

    gcs_store = build_object_store("gcs", bucket="dikaria-backups-dikaria-gcp-2026")
    assert isinstance(gcs_store, GcsObjectStore)
    assert gcs_store.bucket == "dikaria-backups-dikaria-gcp-2026"

    with pytest.raises(ValueError, match="Unsupported OBJECT_STORAGE_BACKEND"):
        build_object_store("unknown")


def test_document_processor_adapter_handles_disabled_and_missing_docling(monkeypatch):
    with pytest.raises(DocumentProcessorUnavailableError, match="disabled"):
        build_document_processor("disabled")

    with pytest.raises(ValueError, match="Unsupported DOCUMENT_PROCESSOR_BACKEND"):
        build_document_processor("unknown")

    monkeypatch.delitem(sys.modules, "ingestion.docling_processor", raising=False)
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "ingestion.docling_processor":
            raise ImportError("No module named 'torch'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(DocumentProcessorUnavailableError, match="not installed"):
        build_document_processor("docling")
