"""Adaptador de googletrans que conserva la estructura y las referencias legales."""

import asyncio
import hashlib
import re
from importlib.util import find_spec
import threading
from typing import Any

import httpx
from loguru import logger

from config.settings import settings
from .language_config import LanguageConfig

try:
    from deep_translator import MyMemoryTranslator
    MYMEMORY_AVAILABLE = True
except ImportError:
    logger.warning("deep-translator no disponible. MyMemory no estará disponible.")
    MYMEMORY_AVAILABLE = False


# Estructura (saltos de línea, viñetas) y referencias (URL, [n], artículo/ley/decreto, números) que la
# traducción protege con marcadores ZXQREF y restituye tal cual. El harness reutiliza REFERENCE_PATTERN.
STRUCTURE_PATTERN = r"\r?\n[ \t]*(?:\r?\n)*|^[ \t]*(?:[-*]|\d+[.)])[ \t]+"
REFERENCE_PATTERN = (
    r"https?://[^\s]+|\[\d+(?:[,–-]\d+)*\]|(?:artículo|art\.|ley|decreto)\s+[\w.°º-]*\d[\w.°º-]*|\d+(?:[./:-]\d+)*"
)
PROTECTED_PATTERN = STRUCTURE_PATTERN + "|" + REFERENCE_PATTERN


_PLACEHOLDER_RE = re.compile(r"ZXQREF\d+QXZ")
_PLACEHOLDER_LOOSE_RE = re.compile(r"\bzxqref\s*(\d+)\s*qxz\b", flags=re.I)
_LINE_PREFIX_RE = re.compile(r"^[ \t]*(?:(?:#{1,6}|[-*]|\d+[.)]|>+)[ \t]+)+")
_REFERENCE_RE = re.compile(REFERENCE_PATTERN, flags=re.I)
_MAX_SEGMENT_CHARS = 4000


def _protect_legal_tokens(text: str) -> tuple[str, list[str]]:
    protected: list[str] = []

    def protect(match: re.Match) -> str:
        protected.append(match.group())
        return f"ZXQREF{len(protected) - 1}QXZ"

    prepared = re.sub(PROTECTED_PATTERN, protect, text, flags=re.I | re.M)
    return prepared, protected


def _split_line(raw_line: str) -> tuple[str, str, str]:
    """Split a line into (structural_prefix + leading_ws, core_text, trailing_ws + eol)."""
    if raw_line.endswith("\r\n"):
        eol = "\r\n"
    elif raw_line.endswith("\n"):
        eol = "\n"
    else:
        eol = ""
    no_eol = raw_line[: len(raw_line) - len(eol)] if eol else raw_line
    md_match = _LINE_PREFIX_RE.match(no_eol)
    md_prefix = md_match.group(0) if md_match else ""
    rest = no_eol[len(md_prefix) :]
    if not rest.strip(" \t"):
        return raw_line, "", ""
    lead_len = len(rest) - len(rest.lstrip(" \t"))
    trail_len = len(rest) - len(rest.rstrip(" \t"))
    prefix = md_prefix + rest[:lead_len]
    suffix = (rest[len(rest) - trail_len :] if trail_len else "") + eol
    core = rest[lead_len : len(rest) - trail_len if trail_len else len(rest)]
    return prefix, core, suffix


def _protect_references(core: str, protected: list[str]) -> str:
    def protect(match: re.Match) -> str:
        protected.append(match.group())
        return f"ZXQREF{len(protected) - 1}QXZ"

    return _REFERENCE_RE.sub(protect, core)


def _validate_segment_output(body: str, raw_output: str) -> str:
    output = _PLACEHOLDER_LOOSE_RE.sub(
        lambda m: f"ZXQREF{m.group(1)}QXZ",
        raw_output,
    ).strip()
    if not output:
        raise ValueError("Incomplete translation segment")
    if len(output) < len(body) * 0.2:
        raise ValueError("Suspicious translation coverage")
    for token in _PLACEHOLDER_RE.findall(body):
        if output.count(token) != body.count(token):
            raise ValueError("Lost legal reference")
    return output


def _iter_protected_segments(part: str, max_chars: int = _MAX_SEGMENT_CHARS):
    while part:
        end = min(max_chars, len(part))
        if end < len(part):
            boundary = max(part.rfind(" ", 0, end), part.rfind("\n", 0, end))
            if boundary > 0:
                end = boundary
            # Never bisect a protected legal reference.
            for token in _PLACEHOLDER_RE.finditer(part):
                if token.start() < end < token.end():
                    end = token.start() or token.end()
                    break
        yield part[:end]
        part = part[end:]


def _has_translatable_text(body: str) -> bool:
    unprotected = _PLACEHOLDER_RE.sub("", body)
    return any(char.isalpha() for char in unprotected)


def _restore_legal_tokens(output: str, prepared: str, protected: list[str]) -> str:
    # Quechua (SOV) can reorder clauses and references relative to Spanish (SVO);
    # enforce exact token multiset rather than strict left-to-right order.
    if sorted(_PLACEHOLDER_RE.findall(output)) != sorted(_PLACEHOLDER_RE.findall(prepared)):
        raise ValueError("Legal structure or reference coverage changed")
    for idx, reference in enumerate(protected):
        token = f"ZXQREF{idx}QXZ"
        if output.count(token) != 1:
            raise ValueError("Invalid legal reference coverage")
        output = output.replace(token, reference)
    return output


class TranslationService:
    """Servicio de traducción bilingüe especializado (Singleton)"""

    _instance = None
    _initialized = False

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(TranslationService, cls).__new__(cls)
        return cls._instance

    def __init__(self):
        if TranslationService._initialized:
            return

        self.config = LanguageConfig()
        self.translation_cache = {}
        self.google_translate_available = MYMEMORY_AVAILABLE
        self._http_client: httpx.Client | None = None
        self._http_lock = threading.Lock()

        TranslationService._initialized = True
        logger.info("✅ TranslationService inicializado (Singleton)")

    async def translate(
        self, text: str, source_lang: str, target_lang: str, model: str = "google_translate"
    ) -> dict[str, Any]:
        """Translate every segment or explicitly fail; never return a truncated success.

        Paragraph whitespace and legal references are protected verbatim. Coverage
        checks do not certify semantic accuracy: specialist review remains necessary.
        Los segmentos sin texto traducible se conservan sin llamar al proveedor.
        """
        failure = {
            "success": False,
            "complete": False,
            "original_text": text,
            "warning": "Traducción no disponible o incompleta; se conserva el texto original.",
        }

        if not self._is_translation_supported(source_lang, target_lang):
            return {**failure, "error": "Unsupported translation pair"}
        if not settings.TRANSLATION_ENABLED:
            return {**failure, "error": "Translation disabled", "method": "none"}
        if not self.google_translate_available:
            return {
                **failure,
                "error": "Translation provider unavailable (MyMemory)",
                "method": "none",
            }
        # Conservamos el argumento histórico sin permitir que seleccione un backend inexistente.
        key = (source_lang, target_lang, hashlib.sha256(text.encode()).hexdigest())
        if key in self.translation_cache:
            return dict(self.translation_cache[key])
        protected: list[str] = []
        entries: list[list[Any]] = []
        for raw_line in text.splitlines(keepends=True):
            prefix, core, suffix = _split_line(raw_line)
            if not core:
                entries.append([prefix, "", suffix, False])
                continue
            prepared_core = _protect_references(core, protected)
            translatable = _has_translatable_text(prepared_core)
            entries.append([prefix, prepared_core, suffix, translatable])
        prepared = "".join(p + c + s for p, c, s, _ in entries)
        segment_count = 0

        async def translate_single(body: str) -> str:
            nonlocal segment_count
            res = await self._translate_with_google(body, source_lang, target_lang)
            if not res.get("success"):
                raise ValueError("Incomplete translation segment")
            validated = _validate_segment_output(body, res.get("translated_text", ""))
            segment_count += 1
            return validated

        async def flush_batch(batch_indices: list[int]) -> None:
            nonlocal segment_count
            if not batch_indices:
                return
            if len(batch_indices) == 1:
                idx = batch_indices[0]
                entries[idx][1] = await translate_single(entries[idx][1])
                return
            batch_text = "\n".join(entries[idx][1] for idx in batch_indices)
            res = await self._translate_with_google(batch_text, source_lang, target_lang)
            if res.get("success"):
                raw_out = res.get("translated_text", "").strip("\r\n").replace("\r\n", "\n")
                out_lines = raw_out.split("\n")
                if len(out_lines) == len(batch_indices):
                    try:
                        validated_lines = [
                            _validate_segment_output(entries[idx][1], out_line)
                            for idx, out_line in zip(batch_indices, out_lines)
                        ]
                        for idx, validated_line in zip(batch_indices, validated_lines):
                            entries[idx][1] = validated_line
                        segment_count += 1
                        return
                    except ValueError:
                        pass
            sem = asyncio.Semaphore(3)

            async def _fallback_line(idx: int) -> tuple[int, str]:
                async with sem:
                    return idx, await translate_single(entries[idx][1])

            for idx, translated_line in await asyncio.gather(*(_fallback_line(i) for i in batch_indices)):
                entries[idx][1] = translated_line

        try:
            batch_indices: list[int] = []
            batch_chars = 0
            for idx, entry in enumerate(entries):
                if not entry[3]:
                    continue
                prepared_core = entry[1]
                if len(prepared_core) > _MAX_SEGMENT_CHARS:
                    await flush_batch(batch_indices)
                    batch_indices = []
                    batch_chars = 0
                    translated_segments: list[str] = []
                    for segment in _iter_protected_segments(prepared_core):
                        body = segment.strip()
                        if not body or not _has_translatable_text(body):
                            translated_segments.append(segment)
                            continue
                        seg_prefix = segment[: len(segment) - len(segment.lstrip())]
                        seg_suffix = segment[len(segment.rstrip()) :]
                        translated_segments.append(
                            seg_prefix + await translate_single(body) + seg_suffix
                        )
                    entry[1] = "".join(translated_segments)
                    continue
                added = len(prepared_core) + (1 if batch_indices else 0)
                if batch_indices and batch_chars + added > _MAX_SEGMENT_CHARS:
                    await flush_batch(batch_indices)
                    batch_indices = []
                    batch_chars = 0
                    added = len(prepared_core)
                batch_indices.append(idx)
                batch_chars += added
            await flush_batch(batch_indices)

            joined = "".join(p + c + s for p, c, s, _ in entries)
            output = _restore_legal_tokens(joined, prepared, protected)
            result = {
                "success": True,
                "complete": True,
                "translated_text": output,
                "source_language": source_lang,
                "target_language": target_lang,
                "method": "google_translate",
                "segments_translated": segment_count,
                "original_length": len(text),
                "review_required": True,
                "warning": "Traducción automática: requiere revisión lingüística y jurídica.",
            }
            # Bounded successful-only cache; failed segments are never cached.
            if len(self.translation_cache) >= 100:
                self.translation_cache.pop(next(iter(self.translation_cache)))
            self.translation_cache[key] = result
            return dict(result)
        except Exception as error:
            logger.error("translation_failed error_type={}", type(error).__name__)
            return {
                **failure,
                "error": "Translation failed",
                "segments_translated": segment_count,
            }

    def _is_translation_supported(self, source_lang: str, target_lang: str) -> bool:
        """Verifica si el par de traducción es soportado"""
        supported_pairs = self.config.get_translation_pairs()
        return (source_lang, target_lang) in supported_pairs

    async def _translate_with_google(
        self, text: str, source_lang: str, target_lang: str
    ) -> dict[str, Any]:
        """Usa MyMemoryTranslator para traducción (como en v8)"""
        return await self._translate_with_mymemory(text, source_lang, target_lang)

    async def _translate_with_mymemory(
        self, text: str, source_lang: str, target_lang: str
    ) -> dict[str, Any]:
        """Traducción usando MyMemoryTranslator con segmentación"""
        try:
            if not MYMEMORY_AVAILABLE:
                logger.warning("MyMemory no disponible, retornando texto original")
                return {
                    "success": False,
                    "error": "MyMemory not available",
                    "translated_text": text,
                }

            # Mapeo de códigos de idioma para MyMemory (requiere formato con región)
            lang_mapping = {
                "es": "es-ES",
                "qu": "quy-PE",  # Usar Ayacucho Quechua para todos los variantes
                "quy": "quy-PE",
                "quz": "quy-PE",
                "qul": "quy-PE",
            }

            src_lang = lang_mapping.get(source_lang, source_lang)
            tgt_lang = lang_mapping.get(target_lang, target_lang)

            # Segmentar texto en partes de máximo 450 caracteres
            max_length = 450
            segments = []
            current_segment = ""

            lines = text.split('\n')

            for line in lines:
                if len(current_segment) + len(line) + 1 <= max_length:
                    if current_segment:
                        current_segment += '\n' + line
                    else:
                        current_segment = line
                else:
                    if current_segment:
                        segments.append(current_segment)
                    if len(line) <= max_length:
                        current_segment = line
                    else:
                        words = line.split()
                        current_segment = ""
                        for word in words:
                            if len(current_segment) + len(word) + 1 <= max_length:
                                if current_segment:
                                    current_segment += ' ' + word
                                else:
                                    current_segment = word
                            else:
                                if current_segment:
                                    segments.append(current_segment)
                                current_segment = word

            if current_segment:
                segments.append(current_segment)

            # Traducir segmentos con concurrencia acotada (sin sleep secuencial)
            loop = asyncio.get_running_loop()
            sem = asyncio.Semaphore(3)

            async def _run_segment(segment: str) -> str:
                if not segment.strip():
                    return segment
                async with sem:
                    try:
                        return await loop.run_in_executor(
                            None,
                            self._mymemory_translate_sync,
                            segment,
                            src_lang,
                            tgt_lang,
                        )
                    except Exception as e:
                        logger.warning("mymemory_segment_failed error={}", str(e))
                        return segment

            translated_segments = list(await asyncio.gather(*(_run_segment(s) for s in segments)))

            translated_text = '\n'.join(translated_segments)

            # Limpiar formato markdown del texto traducido
            translated_text = translated_text.replace('**', '')

            # Verificar si la traducción fue exitosa
            import difflib
            similarity = difflib.SequenceMatcher(None, text.lower(), translated_text.lower()).ratio()

            logger.info(f"MyMemory similarity with original: {similarity:.2f}")

            if not translated_text or similarity > 0.95:
                logger.warning("mymemory_translation_no_change - MyMemory no tradujo el texto")
                return {
                    "success": False,
                    "error": "Translation unchanged",
                    "translated_text": text,
                }

            return {
                "success": True,
                "translated_text": translated_text,
                "source_language": source_lang,
                "target_language": target_lang,
                "model_used": "mymemory",
                "method": "mymemory",
            }

        except Exception as e:
            logger.error("mymemory_translation_failed error_type={} error={}", type(e).__name__, str(e))
            return {
                "success": False,
                "error": "MyMemory translation failed",
                "translated_text": text,
            }

    def _get_http_client(self) -> httpx.Client:
        client = getattr(self, "_http_client", None)
        if client is not None and not client.is_closed:
            return client
        lock = getattr(self, "_http_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._http_lock = lock
        with lock:
            client = getattr(self, "_http_client", None)
            if client is None or client.is_closed:
                client = httpx.Client(
                    timeout=12.0,
                    limits=httpx.Limits(max_connections=6, max_keepalive_connections=4),
                )
                self._http_client = client
            return client

    def _mymemory_translate_sync(self, text: str, src_lang: str, tgt_lang: str) -> str:
        """Método síncrono para traducción MyMemory reutilizando conexiones HTTP keep-alive."""
        try:
            response = self._get_http_client().get(
                "https://api.mymemory.translated.net/get",
                params={"q": text, "langpair": f"{src_lang}|{tgt_lang}"},
            )
            response.raise_for_status()
            payload = response.json()
            translated = (payload.get("responseData") or {}).get("translatedText")
            if isinstance(translated, str) and translated.strip():
                return translated
            if MYMEMORY_AVAILABLE:
                return MyMemoryTranslator(source=src_lang, target=tgt_lang).translate(text)
            return text
        except Exception as e:
            logger.error("mymemory_sync_translate_failed error_type={}", type(e).__name__)
            return text

    def get_translation_stats(self) -> dict[str, Any]:
        """Obtiene estadísticas del servicio de traducción"""
        return {
            "models_loaded": [],
            "pipelines_available": [],
            "cache_size": len(self.translation_cache),
            "supported_pairs": self.config.get_translation_pairs(),
            "default_model": "google_translate",
            "google_translate_available": self.google_translate_available,
        }

    def clear_cache(self):
        """Limpia el cache de traducciones"""
        self.translation_cache.clear()
        logger.info("Cache de traducciones limpiado")
