"""Unit tests for the lean epistemic-only ResponseValidator (no heuristic scoring)."""

import pytest

from modules.validation.services.response_validator import ResponseValidator, ValidationConfig
from modules.validation.services.schemas import ValidationStatus


@pytest.mark.asyncio
async def test_validator_passes_non_empty_sat_answer_without_heuristic_scores():
    validator = ResponseValidator(config=ValidationConfig(mode="epistemic_only"))
    result = await validator.validate(
        response_data={"respuesta_espanol": "El artículo 923 del Código Civil regula la propiedad."},
        rag_result={"method": "sat", "sources": ["Código Civil"], "documents": [{"content": "Art. 923"}]},
        query="¿Qué regula el artículo 923 del Código Civil?",
        language="spanish",
    )

    assert result.is_reliable is True
    assert result.validation_report.status == ValidationStatus.PASSED
    assert result.validation_report.semantic_verification == "not_performed"
    assert result.validation_report.warnings == []
    dumped = result.validation_report.model_dump()
    assert "confidence_score" not in dumped
    assert "hallucination_risk" not in dumped
    assert "cross_check" not in dumped
    assert result.sources == ["Código Civil"]


@pytest.mark.asyncio
async def test_validator_marks_empty_answer_as_failed():
    validator = ResponseValidator()
    result = await validator.validate(
        response_data={"respuesta_espanol": "   "},
        rag_result={"method": "sat", "sources": [], "documents": []},
        query="Consulta vacía",
        language="spanish",
    )

    assert result.validation_report.status == ValidationStatus.FAILED
    assert result.is_reliable is False
