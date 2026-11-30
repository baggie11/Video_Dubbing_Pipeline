import json
import logging
import threading

import requests

from bodhan_dub.clients import (
    CACHE_SCHEMA_VERSION,
    CACHE_VERSION,
    Cache,
    TranscribeClient,
    TranslateClient,
)
from bodhan_dub.config import Settings


def payload(op="translate", **extra):
    return {
        "op": op,
        "api": f"indic-{op}",
        "model": f"indic-{op}",
        "model_version": "1",
        "model_spec": f"indic-{op}@1",
        "key_id": "0123456789abcdef",
        "cache_schema_version": CACHE_SCHEMA_VERSION,
        "text": "hello",
        **extra,
    }


def meta_path(cache, kind, key):
    return Cache.meta_path(cache.path(kind, key, "json"))


def rewrite_meta(path, **changes):
    meta = json.loads(path.read_text(encoding="utf-8"))
    meta.update(changes)
    path.write_text(json.dumps(meta), encoding="utf-8")


def settings_for(tmp_path, monkeypatch=None, **overrides):
    if monkeypatch is not None:
        for name in ("BODHAN_TRANSLATE_KEY", "BODHAN_TRANSCRIBE_KEY"):
            monkeypatch.setenv(name, "secret-key")
    return Settings(
        input="sample.mp4",
        langs=["hi"],
        out=tmp_path / "out",
        cache_dir=tmp_path / "cache",
        use_llm=False,
        **overrides,
    )


def test_v4_roundtrip_and_meta_fields(tmp_path):
    cache = Cache(tmp_path, logging.getLogger("t"))
    key = payload()
    assert cache.get_json("translate", key) is None

    cache.put_json("translate", key, {"translation": "नमस्ते"})
    assert cache.get_json("translate", key) == {"translation": "नमस्ते"}
    meta = json.loads(meta_path(cache, "translate", cache.key(key)).read_text(encoding="utf-8"))
    assert CACHE_SCHEMA_VERSION == "v4"
    assert meta["cache_version"] == CACHE_SCHEMA_VERSION
    assert meta["operation"] == "translate"
    assert meta["key"] == cache.key(key)
    assert meta["bytes"] > 0

    cache.put_bytes("speak", key, b"RIFFfake")
    assert cache.get_bytes("speak", key) == b"RIFFfake"


def test_stale_key_operation_and_missing_meta_are_ignored(tmp_path):
    cache = Cache(tmp_path, logging.getLogger("t"))
    key = payload()
    cache.put_json("translate", key, {"translation": "old"})
    meta = meta_path(cache, "translate", cache.key(key))

    rewrite_meta(meta, cache_version=CACHE_VERSION)
    assert cache.get_json("translate", key) is None

    rewrite_meta(meta, cache_version=CACHE_SCHEMA_VERSION, key="wrong-key")
    assert cache.get_json("translate", key) is None

    rewrite_meta(meta, key=cache.key(key), operation="speak")
    assert cache.get_json("translate", key) is None

    meta.write_text("not json", encoding="utf-8")
    assert cache.get_json("translate", key) is None

    meta.unlink()
    assert cache.get_json("translate", key) is None


def test_bytes_with_wrong_byte_count_are_ignored(tmp_path):
    cache = Cache(tmp_path, logging.getLogger("t"))
    key = payload("speak")
    cache.put_bytes("speak", key, b"RIFFfake")
    binary = cache.path("speak", cache.key(key), "wav")
    meta = Cache.meta_path(binary)

    rewrite_meta(meta, bytes=999)
    assert cache.get_bytes("speak", key) is None

    rewrite_meta(meta, bytes=len(binary.read_bytes()))
    assert cache.get_bytes("speak", key) == b"RIFFfake"

    binary.write_bytes(b"RIFFfake changed")
    assert cache.get_bytes("speak", key) is None


def test_client_cache_payloads_include_version_contract(tmp_path, monkeypatch):
    monkeypatch.setenv("BODHAN_TRANSLATE_KEY", "secret-key")
    client = TranslateClient(
        settings_for(tmp_path), logging.getLogger("t"), threading.BoundedSemaphore(1)
    )
    captured = {}
    original_put = client.cache.put_json

    def capture(kind, payload_value, value):
        captured.update(kind=kind, payload=payload_value, value=value)
        original_put(kind, payload_value, value)

    monkeypatch.setattr(client.cache, "put_json", capture)

    class Response:
        status_code = 200
        ok = True
        headers = {}
        content = b""

        def json(self):
            return {"translation": "नमस्ते", "usage": {"completion_tokens": 2}}

    monkeypatch.setattr(requests, "request", lambda *a, **k: Response())
    client.translate("hello", "hi", script="native", segment_id="s1")

    sent = captured["payload"]
    assert captured["kind"] == "translate"
    assert sent["op"] == "translate"
    assert sent["api"] == "indic-translate"
    assert sent["model"] == "indic-translate"
    assert sent["model_version"] == "1"
    assert sent["key_id"] != "secret-key"
    assert "secret-key" not in json.dumps(sent)
    assert sent["cache_schema_version"] == CACHE_SCHEMA_VERSION
    assert sent["text"] == "hello"
    assert sent["target_language"] == "hi"
    assert sent["script"] == "native"


def test_transcribe_payload_carries_qa_flag(tmp_path, monkeypatch):
    from conftest import wav_bytes

    monkeypatch.setenv("BODHAN_TRANSCRIBE_KEY", "secret-key")
    wav = tmp_path / "chunk.wav"
    wav.write_bytes(wav_bytes())
    client = TranscribeClient(
        settings_for(tmp_path), logging.getLogger("t"), threading.BoundedSemaphore(1)
    )
    captured = []
    original_put = client.cache.put_json

    def capture(kind, payload_value, value):
        captured.append(payload_value)
        original_put(kind, payload_value, value)

    monkeypatch.setattr(client.cache, "put_json", capture)

    class Response:
        status_code = 200
        ok = True
        headers = {}
        content = b""

        def json(self):
            return {"text": "spoken"}

    monkeypatch.setattr(requests, "request", lambda *a, **k: Response())
    assert client.transcribe(wav, "hi", qa=True) == "spoken"
    assert client.transcribe(wav, "hi", qa=False) == "spoken"  # different cache key

    assert len(captured) == 2
    assert captured[0]["qa"] is True
    assert captured[1]["qa"] is False
    assert captured[0]["api"] == "indic-transcribe"
    assert captured[0]["cache_schema_version"] == CACHE_SCHEMA_VERSION
    assert captured[0]["key_id"] != "secret-key"
