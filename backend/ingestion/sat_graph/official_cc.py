"""Parser estructural oficial del Código Civil (DL 295) desde Markdown Docling."""

from hashlib import sha256
import re

from services.sat_corpus import Component, Edition, validate_edition

CC = "pe:dl:295"
CC_PDF = "pe-codigo-civil-poder-judicial.pdf"
CC_PDF_HASH = "31bfaf12bc834ba71e41143fe6e42376bf56d1378cbe08ae66fee562a69c2055"

_ROMAN = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X")
_EXPECTED_ARTICLES = [
    *_ROMAN,
    *(str(n) for n in range(1, 142)),
    "141-A",
    *(str(n) for n in range(142, 2123)),
]

_ARTICLE_RE = re.compile(
    r"^(?:#{1,6}\s+)?Art[íi]culo\s+([IVXLCDM]+|\d+(?:-[A-Za-z]+)?)\.-?\s*(.*)$"
)
_LIBRO_RE = re.compile(r"^(?:#{1,6}\s+)?(LIBRO\s+[IVXLCDM]+\b.*)$", re.IGNORECASE)
_SECCION_RE = re.compile(r"^(?:#{1,6}\s+)?(SECCI[ÓO]N\s+\S+.*)$", re.IGNORECASE)
_TITULO_RE = re.compile(
    r"^(?:#{1,6}\s+)?(T[ÍI]TULO\s+(?:PRELIMINAR|FINAL|[UÚ]NICO|[IVXLCDM]+)\b.*)$",
    re.IGNORECASE,
)
_CAPITULO_RE = re.compile(
    r"^(?:#{1,6}\s+)?(CAP[ÍI]TULO\s+(?:[UÚ]NICO|[IVXLCDM]+|\w+)\b.*)$",
    re.IGNORECASE,
)
_SUBCAPITULO_RE = re.compile(
    r"^(?:#{1,6}\s+)?(SUBCAP[ÍI]TULO\s+\S+.*)$", re.IGNORECASE
)
_NOTE_RE = re.compile(r"(?m)^\(\*\)")
_PART_RE = re.compile(r"(?m)^(\d+|[a-zñ])[.)]\s+")

_DEPTH = {
    "libro": 10,
    "titulo_top": 10,
    "seccion": 20,
    "titulo": 30,
    "capitulo": 40,
    "subcapitulo": 50,
}


def _line_spans(markdown: str) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    pos = 0
    for line in markdown.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        spans.append((pos, pos + len(stripped), stripped))
        pos += len(line)
    return spans


def _add_sequential_parts(
    components: list[dict], article: dict, text: str
) -> None:
    note = _NOTE_RE.search(text)
    limit = note.start() if note else len(text)
    parts = list(_PART_RE.finditer(text, 0, limit))
    markers = [p[1] for p in parts]
    if len(markers) < 2:
        return
    if markers == [str(i) for i in range(1, len(markers) + 1)]:
        kind = "numeral"
    else:
        alpha = "abcdefghijklmnñopqrstuvwxyz" if "ñ" in markers else "abcdefghijklmnopqrstuvwxyz"
        if markers == list(alpha[: len(markers)]):
            kind = "inciso"
        else:
            return
    for i, part in enumerate(parts):
        end = parts[i + 1].start() if i + 1 < len(parts) else limit
        label = part[1] + ("." if kind == "numeral" else ")")
        part_end = article["start"] + part.start() + len(text[part.start() : end].rstrip())
        if part_end <= article["start"] + part.start():
            continue
        components.append(
            {
                "id": f"{article['id']}-{kind}-{part[1]}",
                "kind": kind,
                "label": label,
                "start": article["start"] + part.start(),
                "end": part_end,
                "parent_id": article["id"],
            }
        )


def parse_cc_markdown(markdown: str) -> tuple[str, list[dict]]:
    """Parsea el Markdown Docling del Código Civil en componentes SAT-graph."""
    if not markdown.strip():
        raise ValueError("Markdown vacío del Código Civil")

    spans = _line_spans(markdown)
    start_idx = next(
        (
            i
            for i, (_, _, line) in enumerate(spans)
            if re.match(r"^(?:#{1,6}\s+)?TITULO PRELIMINAR\s*$", line, re.IGNORECASE)
        ),
        None,
    )
    if start_idx is None:
        raise ValueError("No se encontró TITULO PRELIMINAR en el Markdown del Código Civil")

    # Docling emite <!-- image --> para el banner de Libro II antes de Art. 140.
    libro_ii_idx = next(
        (
            i
            for i in range(start_idx, len(spans))
            if spans[i][2].strip() == "<!-- image -->"
            and i + 2 < len(spans)
            and any("TITULO I Disposiciones generales" in spans[j][2] for j in range(i + 1, min(i + 5, len(spans))))
        ),
        None,
    )

    events: list[tuple[int, str, str, str]] = []
    for idx in range(start_idx, len(spans)):
        pos, _, line = spans[idx]
        text = line.strip()
        if not text:
            continue
        if idx == libro_ii_idx:
            events.append((pos, "libro", "LIBRO II ACTO JURIDICO", "libro"))
            continue
        if text == "Artículo 594.-" and idx + 2 < len(spans) and "Artículo 594.-" in spans[idx + 2][2]:
            # Encabezado partido previo al título real del artículo 594.
            continue
        if m := _LIBRO_RE.match(text):
            events.append((pos, "libro", m[1].strip(), "libro"))
        elif m := _SECCION_RE.match(text):
            events.append((pos, "seccion", m[1].strip(), "seccion"))
        elif m := _TITULO_RE.match(text):
            raw = m[1].strip()
            upper = raw.upper()
            depth_key = "titulo_top" if upper in {"TITULO PRELIMINAR", "TÍTULO PRELIMINAR", "TITULO FINAL", "TÍTULO FINAL"} else "titulo"
            events.append((pos, "titulo", raw, depth_key))
        elif m := _CAPITULO_RE.match(text):
            events.append((pos, "capitulo", m[1].strip(), "capitulo"))
        elif m := _SUBCAPITULO_RE.match(text):
            events.append((pos, "subcapitulo", m[1].strip(), "subcapitulo"))
        elif m := _ARTICLE_RE.match(text):
            num = m[1].upper() if m[1].upper() in _ROMAN else m[1]
            if "-" in num:
                head, tail = num.split("-", 1)
                num = f"{head}-{tail.upper()}"
            title = m[2].strip()
            label = f"Artículo {num}.- {title}".strip() if title else f"Artículo {num}.-"
            events.append((pos, "article", label, num))

    components: list[dict] = [
        {
            "id": "new:0",
            "kind": "document",
            "label": "Código Civil — DL 295",
            "start": 0,
            "end": len(markdown),
            "parent_id": None,
        }
    ]
    root = components[0]
    hierarchy: list[tuple[int, dict]] = []
    article_ids: list[str] = []

    def close_to_depth(depth: int, end_pos: int) -> None:
        while hierarchy and hierarchy[-1][0] >= depth:
            _, closed = hierarchy.pop()
            closed["end"] = end_pos

    for idx, (pos, kind, label, extra) in enumerate(events):
        next_pos = events[idx + 1][0] if idx + 1 < len(events) else len(markdown)
        if kind != "article":
            depth = _DEPTH[extra]
            close_to_depth(depth, pos)
            parent = (hierarchy[-1][1] if hierarchy else root)["id"]
            node = {
                "id": f"new:{len(components)}",
                "kind": kind,
                "label": label,
                "start": pos,
                "end": len(markdown),
                "parent_id": parent,
            }
            components.append(node)
            hierarchy.append((depth, node))
            continue

        parent = (hierarchy[-1][1] if hierarchy else root)["id"]
        art_end = pos + len(markdown[pos:next_pos].rstrip())
        node = {
            "id": f"new:cc-{extra.lower()}",
            "kind": "article",
            "label": label,
            "start": pos,
            "end": art_end,
            "parent_id": parent,
        }
        components.append(node)
        article_ids.append(extra)
        _add_sequential_parts(components, node, markdown[pos:art_end])

    close_to_depth(0, len(markdown))

    if len(article_ids) != len(_EXPECTED_ARTICLES) or set(article_ids) != set(_EXPECTED_ARTICLES):
        missing = sorted(set(_EXPECTED_ARTICLES) - set(article_ids))
        extra_ids = sorted(set(article_ids) - set(_EXPECTED_ARTICLES))
        raise ValueError(
            f"Inventario CC inesperado: {len(article_ids)} artículos, "
            f"faltan {missing[:10]}, sobran {extra_ids[:10]}"
        )

    validate_edition(
        Edition(
            revision="new:official-source",
            markdown=markdown,
            components=[Component(**c) for c in components],
        )
    )
    return markdown, components


def verify_cc_pdf(pdf_bytes: bytes) -> str:
    """Verifica el hash del PDF oficial del Código Civil y devuelve su SHA-256."""
    digest = sha256(pdf_bytes).hexdigest()
    if digest != CC_PDF_HASH:
        raise ValueError(f"El PDF no coincide con la edición cotejada ({digest})")
    return digest
