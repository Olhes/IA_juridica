"""Unit tests for the portable ONNX Runtime Quechua TTS backend."""

from __future__ import annotations

import builtins
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
import wave

import numpy as np
import pytest

from modules.voice.services.tts_service import (
    TTSService,
    _chunk_tts_text,
    _encode_wav_bytes,
    _tokenize_mms_vocab,
)
from storage.object_store import LocalObjectStore


def test_chunk_tts_text_bounds_long_legal_responses():
    long_text = " ".join(
        f"Ley 30364 nisqapiqa wawakunapa derechonmanta qillqasqam kachkan {i}." for i in range(40)
    )
    chunks = _chunk_tts_text(long_text, max_chars=220)
    assert len(chunks) > 5
    assert all(1 <= len(c) <= 220 for c in chunks)


def test_tokenize_mms_vocab_interleaves_blanks_and_filters_unknowns():
    vocab = {"a": 0, "r": 14, "i": 3, " ": 36}
    assert _tokenize_mms_vocab("Ari!", vocab, add_blank=True) == [0, 0, 0, 14, 0, 3, 0]
    assert _tokenize_mms_vocab("???", vocab, add_blank=True) == [0, 36, 0]
    assert _tokenize_mms_vocab("ri", vocab, add_blank=False) == [14, 3]


def test_encode_wav_bytes_produces_valid_pcm16_wav_without_soundfile(monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "soundfile":
            raise ImportError("soundfile not installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    wav_bytes = _encode_wav_bytes(np.zeros(1600, dtype=np.float32), sampling_rate=16000)

    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getframerate() == 16000
        assert wf.getsampwidth() == 2
        assert wf.getnframes() == 1600


@pytest.mark.asyncio
async def test_tts_service_onnx_fallback_loads_from_object_store_and_synthesizes(tmp_path: Path, monkeypatch):
    store_root = tmp_path / "store"
    cache_dir = tmp_path / "cache"
    store = LocalObjectStore(store_root)
    store.put_bytes("models/mms-tts-quz/mms_tts_quz.onnx", b"fake-onnx")
    store.put_bytes("models/mms-tts-quz/vocab.json", json.dumps({"a": 0, "l": 15, "i": 3, " ": 36}).encode())
    store.put_bytes("models/mms-tts-quz/meta.json", json.dumps({"sampling_rate": 16000, "add_blank": True}).encode())

    monkeypatch.setenv("OBJECT_STORAGE_BACKEND", "local")
    monkeypatch.setenv("OBJECT_STORAGE_LOCAL_DIR", str(store_root))
    monkeypatch.setenv("TTS_ONNX_CACHE_DIR", str(cache_dir))

    class FakeSessionOptions:
        intra_op_num_threads = 1
        inter_op_num_threads = 1
        enable_cpu_mem_arena = True

    class FakeInferenceSession:
        run_calls = 0

        def __init__(self, path, sess_options=None, providers=None):
            assert Path(path).read_bytes() == b"fake-onnx"
            assert sess_options is not None and sess_options.enable_cpu_mem_arena is False
            self.providers = providers

        def run(self, output_names, inputs):
            FakeInferenceSession.run_calls += 1
            assert inputs["input_ids"].dtype == np.int64
            assert inputs["attention_mask"].shape == inputs["input_ids"].shape
            return [np.full((1, 800), 0.1, dtype=np.float32)]

    fake_ort = SimpleNamespace(SessionOptions=FakeSessionOptions, InferenceSession=FakeInferenceSession)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)

    real_import = builtins.__import__

    def no_torch_import(name, *args, **kwargs):
        if name in {"torch", "transformers"}:
            raise ImportError(f"no {name}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_torch_import)
    monkeypatch.setattr(TTSService, "_instance", None)
    monkeypatch.setattr(TTSService, "_initialized", False)

    service = TTSService()
    assert service.is_available("qu") is True
    assert service._onnx_enabled is True
    assert service.mms_model is None

    audio = await service.synthesize_quechua("Alli")
    assert audio is not None
    assert audio[:4] == b"RIFF"
    with wave.open(io.BytesIO(audio), "rb") as wf:
        assert wf.getframerate() == 16000
        assert wf.getnframes() == 800

    # Second identical call hits the bounded LRU cache without invoking ONNX again.
    calls_before = FakeInferenceSession.run_calls
    cached_audio = await service.synthesize_quechua("Alli")
    assert cached_audio == audio
    assert FakeInferenceSession.run_calls == calls_before


@pytest.mark.asyncio
async def test_tts_service_onnx_loads_directly_from_bytes_without_tmp_file_by_default(tmp_path: Path, monkeypatch):
    store_root = tmp_path / "store"
    store = LocalObjectStore(store_root)
    store.put_bytes("models/mms-tts-quz/mms_tts_quz.onnx", b"in-memory-onnx")
    store.put_bytes("models/mms-tts-quz/vocab.json", json.dumps({"a": 0, "l": 15, "i": 3, " ": 36}).encode())
    store.put_bytes("models/mms-tts-quz/meta.json", json.dumps({"sampling_rate": 16000, "add_blank": True}).encode())

    monkeypatch.setenv("OBJECT_STORAGE_BACKEND", "local")
    monkeypatch.setenv("OBJECT_STORAGE_LOCAL_DIR", str(store_root))
    monkeypatch.delenv("TTS_ONNX_CACHE_DIR", raising=False)

    received: dict[str, object] = {}

    class FakeSessionOptions:
        intra_op_num_threads = 1
        inter_op_num_threads = 1
        enable_cpu_mem_arena = True

    class FakeInferenceSession:
        def __init__(self, model_input, sess_options=None, providers=None):
            received["model_input"] = model_input
            received["enable_cpu_mem_arena"] = getattr(sess_options, "enable_cpu_mem_arena", None)

        def run(self, output_names, inputs):
            return [np.full((1, 400), 0.1, dtype=np.float32)]

    fake_ort = SimpleNamespace(SessionOptions=FakeSessionOptions, InferenceSession=FakeInferenceSession)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)

    real_import = builtins.__import__

    def no_torch_import(name, *args, **kwargs):
        if name in {"torch", "transformers"}:
            raise ImportError(f"no {name}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_torch_import)
    monkeypatch.setattr(TTSService, "_instance", None)
    monkeypatch.setattr(TTSService, "_initialized", False)

    service = TTSService()
    audio = await service.synthesize_quechua("Alli")
    assert audio is not None and audio[:4] == b"RIFF"
    assert received["model_input"] == b"in-memory-onnx"
    assert received["enable_cpu_mem_arena"] is False


@pytest.mark.asyncio
async def test_tts_service_reads_and_writes_redis_cache_across_restarts(monkeypatch):
    import base64
    from database.redis_adapter import redis_adapter

    fake_store: dict[str, str] = {}

    class FakeRedisClient:
        async def get(self, key: str):
            return fake_store.get(key)

        async def setex(self, key: str, ttl: int, value: str):
            fake_store[key] = value
            return True

    monkeypatch.setattr(redis_adapter, "client", FakeRedisClient())
    monkeypatch.setattr(TTSService, "_instance", None)
    monkeypatch.setattr(TTSService, "_initialized", False)

    service = object.__new__(TTSService)
    service.mms_available = True
    service._onnx_enabled = True
    service.mms_model = None
    service._wav_cache = __import__("collections").OrderedDict()
    service._wav_cache_lock = __import__("threading").Lock()

    wav_fixture = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32
    key = service._redis_cache_key(service.normalize_text_for_tts("Alli punchaw", language="qu"))
    fake_store[key] = base64.b64encode(wav_fixture).decode("ascii")

    # Redis hit bypasses ONNX session initialization completely.
    def should_not_run(_text: str) -> bytes:
        raise AssertionError("ONNX should not run on Redis cache hit")

    service._synthesize_onnx_sync = should_not_run
    audio = await service.synthesize_quechua("Alli punchaw")
    assert audio == wav_fixture
