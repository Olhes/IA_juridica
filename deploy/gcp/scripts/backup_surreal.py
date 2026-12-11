"""Portable SurrealDB HTTP backup runner for local, VPS, or Cloud Run Jobs.

Exports all 7 Dikaria SurrealDB databases via SurrealDB's standard HTTP /export
endpoint (JWT Bearer auth, compatible with local SurrealDB and SurrealDB Earth /
SurrealDB Cloud) and writes gzipped snapshots via the configured `ObjectStore`
(`local` or `gcs`).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import sys
from pathlib import Path

import httpx

BACKEND_DIR = Path(__file__).resolve().parents[3] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from config.settings import settings  # noqa: E402
from database.surreal_connection import SURREAL_DATABASES, surreal_credentials, surreal_url  # noqa: E402
from storage.object_store import ObjectStore, build_object_store  # noqa: E402


def _http_base_url(ws_or_http_url: str) -> str:
    url = ws_or_http_url.strip().rstrip("/")
    if url.endswith("/rpc"):
        url = url[:-4]
    if url.startswith("wss://"):
        return "https://" + url[6:]
    if url.startswith("ws://"):
        return "http://" + url[5:]
    return url


def _signin_jwt(client: httpx.Client, base_url: str, user: str, password: str) -> str:
    resp = client.post(
        f"{base_url}/signin",
        json={"user": user, "pass": password},
        headers={"Accept": "application/json"},
    )
    resp.raise_for_status()
    token = resp.json().get("token")
    if not token:
        raise RuntimeError("SurrealDB /signin did not return a JWT token")
    return str(token)


def export_all_databases(
    store: ObjectStore,
    *,
    databases: tuple[str, ...] = SURREAL_DATABASES,
    stamp: str | None = None,
) -> list[str]:
    base_url = _http_base_url(surreal_url())
    user, password = surreal_credentials()
    namespace = settings.SURREAL_NAMESPACE
    run_stamp = stamp or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    written: list[str] = []
    with httpx.Client(timeout=120.0) as client:
        token = _signin_jwt(client, base_url, user, password)
        for db in databases:
            resp = client.get(
                f"{base_url}/export",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Surreal-NS": namespace,
                    "Surreal-DB": db,
                    "Accept": "application/octet-stream",
                },
            )
            resp.raise_for_status()
            payload = gzip.compress(resp.content, compresslevel=6)
            key = f"surreal-{run_stamp}/{db}.surql.gz"
            written.append(store.put_bytes(key, payload, content_type="application/gzip"))
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description="Export all Dikaria SurrealDB databases to ObjectStore.")
    parser.add_argument("--backend", default=None, help="ObjectStore backend override (local|gcs)")
    parser.add_argument("--bucket", default=None, help="GCS bucket override when backend=gcs")
    parser.add_argument("--local-dir", default=None, help="Local directory override when backend=local")
    args = parser.parse_args()

    store = build_object_store(args.backend, local_dir=args.local_dir, bucket=args.bucket)
    written = export_all_databases(store)
    for uri in written:
        print(f"Exported: {uri}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
