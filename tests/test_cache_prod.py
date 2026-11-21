import logging
import threading
from pathlib import Path

from bodhan_dub.accounting import CostLedger
from bodhan_dub.clients import Cache, SpeakClient, TranslateClient, digest, short_digest
from bodhan_dub.config import Settings
from conftest import wav_bytes


def test_cache_hit_and_miss(tmp_path):
    cache = Cache(tmp_path, logging.getLogger("test"))
    payload = {"op": "translate", "text": "hello", "model": "m1"}
    assert cache.get_json("translate", payload) is None
    cache.put_json("translate", payload, {"translation": "नमस्ते"})
    assert cache.get_json("translate", payload) == {"translation": "नमस्ते"}
    assert len(digest(payload)) == 64
    meta = (tmp_path / "translate" / f"{digest(payload)}.meta.json").read_text(encoding="utf-8")
    assert "cache_version" in meta


def test_cache_invalidates_when_model_parameters_change(tmp_path):
    cache = Cache(tmp_path, logging.getLogger("test"))
    first = {"op": "translate", "text": "hello", "model": "m1"}
    second = {"op": "translate", "text": "hello", "model": "m2"}
    cache.put_json("translate", first, {"translation": "A"})
    assert cache.get_json("translate", second) is None
    assert digest(first) != digest(second)


def test_legacy_short_key_entries_are_still_readable(tmp_path):
    cache = Cache(tmp_path, logging.getLogger("test"))
    payload = {"op": "speak", "input": "hello"}
    legacy = tmp_path / "speak" / f"{short_digest(payload)}.wav"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(b"RIFFfake")
    assert cache.get_bytes("speak", payload) == b"RIFFfake"


def test_real_clients_record_accounting_events_without_network(tmp_path, monkeypatch):
    import requests

    for key in ("BODHAN_TRANSLATE_KEY", "BODHAN_SPEAK_KEY"):
        monkeypatch.setenv(key, "test-key")
    settings = Settings(
        input=Path("sample.mp4"), langs=["hi"], out=tmp_path / "out",
        cache_dir=tmp_path / "cache", use_llm=False,
    )
    ledger = CostLedger("job-real-clients")
    semaphore = threading.BoundedSemaphore(1)
    calls = []

    class Response:
        status_code = 200
        ok = True
        headers = {}
        content = wav_bytes()

        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    def fake_request(method, url, **kwargs):
        calls.append(url)
        if url.endswith("/translate"):
            return Response({"translation": "नमस्ते", "usage": {"completion_tokens": 5}})
        return Response({"unused": True})

    monkeypatch.setattr(requests, "request", fake_request)
    logger = logging.getLogger("test-real-clients")
    translator = TranslateClient(settings, logger, semaphore, ledger)
    speaker = SpeakClient(settings, logger, semaphore, ledger)

    assert translator.translate("hello", "hi", script="native", segment_id="s1")["translation"] == "नमस्ते"
    assert speaker.speak("नमस्ते", "Kavya", "hi", None, segment_id="s1")

    # Second calls are cache hits: no additional HTTP request.
    translator.translate("hello", "hi", script="native", segment_id="s1")
    speaker.speak("नमस्ते", "Kavya", "hi", None, segment_id="s1")
    assert len(calls) == 2

    summary = ledger.summary()
    assert summary["totals"]["provider_requests"] == 2
    assert summary["totals"]["cache_hits"] == 2
    assert summary["totals"]["cost_inr"] > 0
