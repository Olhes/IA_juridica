"""Servicio de Text-to-Speech usando MMS-TTS para Quechua y Web Speech API para español.

Soporta dos backends sin acoplarse al proveedor cloud:
1. PyTorch + Transformers local (`facebook/mms-tts-quz`) cuando están instalados.
2. ONNX Runtime liviano (`onnxruntime` + `scipy.io.wavfile`) leyendo el modelo
   exportado desde `ObjectStore` (local o GCS) en contenedores slim como Cloud Run.
"""
import asyncio
import base64
from collections import OrderedDict
import hashlib
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
import threading
from typing import Optional

from markdown_it import MarkdownIt

logger = logging.getLogger("ia_juridica.tts")
_MARKDOWN = MarkdownIt("commonmark")
_QUECHUA_DIGITS = ("ch'usaq", "huk", "iskay", "kimsa", "tawa", "pichqa", "suqta", "qanchis", "pusaq", "isqun")
_ONNX_MODEL_PREFIX = "models/mms-tts-quz"
_ONNX_MAX_CHUNK_CHARS = 220
_ONNX_PAUSE_SECONDS = 0.18
_WAV_CACHE_MAX_ITEMS = 64
_REDIS_TTS_TTL_SECONDS = 7 * 86400
_REDIS_TTS_MAX_BYTES = 600 * 1024


def _default_onnx_intra_op_threads() -> int:
    """Respeta la cuota real de vCPU en contenedores (evita contención de 2 hilos en 1 vCPU)."""
    override = os.getenv("TTS_ONNX_INTRA_OP_THREADS", "").strip()
    if override.isdigit() and int(override) >= 1:
        return int(override)
    try:
        cpu_max = Path("/sys/fs/cgroup/cpu.max").read_text(encoding="utf-8").strip().split()
        if len(cpu_max) == 2 and cpu_max[0] != "max":
            quota, period = int(cpu_max[0]), int(cpu_max[1])
            if period > 0 and quota <= period:
                return 1
    except OSError:
        pass
    return max(1, min(2, os.cpu_count() or 1))


def _chunk_tts_text(text: str, max_chars: int = _ONNX_MAX_CHUNK_CHARS) -> list[str]:
    """Divide texto largo por oraciones/palabras para evitar picos O(L^2) de RAM en VITS."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    chunks: list[str] = []
    sentences = [s.strip() for s in re.split(r"(?<=[.!?;:])\s+", cleaned) if s.strip()]
    current = ""
    for sentence in sentences:
        if len(sentence) <= max_chars:
            if current and len(current) + 1 + len(sentence) <= max_chars:
                current = f"{current} {sentence}"
            else:
                if current:
                    chunks.append(current)
                current = sentence
            continue

        if current:
            chunks.append(current)
            current = ""
        words = sentence.split()
        part = ""
        for word in words:
            if len(word) > max_chars:
                if part:
                    chunks.append(part)
                    part = ""
                for i in range(0, len(word), max_chars):
                    chunks.append(word[i : i + max_chars])
            elif part and len(part) + 1 + len(word) <= max_chars:
                part = f"{part} {word}"
            else:
                if part:
                    chunks.append(part)
                part = word
        if part:
            chunks.append(part)

    if current:
        chunks.append(current)
    return chunks


def _tokenize_mms_vocab(text: str, vocab: dict[str, int], *, add_blank: bool = True) -> list[int]:
    """Tokeniza texto en quechua usando vocab.json de MMS-TTS sin Transformers."""
    ids = [int(vocab[ch]) for ch in text.lower() if ch in vocab]
    if not ids:
        ids = [int(vocab.get(" ", 0))]
    if not add_blank:
        return ids
    interleaved = [0] * (len(ids) * 2 + 1)
    interleaved[1::2] = ids
    return interleaved


def _encode_wav_bytes(audio_array, sampling_rate: int = 16000) -> bytes:
    """Codifica un arreglo float32 [-1, 1] a WAV PCM16 usando soundfile o scipy."""
    import numpy as np

    clipped = np.clip(np.asarray(audio_array, dtype=np.float32).squeeze(), -1.0, 1.0)
    buffer = BytesIO()
    try:
        import soundfile as sf

        sf.write(buffer, clipped, sampling_rate, format="WAV")
    except ImportError:
        from scipy.io import wavfile

        pcm16 = (clipped * 32767.0).astype(np.int16)
        wavfile.write(buffer, sampling_rate, pcm16)
    buffer.seek(0)
    return buffer.read()


class TTSService:
    """Servicio de Text-to-Speech para Quechua (MMS-TTS) y español (Web Speech API)"""

    _instance = None
    _initialized = False

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(TTSService, cls).__new__(cls)
        return cls._instance

    def __init__(self):
        if TTSService._initialized:
            return

        logger.info("Inicializando TTSService (Singleton)...")

        self.mms_model = None
        self.mms_tokenizer = None
        self.mms_available = False
        self._torch = None

        self._onnx_enabled = False
        self._onnx_session = None
        self._onnx_vocab: dict[str, int] = {}
        self._onnx_sampling_rate = 16000
        self._onnx_add_blank = True
        self._onnx_lock = threading.Lock()
        self._wav_cache: OrderedDict[str, bytes] = OrderedDict()
        self._wav_cache_lock = threading.Lock()
        cache_dir_env = os.getenv("TTS_ONNX_CACHE_DIR", "").strip()
        self._onnx_cache_dir: Optional[Path] = Path(cache_dir_env) if cache_dir_env else None
        self._onnx_prefix = os.getenv("TTS_ONNX_MODEL_PREFIX", _ONNX_MODEL_PREFIX).strip("/")

        # 1. Backend local PyTorch/Transformers (dev / VM completa)
        try:
            import torch
            from transformers import AutoTokenizer, VitsModel

            logger.info("Cargando modelo MMS-TTS para Quechua Cusqueño...")
            self.mms_model = VitsModel.from_pretrained("facebook/mms-tts-quz").eval()
            self.mms_tokenizer = AutoTokenizer.from_pretrained("facebook/mms-tts-quz")
            if torch.cuda.is_available():
                self.mms_model = self.mms_model.to("cuda")
                logger.info("MMS-TTS cargado en GPU")
            else:
                logger.info("MMS-TTS cargado en CPU")
            self._torch = torch
            self.mms_available = True
        except ImportError:
            # 2. Backend liviano ONNX Runtime (contenedores slim sin PyTorch)
            try:
                import onnxruntime  # noqa: F401

                self._onnx_enabled = True
                self.mms_available = True
                logger.info("MMS-TTS habilitado en modo ONNX Runtime (carga diferida)")
            except ImportError:
                logger.warning("Transformers y onnxruntime no disponibles; MMS-TTS deshabilitado")
        except Exception as e:
            logger.error("Error cargando MMS-TTS: %s", type(e).__name__)

        TTSService._initialized = True
        logger.info("TTSService inicializado")

    def _ensure_onnx_session(self) -> None:
        if self._onnx_session is not None:
            return
        with self._onnx_lock:
            if self._onnx_session is not None:
                return
            import onnxruntime as ort
            from storage.object_store import build_object_store

            opts = ort.SessionOptions()
            if hasattr(ort, "GraphOptimizationLevel"):
                opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            opts.intra_op_num_threads = _default_onnx_intra_op_threads()
            opts.inter_op_num_threads = 1
            opts.enable_cpu_mem_arena = False

            if self._onnx_cache_dir is not None:
                self._onnx_cache_dir.mkdir(parents=True, exist_ok=True)
                model_file = self._onnx_cache_dir / "mms_tts_quz.onnx"
                vocab_file = self._onnx_cache_dir / "vocab.json"
                meta_file = self._onnx_cache_dir / "meta.json"

                if not (model_file.is_file() and vocab_file.is_file() and meta_file.is_file()):
                    store = build_object_store()
                    for target, name in (
                        (model_file, "mms_tts_quz.onnx"),
                        (vocab_file, "vocab.json"),
                        (meta_file, "meta.json"),
                    ):
                        if not target.is_file():
                            data = store.get_bytes(f"{self._onnx_prefix}/{name}")
                            tmp = target.with_suffix(".tmp")
                            tmp.write_bytes(data)
                            os.replace(tmp, target)

                self._onnx_vocab = json.loads(vocab_file.read_text(encoding="utf-8"))
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                self._onnx_sampling_rate = int(meta.get("sampling_rate", 16000))
                self._onnx_add_blank = bool(meta.get("add_blank", True))
                self._onnx_session = ort.InferenceSession(
                    str(model_file),
                    sess_options=opts,
                    providers=["CPUExecutionProvider"],
                )
                logger.info("MMS-TTS ONNX cargado desde %s", model_file)
                return

            store = build_object_store()
            self._onnx_vocab = json.loads(store.get_bytes(f"{self._onnx_prefix}/vocab.json").decode("utf-8"))
            meta = json.loads(store.get_bytes(f"{self._onnx_prefix}/meta.json").decode("utf-8"))
            self._onnx_sampling_rate = int(meta.get("sampling_rate", 16000))
            self._onnx_add_blank = bool(meta.get("add_blank", True))
            model_bytes = store.get_bytes(f"{self._onnx_prefix}/mms_tts_quz.onnx")
            try:
                self._onnx_session = ort.InferenceSession(
                    model_bytes,
                    sess_options=opts,
                    providers=["CPUExecutionProvider"],
                )
            finally:
                del model_bytes
            logger.info("MMS-TTS ONNX cargado directamente en memoria desde %s", self._onnx_prefix)

    def normalize_text_for_tts(self, text: str, language: str = "es") -> str:
        """
        Normaliza texto para síntesis de voz.

        - Elimina markdown y símbolos especiales
        - Convierte números a palabras
        - Elimina URLs
        - Normaliza espacios
        """
        spoken = []
        for token in _MARKDOWN.parse(text):
            if token.type == "list_item_open" and token.info:
                spoken.append(token.info + token.markup)
            elif token.type == "inline":
                line = []
                for child in token.children or ():
                    if child.type in {"text", "code_inline", "image"}:
                        line.append(child.content)
                    elif child.type in {"softbreak", "hardbreak"}:
                        line.append(" ")
                spoken.append("".join(line))
        text = " ".join(spoken)

        text = re.sub(r"https?://[^\s]+", "", text)

        if language in ["qu", "quy", "quz"]:
            text = self._convert_numbers_to_words_quechua(text)

        text = re.sub(r'[^\w\s.,;:¿?!¡\-\'"áéíóúñ]', " ", text)
        text = re.sub(r"\s+", " ", text).strip()

        return text

    def _convert_numbers_to_words_quechua(self, text: str) -> str:
        """Lee secuencias dígito por dígito en vez de inventar cardinales para citas."""
        return re.sub(
            r"[0-9]+",
            lambda match: "chunka" if match[0] == "10" else " ".join(_QUECHUA_DIGITS[int(d)] for d in match[0]),
            text,
        )

    def _cache_get(self, normalized_text: str) -> Optional[bytes]:
        key = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()
        with self._wav_cache_lock:
            cached = self._wav_cache.get(key)
            if cached is not None:
                self._wav_cache.move_to_end(key)
            return cached

    def _cache_put(self, normalized_text: str, wav_bytes: bytes) -> None:
        key = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()
        with self._wav_cache_lock:
            self._wav_cache[key] = wav_bytes
            self._wav_cache.move_to_end(key)
            while len(self._wav_cache) > _WAV_CACHE_MAX_ITEMS:
                self._wav_cache.popitem(last=False)

    def _redis_cache_key(self, normalized_text: str) -> str:
        digest = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()
        return f"dikaria:tts:qu:v1:{digest}"

    async def _redis_cache_get(self, normalized_text: str) -> Optional[bytes]:
        try:
            from database.redis_adapter import redis_adapter

            client = getattr(redis_adapter, "client", None)
            if client is None:
                return None
            encoded = await client.get(self._redis_cache_key(normalized_text))
            if not encoded or not isinstance(encoded, str):
                return None
            wav_bytes = base64.b64decode(encoded.encode("ascii"))
            if wav_bytes[:4] == b"RIFF":
                self._cache_put(normalized_text, wav_bytes)
                return wav_bytes
            return None
        except Exception:
            return None

    async def _redis_cache_put(self, normalized_text: str, wav_bytes: bytes) -> None:
        if len(wav_bytes) > _REDIS_TTS_MAX_BYTES:
            return
        try:
            from database.redis_adapter import redis_adapter

            client = getattr(redis_adapter, "client", None)
            if client is None:
                return
            encoded = base64.b64encode(wav_bytes).decode("ascii")
            await client.setex(self._redis_cache_key(normalized_text), _REDIS_TTS_TTL_SECONDS, encoded)
        except Exception:
            return

    def _synthesize_onnx_sync(self, normalized_text: str) -> bytes:
        import numpy as np

        cached = self._cache_get(normalized_text)
        if cached is not None:
            return cached

        self._ensure_onnx_session()
        chunks = _chunk_tts_text(normalized_text)
        if not chunks:
            return _encode_wav_bytes(np.zeros(1, dtype=np.float32), self._onnx_sampling_rate)

        pause = np.zeros(int(self._onnx_sampling_rate * _ONNX_PAUSE_SECONDS), dtype=np.float32)
        segments: list[np.ndarray] = []
        for idx, chunk in enumerate(chunks):
            ids = _tokenize_mms_vocab(chunk, self._onnx_vocab, add_blank=self._onnx_add_blank)
            input_ids = np.array([ids], dtype=np.int64)
            attention_mask = np.ones_like(input_ids, dtype=np.int64)
            waveform = self._onnx_session.run(
                None,
                {"input_ids": input_ids, "attention_mask": attention_mask},
            )[0]
            segments.append(np.asarray(waveform, dtype=np.float32).squeeze())
            if idx < len(chunks) - 1:
                segments.append(pause)

        combined = np.concatenate(segments) if len(segments) > 1 else segments[0]
        wav_bytes = _encode_wav_bytes(combined, self._onnx_sampling_rate)
        self._cache_put(normalized_text, wav_bytes)
        return wav_bytes

    async def synthesize_quechua(self, text: str) -> Optional[bytes]:
        """
        Sintetiza texto en quechua usando MMS-TTS (PyTorch local o ONNX Runtime).

        Retorna audio en formato WAV como bytes.
        """
        if not self.mms_available:
            logger.error("MMS-TTS no disponible")
            return None

        try:
            normalized_text = self.normalize_text_for_tts(text, language="qu")
            loop = asyncio.get_running_loop()

            if getattr(self, "_onnx_enabled", False) and getattr(self, "mms_model", None) is None:
                cached = self._cache_get(normalized_text)
                if cached is not None:
                    return cached
                redis_cached = await self._redis_cache_get(normalized_text)
                if redis_cached is not None:
                    return redis_cached
                wav_bytes = await loop.run_in_executor(None, self._synthesize_onnx_sync, normalized_text)
                if wav_bytes:
                    await self._redis_cache_put(normalized_text, wav_bytes)
                return wav_bytes

            inputs = self.mms_tokenizer(normalized_text, return_tensors="pt")

            def _synthesize(inputs_dict):
                with self._torch.inference_mode():
                    if self._torch.cuda.is_available():
                        inputs_dict = {k: v.to("cuda") for k, v in inputs_dict.items()}
                    return self.mms_model(**inputs_dict).waveform

            output = await loop.run_in_executor(None, _synthesize, inputs)
            audio_array = output.squeeze().cpu().numpy()
            return _encode_wav_bytes(audio_array, 16000)

        except Exception as e:
            logger.error("[TTS] Error sintetizando quechua: %s", type(e).__name__)
            return None

    def is_available(self, language: str = "qu") -> bool:
        """Verifica si TTS está disponible para el idioma"""
        if language in ["qu", "quy", "quz"]:
            return self.mms_available
        return True
