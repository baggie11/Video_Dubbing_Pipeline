"""Bodhan model clients and the companion LLM client.

Every ASR / MT / TTS call goes through one of the three Bodhan clients below.
Each model uses its own API key. Calls are cached by content hash so reruns and
API outages do not repeat paid work, and are concurrency-limited with backoff.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import requests

from .config import BODHAN_BASE_URL, Settings

RETRYABLE = {429, 500, 502, 503, 504}


class BodhanError(RuntimeError):
    def __init__(self, status: int, code: str, message: str, request_id: str | None = None) -> None:
        super().__init__(f"[{status}] {code}: {message} (request_id={request_id})")
        self.status = status
        self.code = code
        self.request_id = request_id


@dataclass
class CallStats:
    calls: int = 0
    retries: int = 0
    cache_hits: int = 0
    latency_s: float = 0.0
    translated_tokens: int = 0
    tts_chars: int = 0
    audio_seconds: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "retries": self.retries,
            "cache_hits": self.cache_hits,
            "latency_s": round(self.latency_s, 3),
            "translated_tokens": self.translated_tokens,
            "tts_chars": self.tts_chars,
            "audio_seconds": round(self.audio_seconds, 3),
        }


class Cache:
    def __init__(self, root: Path, logger: logging.Logger, enabled: bool = True) -> None:
        self.root = root
        self.logger = logger
        self.enabled = enabled

    def path(self, kind: str, key: str, suffix: str) -> Path:
        folder = self.root / kind
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{key}.{suffix}"

    def get_json(self, kind: str, payload: Any) -> Any | None:
        if not self.enabled:
            return None
        path = self.path(kind, digest(payload), "json")
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return None
        return None

    def put_json(self, kind: str, payload: Any, value: Any) -> None:
        if not self.enabled:
            return
        path = self.path(kind, digest(payload), "json")
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def get_bytes(self, kind: str, payload: Any) -> bytes | None:
        if not self.enabled:
            return None
        path = self.path(kind, digest(payload), "wav")
        return path.read_bytes() if path.exists() else None

    def put_bytes(self, kind: str, payload: Any, value: bytes) -> None:
        if not self.enabled:
            return
        self.path(kind, digest(payload), "wav").write_bytes(value)


def digest(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


class BaseClient:
    def __init__(self, settings: Settings, logger: logging.Logger, semaphore: threading.BoundedSemaphore) -> None:
        self.settings = settings
        self.logger = logger
        self.semaphore = semaphore
        self.stats = CallStats()
        self.cache = Cache(settings.cache_dir, logger, enabled=not getattr(settings, "force", False))

    def _request(self, method: str, url: str, *, attempts: int, **kwargs: Any) -> requests.Response:
        last_error: BodhanError | None = None
        for attempt in range(1, attempts + 1):
            started = time.perf_counter()
            try:
                with self.semaphore:
                    response = requests.request(method, url, timeout=kwargs.pop("timeout", 120), **kwargs)
            except requests.RequestException as exc:
                last_error = BodhanError(0, "network_error", str(exc))
                self.logger.warning("network error", extra={"url": url, "attempt": attempt, "error": str(exc)})
            else:
                self.stats.latency_s += time.perf_counter() - started
                if response.ok:
                    self.stats.calls += 1
                    return response
                try:
                    envelope = response.json().get("error", {})
                except ValueError:
                    envelope = {}
                last_error = BodhanError(
                    response.status_code,
                    str(envelope.get("code", "unknown")),
                    str(envelope.get("message", response.text[:300])),
                    envelope.get("request_id"),
                )
                if response.status_code not in RETRYABLE and not (response.status_code == 401 and attempt < attempts):
                    raise last_error
            if attempt < attempts:
                self.stats.retries += 1
                delay = min(8.0, 0.6 * (2 ** (attempt - 1))) + random.uniform(0, 0.25)
                self.logger.warning(
                    "retrying Bodhan call",
                    extra={"url": url, "attempt": attempt, "delay_s": round(delay, 2), "error": str(last_error)},
                )
                time.sleep(delay)
        raise last_error or BodhanError(0, "unknown", "request failed")


class TranscribeClient(BaseClient):
    """Indic-Transcribe. Returns `text` only; timing comes from VAD/chunking."""

    def transcribe(self, wav_path: Path, language: str, *, segment_id: str = "") -> str:
        payload = {"op": "transcribe", "language": language, "bytes": wav_path.read_bytes()}
        cached = self.cache.get_json("transcribe", payload)
        if cached is not None:
            self.stats.cache_hits += 1
            return str(cached["text"])
        with wav_path.open("rb") as handle:
            response = self._request(
                "POST",
                f"{BODHAN_BASE_URL}/v1/audio/transcriptions",
                attempts=4,
                headers={"Authorization": f"Bearer {self.settings.transcribe_key()}"},
                files={"file": (wav_path.name, handle, "audio/wav")},
                data={"model": "indic-transcribe", "language": language},
            )
        text = str(response.json().get("text", "")).strip()
        self.stats.audio_seconds += payload_duration(wav_path)
        self.cache.put_json("transcribe", payload, {"text": text})
        self.logger.info(
            "transcribed chunk",
            extra={"stage": "transcribe", "segment_id": segment_id, "language": language, "chars": len(text)},
        )
        return text


class TranslateClient(BaseClient):
    """Indic-Translate. Uses POST /translate, falling back to the documented
    OpenAI-compatible chat transport when the gateway does not expose that route.
    """

    def __init__(self, settings: Settings, logger: logging.Logger, semaphore: threading.BoundedSemaphore) -> None:
        super().__init__(settings, logger, semaphore)
        self._chat_only = False
        self._transport_lock = threading.Lock()

    def translate(self, text: str, target_language: str, *, script: str, segment_id: str = "", max_output_tokens: int | None = None) -> dict[str, Any]:
        if target_language == "en" and script == "codemix":
            script = "native"  # codemix is not available for English
        body: dict[str, Any] = {"text": text, "target_language": target_language, "script": script}
        if max_output_tokens is not None:
            body["max_output_tokens"] = max_output_tokens
        payload = {"op": "translate", **body}
        cached = self.cache.get_json("translate", payload)
        if cached is not None:
            self.stats.cache_hits += 1
            return cached

        result: dict[str, Any] | None = None
        with self._transport_lock:
            if not self._chat_only:
                try:
                    response = self._request(
                        "POST",
                        f"{BODHAN_BASE_URL}/translate",
                        attempts=self.settings.max_translate_retries,
                        headers={"Authorization": f"Bearer {self.settings.translate_key()}"},
                        json=body,
                    )
                    result = response.json()
                except BodhanError as exc:
                    if exc.status not in (404, 405):
                        raise
                    self._chat_only = True
                    self.logger.warning(
                        "/translate route unavailable; switching to chat-completions transport",
                        extra={"stage": "translate", "status": exc.status},
                    )

        if self._chat_only:
            chat_body: dict[str, Any] = {
                "model": "indic-translate",
                "target_language": target_language,
                "script": script,
                "messages": [{"role": "user", "content": text}],
            }
            if max_output_tokens is not None:
                chat_body["max_output_tokens"] = max_output_tokens
            response = self._request(
                "POST",
                f"{BODHAN_BASE_URL}/v1/chat/completions",
                attempts=self.settings.max_translate_retries,
                headers={"Authorization": f"Bearer {self.settings.translate_key()}"},
                json=chat_body,
            )
            raw = response.json()
            try:
                choice = raw["choices"][0]
                result = {
                    "translation": choice["message"]["content"],
                    "truncated": choice.get("finish_reason") == "length",
                    "usage": raw.get("usage", {}),
                    "target_language": target_language,
                    "script": script,
                }
            except (KeyError, IndexError, TypeError) as exc:
                raise BodhanError(response.status_code, "invalid_chat_response", str(exc)) from exc

        assert result is not None
        if "translation" not in result:
            raise BodhanError(0, "missing_translation", str(result)[:300])
        self.stats.translated_tokens += int(result.get("usage", {}).get("completion_tokens", 0))
        self.cache.put_json("translate", payload, result)
        self.logger.info(
            "translated segment",
            extra={
                "stage": "translate", "segment_id": segment_id, "lang": target_language,
                "truncated": bool(result.get("truncated")), "chars": len(str(result["translation"])),
            },
        )
        return result


class SpeakClient(BaseClient):
    """Indic-Speak. Returns WAV bytes (PCM16, 24 kHz, mono)."""

    def speak(self, text: str, voice: str, language: str, style: str | None, *, segment_id: str = "") -> bytes:
        instructions: dict[str, str] = {"lang": language}
        if style:
            instructions["style"] = style
        body = {
            "model": "indic-speak",
            "input": text,
            "voice": voice,
            "instructions": json.dumps(instructions, ensure_ascii=False),
        }
        payload = {"op": "speak", **body}
        cached = self.cache.get_bytes("speak", payload)
        if cached is not None:
            self.stats.cache_hits += 1
            return cached
        response = self._request(
            "POST",
            f"{BODHAN_BASE_URL}/v1/audio/speech",
            attempts=self.settings.max_synth_retries,
            headers={"Authorization": f"Bearer {self.settings.speak_key()}"},
            json=body,
        )
        audio = response.content
        if not audio:
            raise BodhanError(response.status_code, "empty_audio", "Speak returned no audio")
        self.stats.tts_chars += len(text)
        self.cache.put_bytes("speak", payload, audio)
        self.logger.info(
            "synthesized segment",
            extra={"stage": "speak", "segment_id": segment_id, "voice": voice, "lang": language, "chars": len(text), "bytes": len(audio)},
        )
        return audio


class LLMClient:
    """Optional general-purpose LLM used only for planning/judgment on English text."""

    def __init__(self, settings: Settings, logger: logging.Logger) -> None:
        self.settings = settings
        self.logger = logger
        self.enabled = bool(settings.use_llm and settings.llm_base_url and settings.llm_model and settings.llm_api_key)
        self.client: Any | None = None
        if self.enabled:
            try:
                from openai import OpenAI

                self.client = OpenAI(base_url=settings.llm_base_url, api_key=settings.llm_api_key, timeout=60.0, max_retries=2)
            except Exception as exc:  # pragma: no cover
                self.logger.warning("LLM client unavailable; using deterministic fallbacks", extra={"error": str(exc)})
                self.enabled = False

    def ask_json(self, system: str, user: str, fallback: Any, *, stage: str, segment_id: str = "") -> Any:
        if not self.enabled or self.client is None:
            return fallback
        try:
            response = self.client.chat.completions.create(
                model=self.settings.llm_model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                temperature=0,
            )
            content = response.choices[0].message.content or ""
            return parse_json(content, fallback)
        except Exception as exc:
            self.logger.warning(
                "LLM call failed; using deterministic fallback",
                extra={"stage": stage, "segment_id": segment_id, "error": str(exc)},
            )
            return fallback


def parse_json(content: str, fallback: Any) -> Any:
    text = content.strip()
    if text.startswith("```"):
        text = text.split("```", 2)[1]
        if text.lstrip().startswith("json"):
            text = text.lstrip()[4:]
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        start, end = text.find("["), text.rfind("]")
    if start == -1 or end <= start:
        return fallback
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return fallback


def payload_duration(wav_path: Path) -> float:
    try:
        import soundfile as sf

        return float(sf.info(wav_path).duration)
    except Exception:
        return 0.0


@dataclass
class Clients:
    settings: Settings
    logger: logging.Logger
    transcribe: TranscribeClient = field(init=False)
    translate: TranslateClient = field(init=False)
    speak: SpeakClient = field(init=False)
    llm: LLMClient = field(init=False)

    def __post_init__(self) -> None:
        semaphore = threading.BoundedSemaphore(self.settings.max_workers)
        self.transcribe = TranscribeClient(self.settings, self.logger, semaphore)
        self.translate = TranslateClient(self.settings, self.logger, semaphore)
        self.speak = SpeakClient(self.settings, self.logger, semaphore)
        self.llm = LLMClient(self.settings, self.logger)
