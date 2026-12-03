"""Local BM25S lexical retrieval engine for offline evaluation and tests (no LightRAG)."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger

from config.settings import settings
from retrieval.lexical import BM25Index

try:
    import cohere  # noqa: F401

    COHERE_AVAILABLE = True
except ImportError:
    COHERE_AVAILABLE = False

RERANK_MIN_SCORE = 0.1


class LexicalRAGEngine:
    """Lightweight BM25S lexical retriever with optional Cohere reranking."""

    def __init__(self, working_dir: Optional[str] = None) -> None:
        self.working_dir = Path(working_dir or "./backend/docs/lexical_store")
        self.documents: Dict[str, Dict[str, Any]] = {}
        self.cohere_client: Any = None
        self._local_lexical_cache = None

    @property
    def _documents_store_path(self) -> Path:
        return self.working_dir / "documents.json"

    def _ensure_initialized(self) -> None:
        return None

    async def add_document(
        self,
        content: str,
        metadata: Dict[str, Any],
        document_id: Optional[str] = None,
    ) -> str:
        doc_id = document_id or hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
        self.documents[doc_id] = {
            "content": content,
            "metadata": dict(metadata),
            "chunks": self._chunk_content(content),
        }
        self._local_lexical_cache = None
        self.working_dir.mkdir(parents=True, exist_ok=True)
        self._documents_store_path.write_text(
            json.dumps(self.documents, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return doc_id

    async def query(self, question: str) -> Dict[str, Any]:
        return await self._fallback_query(question)

    async def _fallback_query(self, question: str) -> Dict[str, Any]:
        best_match = None
        best_score = 0.0
        question_words = set(question.lower().split())

        for doc_data in self.documents.values():
            content_words = set(doc_data["content"].lower().split())
            common = question_words & content_words
            score = len(common) / max(len(question_words), 1)
            if score > best_score:
                best_score = score
                best_match = doc_data

        if best_match and best_score > 0.1:
            relevant_text = self._extract_relevant_fragment(best_match["content"], question)
            return {
                "answer": f"Basado en los documentos disponibles: {relevant_text[:500]}...",
                "sources": [best_match["metadata"].get("filename", "Unknown")],
                "confidence": best_score,
                "method": "fallback_keyword",
            }
        return {
            "answer": "No se encontró información relevante en los documentos procesados.",
            "sources": [],
            "confidence": 0.0,
            "method": "fallback_no_match",
        }

    @staticmethod
    def _retrieval_tokens(text: str) -> List[str]:
        normalized = "".join(
            c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c)
        )
        stop = {
            "de", "la", "el", "los", "las", "un", "una", "y", "o", "en",
            "del", "al", "que", "es", "por", "para", "con", "como", "mi", "su",
        }
        return [t for t in re.findall(r"[a-z0-9]+", normalized) if t not in stop]

    def _local_candidates(self, query: str, limit: int) -> List[Dict[str, Any]]:
        """BM25S over all chunks before the candidate budget, with stable tie-breaking."""
        candidates: Dict[str, Dict[str, Any]] = {}
        for doc_id, data in self.documents.items():
            for i, chunk in enumerate(data.get("chunks", [])):
                if not isinstance(chunk, str) or not chunk.strip():
                    continue
                identity = f"{doc_id}_chunk_{i}"
                candidates[identity] = {
                    "id": identity,
                    "document_id": doc_id,
                    "content": chunk,
                    "metadata": data.get("metadata", {}),
                }
        snapshot = tuple((identity, doc["content"]) for identity, doc in candidates.items())
        if self._local_lexical_cache is None or self._local_lexical_cache[0] != snapshot:
            index = BM25Index(dict(snapshot), tokenize=self._retrieval_tokens, k1=1.5, average_floor=1.0)
            hashes = {identity: hashlib.sha256(text.encode()).hexdigest() for identity, text in snapshot}
            self._local_lexical_cache = (snapshot, index, hashes)
        _, index, hashes = self._local_lexical_cache
        scores = index.score(query)
        ranked = sorted(scores, key=lambda identity: (-scores[identity], hashes[identity], identity))
        return [candidates[identity] for identity in ranked[:limit]]

    def _retrieval_result(self, documents: List[Dict[str, Any]], method: str, count: int) -> Dict[str, Any]:
        sources = sorted(
            {d["metadata"].get("filename", d["metadata"].get("title", "Desconocido")) for d in documents}
        )
        return {
            "answer": self._build_context_from_docs(documents) if documents else "No hay evidencia suficiente en el corpus.",
            "documents": documents,
            "rerank_scores": [d["relevance_score"] for d in documents],
            "sources": sources,
            "method": method,
            "total_candidates": count,
        }

    async def query_with_rerank(
        self,
        query: str,
        top_k: Optional[int] = None,
        rerank_candidates: Optional[int] = None,
        trace: Optional[dict] = None,
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        top_k = top_k or settings.RERANK_TOP_K
        budget = rerank_candidates or settings.RERANK_CANDIDATES
        if top_k < 1 or budget < 1:
            raise ValueError("Retrieval limits must be positive")
        local_docs = self._local_candidates(query, budget)
        seen, candidates = set(), []
        for doc in local_docs:
            digest = hashlib.sha256(doc["content"].encode()).hexdigest()
            if digest not in seen:
                seen.add(digest)
                candidates.append(doc)
            if len(candidates) >= budget:
                break
        if trace is not None:
            trace.update(
                local_docs=local_docs,
                candidates=candidates,
                threshold=RERANK_MIN_SCORE,
                rerank=None,
                reranker="none",
            )
        if not candidates:
            return self._retrieval_result([], "no_documents" if not self.documents else "no_match", 0)
        if self.cohere_client and COHERE_AVAILABLE:
            try:
                top_n = len(candidates) if trace is not None else min(top_k, len(candidates))
                result = await self.cohere_client.rerank(
                    query=query,
                    documents=[d["content"] for d in candidates],
                    model=settings.COHERE_RERANK_MODEL,
                    top_n=top_n,
                )
                entries = list(result.results)
                if trace is not None:
                    trace.update(reranker="cohere", rerank=[(e.index, e.relevance_score) for e in entries])
                selected = []
                for entry in entries[:top_k]:
                    if 0 <= entry.index < len(candidates) and RERANK_MIN_SCORE <= entry.relevance_score <= 1:
                        doc = dict(candidates[entry.index])
                        doc["relevance_score"] = entry.relevance_score
                        selected.append(doc)
                if not selected:
                    logger.warning("rerank_no_match: using fallback keyword reranking")
                    if trace is not None:
                        trace["reranker"] = "fallback_keyword"
                    return await self._fallback_rerank(query, candidates, top_k)
                return self._retrieval_result(selected, "cohere_rerank", len(candidates))
            except Exception as error:
                logger.warning("rerank_failed error_type={}", type(error).__name__)
        if trace is not None:
            trace["reranker"] = "fallback_keyword"
        return await self._fallback_rerank(query, candidates, top_k)

    async def _fallback_rerank(self, query: str, candidates: List[Dict[str, Any]], top_k: int) -> Dict[str, Any]:
        terms = set(self._retrieval_tokens(query))
        selected = []
        for candidate in candidates:
            doc = dict(candidate)
            score = len(terms & set(self._retrieval_tokens(doc["content"]))) / max(len(terms), 1)
            if score >= 0.1:
                doc["relevance_score"] = score
                selected.append(doc)
        selected.sort(
            key=lambda d: (-d["relevance_score"], hashlib.sha256(d["content"].encode()).hexdigest(), d["id"])
        )
        return self._retrieval_result(
            selected[:top_k],
            "fallback_keyword_rerank" if selected else "no_match",
            len(candidates),
        )

    def _build_context_from_docs(self, docs: List[Dict[str, Any]]) -> str:
        if not docs:
            return "No se encontraron documentos relevantes."
        parts = []
        for i, doc in enumerate(docs, 1):
            source = doc.get("metadata", {}).get("title", "Fuente desconocida")
            score = doc.get("relevance_score", 0)
            parts.append(f"[Fuente {i}: {source} (relevancia: {score:.2f})]\n{doc['content'][:800]}")
        return "\n\n---\n\n".join(parts)

    def _chunk_content(self, content: str, chunk_size: int = 1000) -> List[str]:
        chunks = []
        current_chunk = ""
        for sentence in content.split(". "):
            if len(current_chunk + sentence) < chunk_size:
                current_chunk += sentence + ". "
            else:
                if current_chunk:
                    chunks.append(current_chunk.strip())
                current_chunk = sentence + ". "
        if current_chunk:
            chunks.append(current_chunk.strip())
        return chunks

    def _extract_relevant_fragment(self, content: str, question: str) -> str:
        question_words = set(question.lower().split())
        best_sentence = ""
        best_score = 0.0
        for sentence in content.split(". "):
            sentence_words = set(sentence.lower().split())
            score = len(question_words & sentence_words) / max(len(question_words), 1)
            if score > best_score and len(sentence) > 50:
                best_score = score
                best_sentence = sentence
        return best_sentence if best_sentence else content[:300]

    def get_cache_revision(self) -> str:
        digest = hashlib.sha256()
        for doc_id in sorted(self.documents):
            digest.update(doc_id.encode("utf-8"))
            digest.update(self.documents[doc_id].get("content", "").encode("utf-8"))
        return digest.hexdigest()[:16]

    def get_stats(self) -> Dict[str, Any]:
        return {"engine": "lexical_bm25s", "documents": len(self.documents)}
