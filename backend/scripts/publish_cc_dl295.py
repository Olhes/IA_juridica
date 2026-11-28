"""Publica el Código Civil (DL 295) convertido con Docling en SAT-graph; --apply publica."""

from argparse import ArgumentParser
from collections import Counter
from datetime import date
from hashlib import sha256
from pathlib import Path

from ingestion.sat_graph.catalog import load_catalog
from ingestion.sat_graph.official_cc import CC, CC_PDF, parse_cc_markdown, verify_cc_pdf
from ingestion.sat_graph.runtime import runtime_sat_store
from ingestion.source_evidence import SourceEvidence
from services.sat_corpus import CorpusEditor, Edition, OfficialEditionSource, Publication, validate_edition


DOCS_DIR = Path(__file__).resolve().parents[1] / "docs" / "sat_candidates"
PDF_PATH = DOCS_DIR / "pdf" / CC_PDF
MD_PATH = DOCS_DIR / "converted" / "pe-codigo-civil-poder-judicial" / "document.md"


def _evidence(pdf: bytes, markdown: str) -> SourceEvidence:
    pdf_hash = verify_cc_pdf(pdf)
    encoded = markdown.encode("utf-8")
    return SourceEvidence(
        1,
        f"pdf-sha256-{pdf_hash}",
        pdf_hash,
        sha256(encoded).hexdigest(),
        len(pdf),
        len(encoded),
        "unverified",
    )


def publish(store, *, pdf_path: Path = PDF_PATH, md_path: Path = MD_PATH, apply: bool = False):
    pdf = pdf_path.read_bytes()
    raw_md = md_path.read_text(encoding="utf-8")
    markdown, components = parse_cc_markdown(raw_md)
    evidence = _evidence(pdf, markdown)

    editor = CorpusEditor(store)
    resources = {r["id"]: r for r in load_catalog()}
    existing = {doc["id"]: doc for doc in editor.list()}
    current = editor.get(CC) if CC in existing else None
    if current and current["evidence_id"] == evidence.evidence_id:
        print(f"{CC}: fuente ya publicada ({current['retrievable']} componentes)")
        return

    draft = validate_edition(
        Edition(
            revision=current["edition"]["revision"] if current else "new:official-source",
            markdown=markdown,
            components=components,
        )
    )
    source = OfficialEditionSource(
        evidence,
        pdf_path.name,
        resources[CC]["url"],
        date(1984, 7, 24),
        resources[CC],
    )
    publication = Publication(
        edition=draft,
        reason="Publicar Código Civil completo (DL 295) convertido con Docling desde edición Poder Judicial.",
    )
    print(CC, Counter(c.kind for c in draft.components))
    if apply:
        result = editor.apply(CC, publication, "importador-oficial-sat", official=source)
        print(f"{CC}: publicado, {result['retrievable']} componentes recuperables")


def main():
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("--apply", action="store_true", help="publicar; por defecto solo valida y muestra el plan")
    args = cli.parse_args()
    publish(runtime_sat_store(), apply=args.apply)


if __name__ == "__main__":
    main()
