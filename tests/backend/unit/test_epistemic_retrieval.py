from copy import deepcopy

import pytest

from retrieval.epistemic import (
    RetrievalScores,
    ValidityWindow,
    annotate_hits,
    classify_hit_status,
    detect_hit_conflicts,
    intervals_overlap,
    summarize_epistemic,
)
from retrieval.sat import RankStages, SATRetriever, SearchPlan
from retrieval.sat_chat import SATChatRetriever
from tests.backend.fixtures.sat_store import FixtureSATStore as SATGraphStore
from tests.backend.unit.test_sat_graph import amendment, review, staged, unit


def test_classify_hit_status_rules_and_extensible_classifier():
    official = {
        "provenance_state": "reviewed",
        "valid_from": "2024-01-01",
        "valid_to": None,
        "checked_through": "2026-11-12",
    }
    assert classify_hit_status(official, as_of="2025-06-01")[0] == "axiom"

    fact = {"provenance_state": "verified_fact", "valid_from": "2026-01-01"}
    assert classify_hit_status(fact)[0] == "fact"

    historical = {**official, "historical_quotation": True}
    status_hist, warnings_hist = classify_hit_status(historical)
    assert status_hist == "hypothesis"
    assert warnings_hist

    editorial = {**official, "kind": "editorial_note"}
    assert classify_hit_status(editorial)[0] == "hypothesis"

    documentary = {"provenance_state": "assumed_current_documentary"}
    assert classify_hit_status(documentary)[0] == "hypothesis"

    closed = {**official, "valid_to": "2025-01-01"}
    assert classify_hit_status(closed, as_of=None)[0] == "hypothesis"
    assert classify_hit_status(closed, as_of="2024-06-01")[0] == "axiom"
    assert classify_hit_status(closed, as_of="2025-01-01")[0] == "hypothesis"

    missing_meta = {"content": "Sin metadatos de SurrealDB"}
    status_missing, warnings_missing = classify_hit_status(missing_meta)
    assert status_missing == "hypothesis"
    assert warnings_missing

    custom_status, _ = classify_hit_status(
        missing_meta,
        classifier=lambda hit, when: "fact",
    )
    assert custom_status == "fact"


def test_intervals_overlap_and_conflict_detection_distinguishes_adjacent_vs_divergent():
    old_win = ValidityWindow(valid_from="2020-01-01", valid_to="2025-01-01")
    new_win = ValidityWindow(valid_from="2025-01-01", valid_to=None)
    assert intervals_overlap(old_win, new_win) is False

    overlapping = ValidityWindow(valid_from="2024-06-01", valid_to=None)
    assert intervals_overlap(old_win, overlapping) is True

    hits = [
        {
            "id": "tu:1",
            "work_id": "work:art29",
            "resource_id": "pe:ley:30490",
            "component": "art-29",
            "label": "Artículo 29",
            "version_id": "ctv:v1",
            "content": "Texto oficial versión A",
            "provenance_state": "reviewed",
            "valid_from": "2024-01-01",
            "valid_to": None,
            "checked_through": "2026-11-12",
        },
        {
            "id": "tu:2",
            "work_id": "work:art29",
            "resource_id": "pe:ley:30490",
            "component": "art-29",
            "label": "Artículo 29",
            "version_id": "ctv:v2",
            "content": "Texto divergente versión B",
            "provenance_state": "reviewed",
            "valid_from": "2024-06-01",
            "valid_to": None,
            "checked_through": "2026-11-12",
        },
    ]
    conflicts = detect_hit_conflicts(hits)
    assert len(conflicts) == 1
    assert conflicts[0].version_ids == ["ctv:v1", "ctv:v2"]

    annotated, summary = annotate_hits(
        hits,
        scores_by_id={
            "tu:1": RetrievalScores(rrf=0.032, cosine=0.81, rerank=0.92),
            "tu:2": RetrievalScores(rrf=0.028, cosine=0.77, rerank=0.84),
        },
        as_of="2025-01-15",
    )
    assert summary.consistency == "conflict"
    assert summary.status == "axiom"
    assert summary.validity.valid_from == "2024-06-01"
    assert summary.validity.valid_to is None
    assert summary.warnings
    assert all(h["epistemic"]["consistency"] == "conflict" for h in annotated)


def test_summary_uses_most_conservative_status_and_handles_missing_metadata():
    hits = [
        {
            "id": "tu:axiom",
            "work_id": "work:a1",
            "version_id": "ctv:a1",
            "content": "Norma oficial vigente.",
            "provenance_state": "reviewed",
            "valid_from": "2024-01-01",
            "valid_to": None,
            "checked_through": "2026-11-12",
        },
        {
            "id": "tu:partial",
            "work_id": "work:a2",
            "version_id": "ctv:a2",
            "content": "Nota sin fechas ni procedencia.",
        },
    ]
    summary = summarize_epistemic(hits, as_of="2025-05-01")
    assert summary.status == "hypothesis"
    assert summary.consistency == "incomplete"
    assert summary.validity.is_complete is False
    assert summary.hit_counts == {"total": 2, "axiom": 1, "fact": 0, "hypothesis": 1}
    assert summary.warnings


def test_sat_retriever_surfaces_snapshot_conflicts_without_altering_eligibility(tmp_path):
    store = SATGraphStore(tmp_path / "conflict.db")
    old = staged(tmp_path, store, "Protección ficticia anterior", "old")
    old_id = store.review(review(old, [unit("Protección ficticia anterior")]))["version_ids"][0]
    new = staged(tmp_path, store, "Protección ficticia nueva", "new")
    new_id = store.review(amendment(new, "Protección ficticia nueva", old_id))["version_ids"][0]

    snapshot = store.export()
    duplicate = deepcopy(next(n for n in snapshot["nodes"] if n["id"] == new_id))
    duplicate["id"] = "conflicting-version"
    snapshot["nodes"].append(duplicate)

    res = SATRetriever(snapshot).search(SearchPlan(query="protección", as_of="2025-01-01"))
    assert res["state"] == "abstain"
    assert res["hits"] == []
    assert res["epistemic"]["consistency"] == "conflict"
    assert len(res["epistemic"]["conflicts"]) == 1
    assert set(res["epistemic"]["conflicts"][0]["version_ids"]) == {new_id, "conflicting-version"}
    assert res["epistemic"]["warnings"]


@pytest.mark.asyncio
async def test_sat_chat_preserves_native_rrf_cosine_rerank_scores_and_epistemic_summary(tmp_path):
    store = SATGraphStore(tmp_path / "epistemic_chat.sqlite3")
    with store._transaction() as db:
        for key, label, text, historical in (
            ("a1", "Artículo 149°", "Omisión de prestación de alimentos fijados por juez.", False),
            ("a2", "Artículo 445°", "Hurto famélico de alimentos en un restaurante.", False),
            ("a3", "Artículo 564°", "Texto sustituido histórico sobre alimentos.", True),
        ):
            store._node(
                db,
                f"work:{key}",
                "Work",
                {"resource_id": "pe:dl:635", "component": key, "kind": "article", "label": label},
            )
            store._node(
                db,
                f"ctv:{key}",
                "CTV",
                {
                    "work_id": f"work:{key}",
                    "scope": "PE",
                    "provenance_state": "user_attested_snapshot",
                    "snapshot_as_of": "2026-11-12",
                    "valid_from": None,
                    "valid_to": None,
                    "checked_through": "2026-11-12",
                    "historical_quotation": historical,
                    "review_id": "r",
                },
            )
            store._node(
                db,
                f"clv:{key}",
                "CLV",
                {
                    "language": "es",
                    "text": text,
                    "start": 0,
                    "source_url": "https://example.org",
                    "evidence_id": "source",
                },
            )
            store._edge(db, f"ctv:{key}", "has_text", f"clv:{key}", {})

    class FakeVoyage:
        tpm = 120000

        def embed(self, groups, *, input_type="document"):
            if input_type == "query":
                return [[[0.0, 1.0]]], {"requests": 1, "tokens": 5, "cache_hits": 0}
            return [
                [[0.0, 1.0] if "Omisión" in t else [1.0, 0.0] for t in group]
                for group in groups
            ], {"requests": 1, "tokens": 10, "cache_hits": 0}

        def rerank(self, query, docs, *, top_k=5):
            scored = [(i, 0.95 if "Omisión" in d else 0.12) for i, d in enumerate(docs)]
            return sorted(scored, key=lambda pair: -pair[1])[:top_k], {
                "requests": 1,
                "tokens": 12,
                "cache_hits": 0,
            }

    trace = {}
    adapter = SATChatRetriever(store, provider=FakeVoyage())
    res = await adapter.query_with_rerank("incumplimiento de alimentos", trace=trace)

    top_doc = res["documents"][0]
    assert top_doc["document_id"] == "work:a1"
    scores = top_doc["metadata"]["retrieval_scores"]
    assert scores["rrf"] == pytest.approx(top_doc["relevance_score"])
    assert scores["cosine"] == pytest.approx(1.0)
    assert scores["rerank"] == pytest.approx(0.95)
    assert top_doc["metadata"]["epistemic"]["status"] == "axiom"
    assert top_doc["metadata"]["epistemic"]["consistency"] == "ok"
    assert top_doc["metadata"]["epistemic"]["scores"] == scores
    assert res["sat_epistemic"]["status"] == "axiom"
    assert res["sat_epistemic"]["consistency"] == "ok"
    assert res["sat_epistemic"]["conflicts"] == []

    # Metadata-only offline search leaves cosine/rerank as None while preserving rrf.
    offline_engine = SATRetriever(store.export())
    offline = offline_engine.search(
        SearchPlan(query="omisión alimentos", strategy="metadata", structural_units=True),
        stages=RankStages(dense=False, rerank=False),
    )
    first_hit = offline["hits"][0]
    assert first_hit["retrieval_scores"]["rrf"] == pytest.approx(first_hit["score"])
    assert first_hit["retrieval_scores"]["cosine"] is None
    assert first_hit["retrieval_scores"]["rerank"] is None
    assert offline["epistemic"]["status"] == "axiom"

    # Explicit historical citation is classified as hypothesis without blocking retrieval.
    hist = await adapter.query_with_rerank("¿Qué dice el artículo 564 del DL 635?")
    assert hist["documents"]
    assert hist["documents"][0]["metadata"]["epistemic"]["status"] == "hypothesis"
    assert hist["sat_epistemic"]["status"] == "hypothesis"
    assert hist["sat_epistemic"]["warnings"]
