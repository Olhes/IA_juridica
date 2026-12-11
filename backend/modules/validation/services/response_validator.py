"""Validador estructural mínimo para respuestas legales.

La verificación sustantiva de vigencia, conflictos y citas recae en la capa
epistémica SAT (`retrieval.epistemic`, `services.citation_verifier`). Este
módulo no calcula puntajes heurísticos ni dispara reescrituras LLM extra.
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Dict, Optional

from .schemas import ValidatedResponse, ValidationReport, ValidationStatus


@dataclass
class ValidationConfig:
    """Configuración del validador estructural."""

    mode: str = "epistemic_only"


class ResponseValidator:
    """Validador estructural sin puntuación heurística ni reintentos LLM."""

    def __init__(self, config: Optional[ValidationConfig] = None):
        self.config = config or ValidationConfig()

    async def validate(
        self,
        response_data: Dict[str, Any],
        rag_result: Dict[str, Any],
        query: str,
        language: str = "spanish",
        enriched_context: Optional[Dict[str, Any]] = None,
    ) -> ValidatedResponse:
        del enriched_context
        t0 = time.monotonic()
        answer_text = self._extract_answer_text(response_data).strip()
        status = ValidationStatus.PASSED if answer_text else ValidationStatus.FAILED
        report = ValidationReport(
            status=status,
            semantic_verification="not_performed",
            warnings=[],
            processing_time_ms=round((time.monotonic() - t0) * 1000, 2),
        )
        return ValidatedResponse(
            answer_data=response_data,
            validation_report=report,
            query=query,
            language=language,
            sources=list(rag_result.get("sources") or []),
        )

    @staticmethod
    def _extract_answer_text(response_data: Dict[str, Any]) -> str:
        if isinstance(response_data, str):
            return response_data
        if "respuesta_espanol" in response_data:
            return str(response_data["respuesta_espanol"])
        if "medidas_inmediatas" in response_data:
            medidas = response_data.get("medidas_inmediatas") or []
            return " ".join(str(m) for m in medidas)
        if "tipo_pension" in response_data:
            pasos = response_data.get("pasos_proceso") or []
            return " ".join(
                str(p.get("descripcion", "")) if isinstance(p, dict) else str(p)
                for p in pasos
            )
        return str(response_data)
