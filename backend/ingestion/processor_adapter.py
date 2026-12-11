"""Portable document-processing boundary so slim runtimes can omit Docling/PyTorch.

Local development and full-VM deployments default to `docling`. Slim serverless
containers (e.g., Cloud Run API without torch/docling) can set
`DOCUMENT_PROCESSOR_BACKEND=disabled` or omit Docling without breaking startup.
"""

from __future__ import annotations

import os
from typing import Any, Protocol, runtime_checkable


class DocumentProcessorUnavailableError(RuntimeError):
    """Raised when document conversion is requested on a runtime without an active processor."""


@runtime_checkable
class DocumentProcessor(Protocol):
    SUPPORTED_IMAGE_FORMATS: set[str]
    SUPPORTED_DOC_FORMATS: set[str]

    async def process_document(self, file_path: str, *, write_output: bool = True) -> str: ...

    async def process_document_detailed(self, file_path: str) -> dict[str, Any]: ...


def build_document_processor(provider: str | None = None) -> DocumentProcessor:
    """Instantiate the configured document processor adapter lazily."""
    selected = (provider or os.getenv("DOCUMENT_PROCESSOR_BACKEND", "docling")).strip().lower()
    if selected in {"disabled", "none", "off"}:
        raise DocumentProcessorUnavailableError(
            "Document ingestion is disabled in this runtime (DOCUMENT_PROCESSOR_BACKEND=disabled). "
            "Run ingestion locally or on a worker with Docling enabled."
        )
    if selected == "docling":
        try:
            from ingestion.docling_processor import LegalPDFProcessor
        except ImportError as exc:
            raise DocumentProcessorUnavailableError(
                "Local Docling dependencies are not installed in this container. "
                "Install full dependencies or route ingestion to a Docling worker."
            ) from exc
        return LegalPDFProcessor()
    raise ValueError(
        f"Unsupported DOCUMENT_PROCESSOR_BACKEND: {selected!r} (expected 'docling' or 'disabled')"
    )
