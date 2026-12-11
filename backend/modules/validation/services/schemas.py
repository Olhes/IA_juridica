"""Schemas Pydantic del contrato de validación sin puntuación heurística."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, model_validator


class ValidationStatus(str, Enum):
    """Estado estructural de la respuesta antes de la capa epistémica."""

    PASSED = "passed"
    WARNED = "warned"
    FAILED = "failed"


class ValidationReport(BaseModel):
    """Informe ligero de validación estructural (sin puntajes heurísticos)."""

    status: ValidationStatus = ValidationStatus.PASSED
    semantic_verification: str = "not_performed"
    warnings: List[str] = Field(default_factory=list)
    processing_time_ms: Optional[float] = None
    validated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ValidatedResponse(BaseModel):
    """Respuesta del pipeline junto con su informe estructural."""

    answer_data: Dict[str, Any]
    validation_report: ValidationReport
    query: str
    language: str = "spanish"
    sources: List[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def ensure_answer_has_content(self) -> "ValidatedResponse":
        if not self.answer_data:
            raise ValueError("answer_data no puede estar vacío")
        return self

    @property
    def is_reliable(self) -> bool:
        """True cuando la respuesta no falló la verificación estructural."""
        return self.validation_report.status != ValidationStatus.FAILED
