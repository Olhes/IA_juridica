"""Lightweight epistemic layer for SAT retrieval.

Makes three properties explicit without introducing LLM latency or breaking
existing retrieval contracts:
1. Epistemic backing of each retrieved item (`axiom` / `fact` / `hypothesis`).
2. Separation of native retrieval scores (`rrf`, `cosine`, `rerank`).
3. Temporal validity windows and Belnap-inspired consistency (`ok` / `conflict` / `incomplete`).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from hashlib import sha256
from typing import Any, Callable, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field

from ingestion.sat_graph.contracts import SNAPSHOT_STATES

EpistemicStatus = Literal["axiom", "fact", "hypothesis"]
ConsistencyState = Literal["ok", "conflict", "incomplete"]
StatusClassifier = Callable[[Mapping[str, Any], str | None], EpistemicStatus | None]

_OFFICIAL_PROVENANCE_STATES = SNAPSHOT_STATES | {"reviewed"}
_FACT_PROVENANCE_STATES = frozenset({"verified_fact", "attested_fact", "fact"})
_HYPOTHESIS_PROVENANCE_STATES = frozenset(
    {
        "assumed_current_documentary",
        "user_approved_documentary",
        "documentary_reference",
        "ai_documentary",
        "interpretive",
        "unverified",
        "catalogued",
    }
)
_HYPOTHESIS_KINDS = frozenset({"note", "editorial_note", "commentary", "inference"})
_UNVERIFIED_TEXT_STATES = frozenset({"draft", "unverified", "needs_review", "rejected"})
_STATUS_ORDER: dict[EpistemicStatus, int] = {
    "hypothesis": 0,
    "fact": 1,
    "axiom": 2,
}


class RetrievalScores(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    rrf: float | None = None
    cosine: float | None = None
    rerank: float | None = None


class ValidityWindow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    valid_from: str | None = None
    valid_to: str | None = None
    snapshot_as_of: str | None = None
    checked_through: str | None = None


class EpistemicConflict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    work_id: str | None = None
    resource_id: str | None = None
    component: str | None = None
    label: str | None = None
    version_ids: list[str] = Field(default_factory=list)
    reason: str
    validity_windows: list[ValidityWindow] = Field(default_factory=list)


class HitEpistemic(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: EpistemicStatus
    consistency: ConsistencyState
    validity: ValidityWindow
    scores: RetrievalScores
    warnings: list[str] = Field(default_factory=list)


class CombinedValidity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    valid_from: str | None = None
    valid_to: str | None = None
    checked_through: str | None = None
    is_complete: bool = False


class EpistemicSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: EpistemicStatus | None
    consistency: ConsistencyState
    as_of: str | None = None
    validity: CombinedValidity
    conflicts: list[EpistemicConflict] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    hit_counts: dict[str, int] = Field(default_factory=dict)


def _iso_date(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def _text_fingerprint(hit: Mapping[str, Any]) -> str | None:
    explicit = hit.get("text_sha256")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    content = hit.get("content")
    if isinstance(content, str):
        normalized = " ".join(content.split())
        return sha256(normalized.encode("utf-8")).hexdigest()
    return None


def _validity_from_mapping(source: Mapping[str, Any]) -> ValidityWindow:
    return ValidityWindow(
        valid_from=_iso_date(source.get("valid_from")),
        valid_to=_iso_date(source.get("valid_to")),
        snapshot_as_of=_iso_date(source.get("snapshot_as_of")),
        checked_through=_iso_date(source.get("checked_through")),
    )


def _scores_from_mapping(raw: Mapping[str, Any] | RetrievalScores | None) -> RetrievalScores:
    if isinstance(raw, RetrievalScores):
        return raw
    if not isinstance(raw, Mapping):
        return RetrievalScores()
    return RetrievalScores(
        rrf=float(raw["rrf"]) if raw.get("rrf") is not None else None,
        cosine=float(raw["cosine"]) if raw.get("cosine") is not None else None,
        rerank=float(raw["rerank"]) if raw.get("rerank") is not None else None,
    )


def intervals_overlap(first: ValidityWindow, second: ValidityWindow) -> bool:
    """Check whether two half-open validity intervals ``[start, end)`` overlap."""
    first_start = first.valid_from or first.snapshot_as_of
    second_start = second.valid_from or second.snapshot_as_of
    first_end = first.valid_to
    second_end = second.valid_to
    first_before_second_end = (
        second_end is None or first_start is None or first_start < second_end
    )
    second_before_first_end = (
        first_end is None or second_start is None or second_start < first_end
    )
    return first_before_second_end and second_before_first_end


def classify_hit_status(
    hit: Mapping[str, Any],
    *,
    as_of: str | date | None = None,
    classifier: StatusClassifier | None = None,
) -> tuple[EpistemicStatus, list[str]]:
    """Assign epistemic status (`axiom`, `fact`, `hypothesis`) from SAT metadata."""
    as_of_iso = _iso_date(as_of) or _iso_date(hit.get("as_of"))
    if classifier is not None:
        custom = classifier(hit, as_of_iso)
        if custom in _STATUS_ORDER:
            return custom, []

    warnings: list[str] = []
    provenance = hit.get("provenance_state")
    kind = str(hit.get("kind") or "").strip().lower()
    version_type = str(hit.get("version_type") or "").strip().lower()
    text_review = str(hit.get("text_review_state") or "").strip().lower()
    validity = _validity_from_mapping(hit)

    if hit.get("historical_quotation"):
        warnings.append("Cita histórica o texto sustituido; no acredita vigencia actual.")
        return "hypothesis", warnings

    if kind in _HYPOTHESIS_KINDS or version_type == "interpretive":
        warnings.append("Nota editorial o contenido interpretativo clasificado como hipótesis.")
        return "hypothesis", warnings

    if text_review in _UNVERIFIED_TEXT_STATES:
        warnings.append(f"Texto con estado de revisión '{text_review}'; tratado como hipótesis.")
        return "hypothesis", warnings

    if provenance in _FACT_PROVENANCE_STATES or hit.get("evidence_kind") == "fact":
        return "fact", warnings

    if provenance in _HYPOTHESIS_PROVENANCE_STATES or provenance is None:
        if provenance is None:
            warnings.append("Falta provenance_state en la evidencia; tratado de forma conservadora como hipótesis.")
        else:
            warnings.append(
                f"Evidencia con procedencia '{provenance}'; no acredita vigencia normativa oficial."
            )
        return "hypothesis", warnings

    if provenance in _OFFICIAL_PROVENANCE_STATES:
        if validity.valid_to is not None and (as_of_iso is None or as_of_iso >= validity.valid_to):
            warnings.append(
                f"Versión cerrada en {validity.valid_to}; fuera de vigencia para la consulta."
            )
            return "hypothesis", warnings
        if validity.valid_from is not None and as_of_iso is not None and as_of_iso < validity.valid_from:
            warnings.append(
                f"Versión inicia vigencia en {validity.valid_from}, posterior a as_of={as_of_iso}."
            )
            return "hypothesis", warnings
        if validity.checked_through is not None and as_of_iso is not None and as_of_iso > validity.checked_through:
            warnings.append(
                f"Cobertura verificada hasta {validity.checked_through}, anterior a as_of={as_of_iso}."
            )
            return "hypothesis", warnings
        if validity.valid_from is None and validity.snapshot_as_of is None:
            warnings.append("Sin fecha de vigencia ni snapshot_as_of explícito en metadatos.")
        return "axiom", warnings

    warnings.append(
        f"Estado de procedencia no reconocido '{provenance}'; tratado como hipótesis."
    )
    return "hypothesis", warnings


def evaluate_hit_epistemic(
    hit: Mapping[str, Any],
    *,
    scores: Mapping[str, Any] | RetrievalScores | None = None,
    as_of: str | date | None = None,
    in_conflict: bool = False,
    classifier: StatusClassifier | None = None,
) -> HitEpistemic:
    as_of_iso = _iso_date(as_of) or _iso_date(hit.get("as_of"))
    validity = _validity_from_mapping(hit)
    status, warnings = classify_hit_status(hit, as_of=as_of_iso, classifier=classifier)
    score_obj = _scores_from_mapping(
        scores if scores is not None else hit.get("retrieval_scores")
    )

    missing_temporal = validity.valid_from is None and validity.snapshot_as_of is None
    missing_as_of_coverage = as_of_iso is not None and validity.checked_through is None
    missing_provenance = hit.get("provenance_state") is None

    if in_conflict:
        consistency: ConsistencyState = "conflict"
    elif (
        missing_temporal
        or missing_as_of_coverage
        or missing_provenance
        or hit.get("provenance_state") in _HYPOTHESIS_PROVENANCE_STATES
        or str(hit.get("text_review_state") or "").strip().lower() in _UNVERIFIED_TEXT_STATES
    ):
        consistency = "incomplete"
        if missing_as_of_coverage and not any("checked_through" in w for w in warnings):
            warnings.append("Falta checked_through para verificar cobertura a la fecha as_of.")
    else:
        consistency = "ok"

    return HitEpistemic(
        status=status,
        consistency=consistency,
        validity=validity,
        scores=score_obj,
        warnings=list(dict.fromkeys(warnings)),
    )


def _component_key(hit: Mapping[str, Any]) -> tuple[str, ...] | None:
    work_id = hit.get("work_id")
    if isinstance(work_id, str) and work_id:
        return ("work", work_id)
    resource_id = hit.get("resource_id")
    component = hit.get("component")
    if isinstance(resource_id, str) and resource_id and isinstance(component, str) and component:
        return ("component", resource_id, component)
    return None


def detect_hit_conflicts(hits: Sequence[Mapping[str, Any]]) -> list[EpistemicConflict]:
    """Detect overlapping validity windows with divergent text for the same component."""
    grouped: dict[tuple[str, ...], list[Mapping[str, Any]]] = defaultdict(list)
    for hit in hits:
        key = _component_key(hit)
        if key is not None:
            grouped[key].append(hit)

    conflicts: list[EpistemicConflict] = []
    for key in sorted(grouped):
        group = grouped[key]
        if len(group) < 2:
            continue
        conflicting_versions: list[str] = []
        windows: list[ValidityWindow] = []
        seen_pairs = False
        for i in range(len(group)):
            first = group[i]
            win_a = _validity_from_mapping(first)
            sig_a = _text_fingerprint(first)
            for j in range(i + 1, len(group)):
                second = group[j]
                win_b = _validity_from_mapping(second)
                sig_b = _text_fingerprint(second)
                if sig_a is not None and sig_b is not None and sig_a == sig_b:
                    continue
                if intervals_overlap(win_a, win_b):
                    seen_pairs = True
                    for item, win in ((first, win_a), (second, win_b)):
                        vid = str(item.get("version_id") or item.get("id") or "unknown")
                        if vid not in conflicting_versions:
                            conflicting_versions.append(vid)
                            windows.append(win)
        if seen_pairs:
            sample = group[0]
            conflicts.append(
                EpistemicConflict(
                    work_id=sample.get("work_id"),
                    resource_id=sample.get("resource_id"),
                    component=sample.get("component"),
                    label=sample.get("label"),
                    version_ids=sorted(conflicting_versions),
                    reason="overlapping_divergent_versions",
                    validity_windows=windows,
                )
            )
    return conflicts


def _version_text_signature(
    version: Mapping[str, Any],
    nodes: Mapping[str, Mapping[str, Any]],
    outgoing: Mapping[tuple[str, str], Sequence[str]],
    language: str,
) -> str | None:
    texts = [
        nodes[target]
        for target in outgoing.get((version["id"], "has_text"), ())
        if target in nodes and nodes[target].get("language") == language
    ]
    if len(texts) != 1:
        return None
    text_body = texts[0].get("text")
    if not isinstance(text_body, str):
        return None
    return sha256(" ".join(text_body.split()).encode("utf-8")).hexdigest()


def detect_snapshot_conflicts(
    nodes: Mapping[str, Mapping[str, Any]],
    outgoing: Mapping[tuple[str, str], Sequence[str]],
    plan: Any,
) -> list[EpistemicConflict]:
    """Read-only mirror of `SATRetriever.eligible()` to surface suppressed version conflicts."""
    as_of = getattr(plan, "as_of", None)
    when = _iso_date(as_of)
    scope = getattr(plan, "scope", "PE")
    language = getattr(plan, "language", "es")
    resource_ids = set(getattr(plan, "resource_ids", ()) or ())
    component = getattr(plan, "component", None)

    groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for node in nodes.values():
        if node.get("editorial_superseded_by"):
            continue
        if node.get("type") != "CTV" or node.get("scope") != scope:
            continue
        prov = node.get("provenance_state")
        if when is None and prov in _OFFICIAL_PROVENANCE_STATES:
            groups[node["work_id"]].append(node)
        elif when is not None and prov == "user_attested_snapshot" and node.get("snapshot_as_of") == when:
            groups[node["work_id"]].append(node)
        elif when is not None and prov == "reviewed":
            v_from = node.get("valid_from")
            v_to = node.get("valid_to")
            if v_from is not None and v_from <= when and (v_to is None or when < v_to):
                groups[node["work_id"]].append(node)

    conflicts: list[EpistemicConflict] = []
    for wid in sorted(groups):
        work = nodes.get(wid) or {}
        if resource_ids and work.get("resource_id") not in resource_ids:
            continue
        if component is not None and work.get("component") != component:
            continue

        versions = list(groups[wid])
        if len(versions) < 2:
            continue

        if when is None:
            open_reviewed = [
                v
                for v in versions
                if v.get("provenance_state") == "reviewed" and v.get("valid_to") is None
            ]
            keys = [v.get("snapshot_as_of") or v.get("valid_from") or "" for v in versions]
            newest = max(keys)
            tied_newest = [v for v, key in zip(versions, keys) if key == newest] if newest else versions
            competing = tied_newest if len(tied_newest) > 1 else (open_reviewed if len(open_reviewed) > 1 else [])
        else:
            competing = versions

        if len(competing) < 2:
            continue

        sigs = [_version_text_signature(v, nodes, outgoing, language) for v in competing]
        has_divergence = len(set(sigs)) > 1 or any(sig is None for sig in sigs)
        reason = "overlapping_divergent_versions" if has_divergence else "ambiguous_overlapping_versions"
        conflicts.append(
            EpistemicConflict(
                work_id=wid,
                resource_id=work.get("resource_id"),
                component=work.get("component"),
                label=work.get("label"),
                version_ids=sorted(str(v["id"]) for v in competing),
                reason=reason,
                validity_windows=[_validity_from_mapping(v) for v in competing],
            )
        )
    return conflicts


def _combine_validity(
    hit_states: Sequence[HitEpistemic],
    as_of_iso: str | None,
) -> tuple[CombinedValidity, list[str]]:
    if not hit_states:
        return CombinedValidity(is_complete=False), []

    lowers: list[str] = []
    uppers: list[str] = []
    checked: list[str] = []
    missing_lower = False

    for state in hit_states:
        lower = state.validity.valid_from or state.validity.snapshot_as_of
        if lower is not None:
            lowers.append(lower)
        else:
            missing_lower = True
        if state.validity.valid_to is not None:
            uppers.append(state.validity.valid_to)
        if state.validity.checked_through is not None:
            checked.append(state.validity.checked_through)

    combined_from = max(lowers) if lowers else None
    combined_to = min(uppers) if uppers else None
    combined_checked = min(checked) if checked else None
    warnings: list[str] = []

    disjoint = combined_from is not None and combined_to is not None and combined_from >= combined_to
    if disjoint:
        warnings.append(
            f"Las vigencias del conjunto recuperado no se solapan ({combined_from} .. {combined_to})."
        )
    if missing_lower:
        warnings.append("Algunas evidencias recuperadas no tienen fecha de vigencia ni snapshot_as_of.")
    if as_of_iso is not None and (
        len(checked) < len(hit_states)
        or (combined_checked is not None and as_of_iso > combined_checked)
    ):
        warnings.append(
            f"La cobertura temporal verificada del conjunto es parcial para as_of={as_of_iso}."
        )

    is_complete = (
        not missing_lower
        and not disjoint
        and (as_of_iso is None or (len(checked) == len(hit_states) and (combined_checked is None or as_of_iso <= combined_checked)))
    )
    return (
        CombinedValidity(
            valid_from=combined_from,
            valid_to=combined_to,
            checked_through=combined_checked,
            is_complete=is_complete,
        ),
        warnings,
    )


def summarize_epistemic(
    hits: Sequence[Mapping[str, Any]],
    *,
    as_of: str | date | None = None,
    extra_conflicts: Sequence[EpistemicConflict] = (),
    classifier: StatusClassifier | None = None,
) -> EpistemicSummary:
    _, summary = annotate_hits(
        hits,
        as_of=as_of,
        extra_conflicts=extra_conflicts,
        classifier=classifier,
    )
    return summary


def annotate_hits(
    hits: Sequence[Mapping[str, Any]],
    *,
    scores_by_id: Mapping[str, Mapping[str, Any] | RetrievalScores] | None = None,
    as_of: str | date | None = None,
    extra_conflicts: Sequence[EpistemicConflict] = (),
    classifier: StatusClassifier | None = None,
) -> tuple[list[dict[str, Any]], EpistemicSummary]:
    """Attach epistemic metadata and native retrieval scores to each hit and compute a query summary."""
    as_of_iso = _iso_date(as_of)
    hit_conflicts = detect_hit_conflicts(hits)

    merged_conflicts: list[EpistemicConflict] = []
    seen_conflict_keys: set[tuple[str | None, tuple[str, ...]]] = set()
    for conflict in (*hit_conflicts, *extra_conflicts):
        ckey = (conflict.work_id, tuple(conflict.version_ids))
        if ckey not in seen_conflict_keys:
            seen_conflict_keys.add(ckey)
            merged_conflicts.append(conflict)

    conflicting_works = {c.work_id for c in merged_conflicts if c.work_id}
    conflicting_versions = {vid for c in merged_conflicts for vid in c.version_ids}

    annotated: list[dict[str, Any]] = []
    hit_states: list[HitEpistemic] = []
    for hit in hits:
        hit_id = hit.get("id")
        raw_scores = (
            scores_by_id.get(hit_id)
            if scores_by_id is not None and hit_id is not None
            else hit.get("retrieval_scores")
        )
        in_conflict = (
            (hit.get("work_id") in conflicting_works)
            or (hit.get("version_id") in conflicting_versions)
        )
        state = evaluate_hit_epistemic(
            hit,
            scores=raw_scores,
            as_of=as_of_iso,
            in_conflict=in_conflict,
            classifier=classifier,
        )
        hit_states.append(state)
        annotated.append(
            {
                **hit,
                "retrieval_scores": state.scores.model_dump(),
                "epistemic": state.model_dump(),
            }
        )

    counts = {
        "total": len(hit_states),
        "axiom": sum(s.status == "axiom" for s in hit_states),
        "fact": sum(s.status == "fact" for s in hit_states),
        "hypothesis": sum(s.status == "hypothesis" for s in hit_states),
    }
    conservative_status: EpistemicStatus | None = (
        min((s.status for s in hit_states), key=lambda st: _STATUS_ORDER[st])
        if hit_states
        else None
    )
    combined_validity, validity_warnings = _combine_validity(hit_states, as_of_iso)

    warnings: list[str] = []
    for conflict in merged_conflicts:
        target = conflict.label or conflict.work_id or conflict.component or "componente"
        warnings.append(
            f"Conflicto de versiones solapadas y divergentes en {target} ({', '.join(conflict.version_ids)})."
        )
    warnings.extend(validity_warnings)
    for state in hit_states:
        warnings.extend(state.warnings)

    if merged_conflicts:
        consistency: ConsistencyState = "conflict"
    elif (
        not hit_states
        or not combined_validity.is_complete
        or any(s.consistency != "ok" for s in hit_states)
    ):
        consistency = "incomplete"
    else:
        consistency = "ok"

    summary = EpistemicSummary(
        status=conservative_status,
        consistency=consistency,
        as_of=as_of_iso,
        validity=combined_validity,
        conflicts=merged_conflicts,
        warnings=list(dict.fromkeys(warnings)),
        hit_counts=counts,
    )
    return annotated, summary
