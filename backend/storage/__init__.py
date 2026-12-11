"""Portable object storage abstractions for Dikaria.

Business logic interacts only with the `ObjectStore` protocol so switching
between local filesystem, Google Cloud Storage, or S3-compatible providers
requires only configuration changes.
"""

from storage.object_store import (
    GcsObjectStore,
    LocalObjectStore,
    ObjectStore,
    build_object_store,
)

__all__ = [
    "GcsObjectStore",
    "LocalObjectStore",
    "ObjectStore",
    "build_object_store",
]
