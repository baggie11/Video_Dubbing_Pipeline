import json

import requests

from bodhan_dub.clients import BodhanError, Cache, parse_json


def test_parse_json_handles_fences_and_fallback():
    assert parse_json('```json\n{"a": 1}\n```', {}) == {"a": 1}
    assert parse_json("not json", {"fallback": True}) == {"fallback": True}


def test_cache_roundtrip(tmp_path):
    import logging

    cache = Cache(tmp_path, logging.getLogger("test"))
    payload = {"op": "translate", "text": "नमस्ते"}
    assert cache.get_json("translate", payload) is None
    cache.put_json("translate", payload, {"translation": "ok"})
    assert cache.get_json("translate", payload) == {"translation": "ok"}
    cache.put_bytes("speak", payload, b"RIFFfake")
    assert cache.get_bytes("speak", payload) == b"RIFFfake"


def test_error_envelope_is_parsed(monkeypatch):
    from bodhan_dub.clients import BaseClient

    class Settings:
        max_translate_retries = 1
        cache_dir = None

    class Response:
        status_code = 400
        ok = False
        text = "bad"

        def json(self):
            return {"error": {"code": "unsupported_language", "message": "nope", "request_id": "r1"}}

    class Session:
        pass

    client = BaseClient(Settings(), __import__("logging").getLogger("t"), __import__("threading").BoundedSemaphore(1))
    monkeypatch.setattr(requests, "request", lambda *a, **k: Response())
    try:
        client._request("POST", "https://example.invalid", attempts=1)
    except BodhanError as exc:
        assert exc.code == "unsupported_language"
        assert exc.request_id == "r1"
    else:
        raise AssertionError("expected BodhanError")
