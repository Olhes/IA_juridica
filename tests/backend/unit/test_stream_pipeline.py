"""Tiempos por etapa y stream NDJSON v1 (offline, sin proveedores)."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.legal_queries import PipelineError, answer_query
from services.legal_stream import stream_legal_query
from services.pipeline_telemetry import PipelineTimer


def make_state(*, documents=True, retrieval=None, generation=None):
    docs = [{"content": "Evidencia"}] if documents else []
    optimizer = MagicMock()
    optimizer.get_cached.return_value = None
    optimizer.get_session_stats.return_value = {}
    return SimpleNamespace(
        corpus_state="ready",
        rag_engine=SimpleNamespace(
            documents={"f": {}},
            query_with_rerank=retrieval
            or AsyncMock(return_value={"documents": docs, "method": "fixture"}),
        ),
        context_engineer=SimpleNamespace(
            build_legal_prompt=MagicMock(return_value=("p", {}))
        ),
        legal_agent=SimpleNamespace(
            respond_general=generation
            or AsyncMock(return_value={"respuesta_espanol": "borrador"})
        ),
        response_validator=SimpleNamespace(
            validate=AsyncMock(
                return_value=SimpleNamespace(
                    answer_data={"respuesta_espanol": "validada"},
                    sources=["f"],
                    is_reliable=True,
                    validation_report=SimpleNamespace(
                        model_dump=lambda: {"status": "passed"}
                    ),
                )
            )
        ),
        llm_optimizer=optimizer,
    )


async def test_timer_records_stage_and_notifies_start_and_end():
    seen = []
    ticks = iter([0.0, 0.0, 0.25, 0.25, 0.5])
    timer = PipelineTimer(seen.append, clock=lambda: next(ticks))
    async with timer.stage("retrieval"):
        pass
    assert [(e["stage"], e["status"]) for e in seen] == [
        ("retrieval", "start"),
        ("retrieval", "end"),
    ]
    assert timer.stages == {"retrieval": 250.0}
    assert timer.snapshot()["cache_hit"] is False
    with pytest.raises(ValueError):
        async with timer.stage("inventada"):
            pass


async def test_answer_query_reports_every_stage_in_order_and_timings():
    seen = []
    result = await answer_query(
        make_state(), "Consulta", "spanish", on_stage=seen.append
    )
    assert [(e["stage"], e["status"]) for e in seen] == [
        ("retrieval", "start"),
        ("retrieval", "end"),
        ("generation", "start"),
        ("generation", "end"),
        ("validation", "start"),
        ("validation", "end"),
    ]
    timings = result["metadata"]["timings"]
    assert set(timings["stages"]) == {"retrieval", "generation", "validation"}
    assert timings["cache_hit"] is False and timings["total_ms"] >= 0


async def test_cache_hit_has_timings_and_timings_are_not_cached():
    state = make_state()
    await answer_query(state, "Consulta", "spanish", cache_key="k")
    cached = state.llm_optimizer.cache_response.call_args.args[1]
    assert "timings" not in cached["metadata"]
    state.llm_optimizer.get_cached.return_value = cached
    hit = await answer_query(state, "Consulta", "spanish", cache_key="k")
    assert hit["cached"] is True and hit["metadata"]["timings"]["cache_hit"] is True


@pytest.mark.parametrize(
    ("state", "code"),
    [
        (
            make_state(retrieval=AsyncMock(side_effect=RuntimeError("PRIVADO"))),
            "RETRIEVAL_UNAVAILABLE",
        ),
        (
            make_state(generation=AsyncMock(side_effect=RuntimeError("PRIVADO"))),
            "GENERATION_UNAVAILABLE",
        ),
    ],
)
async def test_pipeline_errors_carry_stable_code(state, code):
    with pytest.raises(PipelineError) as error:
        await answer_query(state, "Consulta", "spanish")
    assert error.value.code == code and "PRIVADO" not in error.value.detail


async def collect(**overrides):
    async def persist(_result):
        return None

    options = dict(
        run_pipeline=lambda on_stage: answer_query(
            make_state(), "Consulta", "spanish", on_stage=on_stage
        ),
        extract_text=lambda result: result["response"]["respuesta_espanol"],
        persist=persist,
        request_id="req",
        language="spanish",
        timeout_s=5,
    )
    options.update(overrides)
    return [json.loads(line) async for line in stream_legal_query(**options)]


async def test_stream_emits_stages_before_validated_text_then_done():
    events = await collect()
    types = [e["type"] for e in events]
    assert types[0] == "meta" and types[-3:] == ["chunk", "final", "done"]
    assert types[1:-3] and set(types[1:-3]) == {"stage"}
    assert [e["seq"] for e in events] == list(range(len(events)))
    assert {e["request_id"] for e in events} == {"req"}
    assert "borrador" not in json.dumps(events)
    assert events[-3]["delta"] == "validada"
    assert events[-2]["data"]["metadata"]["timings"]["stages"]["validation"] >= 0


async def test_stream_failures_become_a_single_error_event_with_code():
    async def failing(_on_stage):
        raise PipelineError(503, "Legal retrieval unavailable", "RETRIEVAL_UNAVAILABLE")

    events = await collect(run_pipeline=failing)
    assert [e["type"] for e in events] == ["meta", "error", "done"]
    assert events[1]["code"] == "RETRIEVAL_UNAVAILABLE"
    assert events[1]["retryable"] is True

    async def crashing(_on_stage):
        raise RuntimeError("PRIVADO")

    events = await collect(run_pipeline=crashing)
    assert events[1]["code"] == "INTERNAL_ERROR" and events[1]["retryable"] is False
    assert "PRIVADO" not in json.dumps(events)


async def test_stream_times_out_and_cancels_the_pipeline():
    cancelled = asyncio.Event()

    async def slow(_on_stage):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    events = await collect(run_pipeline=slow, timeout_s=0.05)
    assert [e["type"] for e in events] == ["meta", "error", "done"]
    assert events[1]["code"] == "TIMEOUT" and events[1]["retryable"] is True
    assert cancelled.is_set()


async def test_persistence_failure_is_an_error_not_a_final():
    async def persist(_result):
        raise RuntimeError("DB")

    events = await collect(persist=persist)
    assert "final" not in [e["type"] for e in events]
    assert events[-2]["type"] == "error"


async def test_answer_includes_verified_citations_and_evidence_excerpts():
    document = {
        "content": "Prelación de obligados (Art. 475 CC). " + "texto " * 80,
        "metadata": {"title": "Guía de pensión"},
        "relevance_score": 0.8,
    }
    state = make_state(retrieval=AsyncMock(return_value={"documents": [document], "method": "fixture"}))
    state.response_validator.validate.return_value.answer_data = {
        "respuesta_espanol": "Rige el artículo 475 del Código Civil y la Ley 99999."
    }
    metadata = (await answer_query(state, "Consulta", "spanish"))["metadata"]
    statuses = {c["key"]: c["status"] for c in metadata["citations"]}
    assert statuses == {"cc:art:475": "verified", "ley:99999": "unverified"}
    assert metadata["citations"][0]["source"] == "Guía de pensión"
    (evidence,) = metadata["evidence"]
    assert evidence["source"] == "Guía de pensión" and evidence["relevance"] == 0.8
    assert len(evidence["excerpt"]) <= 240 and "Art. 475" in evidence["excerpt"]


async def test_answer_without_documents_has_no_citations_or_evidence():
    state = make_state(documents=False)
    metadata = (await answer_query(state, "Consulta", "spanish"))["metadata"]
    assert metadata["evidence_status"] == "insufficient_evidence"
    assert metadata["citations"] == [] and metadata["evidence"] == []

async def test_answer_uses_selected_sat_retriever():
    state = make_state()
    sat = AsyncMock(return_value={"documents": [{"content": "Registro de alimentos",
                     "metadata": {"title": "Ley 28970", "retrieval_origin": "sat"}}],
                     "method": "sat", "sat_as_of": "2026-11-12", "sat_warning": "corte"})
    state.query_retriever = SimpleNamespace(query_with_rerank=sat)
    result = await answer_query(state, "Consulta", "spanish")
    sat.assert_awaited_once()
    state.rag_engine.query_with_rerank.assert_not_awaited()
    assert result["metadata"]["retrieval_method"] == "sat"
    assert result["metadata"]["sat_as_of"] == "2026-11-12"
    assert result["metadata"]["evidence"][0]["origin"] == "sat"


async def test_sat_exact_enumeration_is_used_as_guidance_for_generation():
    state = make_state()
    citation = "Artículo 8 de la Ley 30364, inciso d)"
    text = f"**{citation}:**\n\n1. Alfa\n2. Beta"
    state.query_retriever = SimpleNamespace(query_with_rerank=AsyncMock(return_value={
        "method": "sat", "sat_reference": {"citation": citation, "status": "exact"},
        "verbatim_answer": text, "documents": [
            {"content": "d) Supuestos\n1. Alfa\n2. Beta", "metadata": {"citation": citation}},
        ],
    }))
    state.response_validator.validate.return_value.answer_data = {"respuesta_espanol": "Texto distinto"}
    result = await answer_query(state, "Enumera los supuestos", "spanish")
    state.legal_agent.respond_general.assert_awaited_once()
    assert text in state.legal_agent.respond_general.call_args.kwargs["enriched_prompt"]
    assert result["response"]["respuesta_espanol"] == "Texto distinto"


async def test_sat_complete_enumeration_is_not_duplicated_in_prompt():
    state = make_state()
    citation = 'Artículo 8 de la Ley 30364, inciso d)'
    body = '1. Alfa\n2. Beta'
    state.query_retriever = SimpleNamespace(query_with_rerank=AsyncMock(return_value={
        'method': 'sat', 'sat_reference': {'citation': citation, 'status': 'exact'},
        'verbatim_answer': f'**{citation}:**\n\n{body}',
        'answer': f'd) Supuestos\n{body}',
        'documents': [{'content': f'd) Supuestos\n{body}', 'metadata': {'citation': citation}}],
    }))
    await answer_query(state, 'Enumera los supuestos', 'spanish')
    call = state.legal_agent.respond_general.call_args.kwargs
    assert body not in call['enriched_prompt']
    assert body in call['context']['answer']


async def test_live_deltas_arrive_before_final_and_only_final_is_persisted():
    from services.stream_guard import guard_stream

    released = asyncio.Event()
    saved = []

    async def run(_stage, delta):
        await delta("Primer fragmento")
        await released.wait()
        await delta(" y segundo")
        return {"response": "Texto revisado"}

    async def persist(value):
        saved.append(value)

    source = stream_legal_query(run_pipeline=run, extract_text=lambda r: r["response"],
                                persist=persist, request_id="req", language="spanish",
                                timeout_s=5, live_text=True)
    stream = guard_stream(source, extract_text=lambda r: r["response"],
                          request_id="req", idle_timeout_s=5, live_text=True)
    assert json.loads(await anext(stream))["type"] == "meta"
    assert json.loads(await anext(stream))["delta"] == "Primer fragmento"
    assert saved == []
    released.set()
    events = [json.loads(line) async for line in stream]
    assert [e["type"] for e in events] == ["chunk", "final", "done"]
    assert saved == [{"response": "Texto revisado"}]


async def test_sat_section_consolidates_citations_without_truncating_source():
    state = make_state()
    title = "Artículo 7 del Decreto Supremo 024-2021-MIMP, numeral 7.2"
    section = {"title": title, "path": ["Decreto Supremo 024-2021-MIMP", "Artículo 7", "Numeral 7.2"],
               "version_id": "ctv:test", "source_url": "https://example.org"}
    content = "- 7.2 Deberes\n- a. " + "Texto completo. " * 30 + "\n- e. Último literal."
    state.query_retriever = SimpleNamespace(query_with_rerank=AsyncMock(return_value={
        "method": "sat", "sat_reference": {"citation": title, "status": "exact"},
        "documents": [{"content": content, "metadata": {
            "retrieval_origin": "sat", "citation": title, "sat_section": section,
        }}],
    }))
    state.response_validator.validate.return_value.answer_data = {
        "respuesta_espanol": f"{title}. También se menciona la Ley 99999.",
    }
    citation, other = (await answer_query(state, "Consulta", "spanish"))["metadata"]["citations"]
    assert citation["sat_section"] == {**section, "text": content}
    assert citation["status"] == "verified"
    assert other["key"] == "ley:99999" and other["status"] == "unverified"

async def test_evidence_reports_retrieval_origin_and_cited_jurisprudence():
    graph = {"content": "Resolvió la Casación 2154-2018, Arequipa.", "metadata": {"title": "Grafo", "retrieval_origin": "lightrag"}, "relevance_score": 0.7}
    lexical = {"content": "Texto sin jurisprudencia.", "metadata": {"title": "Léxico"}, "relevance_score": 0.4}
    state = make_state(retrieval=AsyncMock(return_value={"documents": [graph, lexical], "method": "cohere_rerank"}))
    metadata = (await answer_query(state, "Consulta", "spanish"))["metadata"]
    first, second = metadata["evidence"]
    assert (first["origin"], first["jurisprudence"]) == ("lightrag", ["casacion:2154-2018"])
    assert (second["origin"], second["jurisprudence"]) == ("lexical", [])
    assert metadata["retrieval_method"] == "cohere_rerank"


async def test_sat_epistemic_guides_prompt_propagates_warnings_and_blocks_conflict_cache():
    epistemic_conflict = {
        "status": "hypothesis",
        "consistency": "conflict",
        "as_of": None,
        "validity": {"valid_from": "2024-01-01", "valid_to": None, "checked_through": None, "is_complete": False},
        "conflicts": [{"work_id": "work:a29", "label": "Artículo 29", "version_ids": ["ctv:1", "ctv:2"], "reason": "overlapping_divergent_versions", "validity_windows": []}],
        "warnings": ["Conflicto de versiones solapadas y divergentes en Artículo 29 (ctv:1, ctv:2)."],
        "hit_counts": {"total": 1, "axiom": 0, "fact": 0, "hypothesis": 1},
    }
    doc_epistemic = {
        "status": "hypothesis",
        "consistency": "conflict",
        "validity": {"valid_from": "2024-01-01", "valid_to": None, "snapshot_as_of": None, "checked_through": None},
        "scores": {"rrf": 0.03, "cosine": 0.85, "rerank": 0.91},
        "warnings": ["Cita histórica o texto sustituido; no acredita vigencia actual."],
    }
    state = make_state()
    state.query_retriever = SimpleNamespace(
        query_with_rerank=AsyncMock(
            return_value={
                "method": "sat",
                "sat_as_of": None,
                "sat_epistemic": epistemic_conflict,
                "documents": [
                    {
                        "content": "Artículo 29 texto divergente.",
                        "relevance_score": 0.03,
                        "metadata": {
                            "title": "Ley 30490",
                            "retrieval_origin": "sat",
                            "epistemic": doc_epistemic,
                            "retrieval_scores": doc_epistemic["scores"],
                        },
                    }
                ],
            }
        )
    )
    result = await answer_query(state, "Consulta conflictiva", "spanish", cache_key="conflict-key")
    prompt = state.legal_agent.respond_general.call_args.kwargs["enriched_prompt"]
    assert "Advertencia epistémica (conflicto) (Artículo 29)" in prompt
    assert "Advertencia epistémica (hipótesis)" in prompt
    assert result["metadata"]["sat_epistemic"] == epistemic_conflict
    assert result["metadata"]["evidence"][0]["epistemic"] == doc_epistemic
    assert result["metadata"]["evidence"][0]["retrieval_scores"] == doc_epistemic["scores"]
    assert epistemic_conflict["warnings"][0] in result["validation"]["warnings"]
    state.llm_optimizer.cache_response.assert_not_called()


async def test_sat_epistemic_conflict_abstention_surfaces_conflict_reason():
    state = make_state(documents=False)
    warning = "Conflicto de versiones solapadas y divergentes en Artículo 1 (ctv:a, ctv:b)."
    state.query_retriever = SimpleNamespace(
        query_with_rerank=AsyncMock(
            return_value={
                "method": "sat",
                "documents": [],
                "sat_epistemic": {
                    "status": None,
                    "consistency": "conflict",
                    "as_of": "2025-01-01",
                    "validity": {"valid_from": None, "valid_to": None, "checked_through": None, "is_complete": False},
                    "conflicts": [{"work_id": "work:1", "label": "Artículo 1", "version_ids": ["ctv:a", "ctv:b"], "reason": "overlapping_divergent_versions", "validity_windows": []}],
                    "warnings": [warning],
                    "hit_counts": {"total": 0, "axiom": 0, "fact": 0, "hypothesis": 0},
                },
            }
        )
    )
    result = await answer_query(state, "Consulta abstención", "spanish")
    assert result["response"]["respuesta_espanol"] == warning
    assert warning in result["validation"]["warnings"]
    assert result["metadata"]["sat_epistemic"]["consistency"] == "conflict"
