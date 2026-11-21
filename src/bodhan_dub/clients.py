"""Bodhan model clients and the companion LLM client.

Every ASR / MT / TTS call goes through one of the three Bodhan clients below.
Each model uses its own API key. Calls are cached by content hash so reruns and
API outages do not repeat paid work, are concurrency-limited with backoff, and
emit structured accounting events for both cache hits and provider requests.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import random
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

import requests
import soundfile as sf

from .accounting import QA_ASR, SOURCE_ASR, TTS, TRANSLATION, CostLedger, estimate_cost
from .config import BODHAN_BASE_URL, Settings

RETRYABLE = {408, 409, 425, 429, 500, 502, 503, 504}
CACHE_VERSION = "v2"


class BodhanError(RuntimeError):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        request_id: str | None = None,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(f"[{status}] {code}: {message} (request_id={request_id})")
        self.status = status
        self.code = code
        self.request_id = request_id
        self.retry_after_s = retry_after_s


@dataclass
class CallStats:
    calls: int = 0
    retries: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    provider_requests: int = 0
    billable_calls: int = 0
    failed_requests: int = 0
    latency_s: float = 0.0
    translated_tokens: int = 0
    tts_chars: int = 0
    audio_seconds: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "retries": self.retries,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "provider_requests": self.provider_requests,
            "billable_calls": self.billable_calls,
            "failed_requests": self.failed_requests,
            "latency_s": round(self.latency_s, 3),
            "translated_tokens": self.translated_tokens,
            "tts_chars": self.tts_chars,
            "audio_seconds": round(self.audio_seconds, 3),
        }


def digest(payload: Any) -> str:
    """Full SHA-256 cache key."""
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def short_digest(payload: Any) -> str:
    """Legacy 24-character key kept readable for pre-v2 cache entries."""
    return digest(payload)[:24]


class Cache:
    def __init__(self, root: Path | str | None, logger: logging.Logger, enabled: bool = True) -> None:
        self.root = Path(root) if root else Path.cwd()
        self.logger = logger
        self.enabled = enabled
        self._lock = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}

    def key(self, payload: Any) -> str:
        return digest(payload)

    def path(self, kind: str, key: str, suffix: str) -> Path:
        folder = self.root / kind
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{key}.{suffix}"

    @contextmanager
    def lock(self, kind: str, payload: Any) -> Iterator[None]:
        """Serialize duplicate concurrent requests for the same payload."""
        name = f"{kind}:{self.key(payload)}"
        with self._lock:
            lock = self._key_locks.setdefault(name, threading.Lock())
        with lock:
            yield

    def _candidate_paths(self, kind: str, payload: Any, suffix: str) -> list[Path]:
        key = self.key(payload)
        candidates = [self.path(kind, key, suffix)]
        legacy = self.path(kind, key[:24], suffix)
        if legacy != candidates[0]:
            candidates.append(legacy)
        return candidates

    def get_json(self, kind: str, payload: Any) -> Any | None:
        if not self.enabled:
            return None
        for path in self._candidate_paths(kind, payload, "json"):
            if not path.exists():
                continue
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
        return None

    def put_json(self, kind: str, payload: Any, value: Any) -> None:
        if not self.enabled:
            return
        key = self.key(payload)
        content = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self._write(kind, key, "json", content, payload)

    def get_bytes(self, kind: str, payload: Any) -> bytes | None:
        if not self.enabled:
            return None
        for path in self._candidate_paths(kind, payload, "wav"):
            if not path.exists():
                continue
            try:
                data = path.read_bytes()
                if data:
                    return data
            except OSError:
                continue
        return None

    def put_bytes(self, kind: str, payload: Any, value: bytes) -> None:
        if not self.enabled:
            return
        if not value:
            return
        key = self.key(payload)
        self._write(kind, key, "wav", value, payload)

    def _write(self, kind: str, key: str, suffix: str, content: bytes, payload: Any) -> None:
        primary = self.path(kind, key, suffix)
        self._atomic_write(primary, content)
        meta = {
            "cache_version": CACHE_VERSION,
            "operation": kind,
            "key": key,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "payload_sha256": hashlib.sha256(
                json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
            ).hexdigest(),
            "bytes": len(content),
        }
        self._atomic_write(
            primary.with_suffix(".meta.json"),
            json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"),
        )
        legacy = self.path(kind, key[:24], suffix)
        if legacy != primary and not legacy.exists():
            self._atomic_write(legacy, content)

    @staticmethod
    def _atomic_write(path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
        tmp.write_bytes(content)
        os.replace(tmp, path)


class BaseClient:
    def __init__(
        self,
        settings: Settings,
        logger: logging.Logger,
        semaphore: threading.BoundedSemaphore,
        ledger: CostLedger | None = None,
    ) -> None:
        self.settings = settings
        self.logger = logger
        self.semaphore = semaphore
        self.ledger = ledger
        self.stats = CallStats()
        self.cache = Cache(settings.cache_dir, logger, enabled=not getattr(settings, "force", False))

    @staticmethod
    def _retry_after(response: requests.Response) -> float | None:
        raw = response.headers.get("Retry-After") if getattr(response, "headers", None) else None
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:
            return None

    def _request(
        self,
        method: str,
        url: str,
        *,
        attempts: int,
        operation: str = "",
        logical_id: str = "",
        segment_id: str = "",
        language: str = "",
        model: str = "",
        input_size: int = 0,
        accounting: Callable[[requests.Response], dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> requests.Response:
        last_error: BodhanError | None = None
        for attempt in range(1, attempts + 1):
            started = time.perf_counter()
            try:
                with self.semaphore:
                    response = requests.request(method, url, timeout=kwargs.pop("timeout", 120), **kwargs)
            except requests.RequestException as exc:
                last_error = BodhanError(0, "network_error", str(exc))
                self._record_failure(operation, logical_id, segment_id, language, model, attempt, 0.0, last_error, input_size)
                self.logger.warning("network error", extra={"url": url, "attempt": attempt, "error": str(exc)})
            else:
                latency = time.perf_counter() - started
                self.stats.latency_s += latency
                self.stats.provider_requests += 1
                if response.ok:
                    self.stats.calls += 1
                    self.stats.billable_calls += 1
                    extras: dict[str, Any] = {}
                    if accounting is not None:
                        try:
                            extras = accounting(response) or {}
                        except Exception as exc:  # pragma: no cover - accounting must never break the call
                            self.logger.warning("accounting callback failed", extra={"error": str(exc)})
                    if self.ledger is not None:
                        self.ledger.record(
                            operation=operation,
                            logical_id=logical_id or f"{language}:{segment_id}:{operation}",
                            segment_id=segment_id,
                            language=language,
                            model=model,
                            attempt=attempt,
                            input_size=int(extras.pop("input_size", input_size)),
                            output_size=int(extras.pop("output_size", len(response.content or b""))),
                            input_seconds=float(extras.pop("input_seconds", 0.0)),
                            output_seconds=float(extras.pop("output_seconds", 0.0)),
                            latency_s=latency,
                            cost_inr=float(extras.pop("cost_inr", 0.0)),
                            provider_request=True,
                            billable=True,
                            success=True,
                            **extras,
                        )
                    return response
                try:
                    envelope = response.json().get("error", {})
                except ValueError:
                    envelope = {}
                retry_after = self._retry_after(response)
                last_error = BodhanError(
                    response.status_code,
                    str(envelope.get("code", "unknown")),
                    str(envelope.get("message", response.text[:300])),
                    envelope.get("request_id"),
                    retry_after,
                )
                self._record_failure(operation, logical_id, segment_id, language, model, attempt, latency, last_error, input_size)
                if response.status_code not in RETRYABLE and not (response.status_code == 401 and attempt < attempts):
                    raise last_error
            if attempt < attempts:
                self.stats.retries += 1
                delay = min(8.0, 0.6 * (2 ** (attempt - 1))) + random.uniform(0, 0.25)
                if last_error is not None and last_error.retry_after_s is not None:
                    delay = max(delay, min(30.0, last_error.retry_after_s))
                self.logger.warning(
                    "retrying Bodhan call",
                    extra={"url": url, "attempt": attempt, "delay_s": round(delay, 2), "error": str(last_error)},
                )
                time.sleep(delay)
        raise last_error or BodhanError(0, "unknown", "request failed")

    def _record_failure(
        self,
        operation: str,
        logical_id: str,
        segment_id: str,
        language: str,
        model: str,
        attempt: int,
        latency: float,
        error: BodhanError,
        input_size: int,
    ) -> None:
        self.stats.failed_requests += 1
        if self.ledger is None or not operation:
            return
        self.ledger.record(
            operation=operation,
            logical_id=logical_id or f"{language}:{segment_id}:{operation}",
            segment_id=segment_id,
            language=language,
            model=model,
            attempt=attempt,
            input_size=int(input_size),
            latency_s=latency,
            cost_inr=0.0,
            provider_request=True,
            billable=False,
            success=False,
            error=str(error),
        )

    def _record_cache_hit(
        self,
        operation: str,
        logical_id: str,
        segment_id: str,
        language: str,
        model: str,
        input_size: int,
    ) -> None:
        self.stats.cache_hits += 1
        if self.ledger is None:
            return
        self.ledger.record(
            operation=operation,
            logical_id=logical_id or f"{language}:{segment_id}:{operation}",
            segment_id=segment_id,
            language=language,
            model=model,
            attempt=1,
            input_size=int(input_size),
            cost_inr=0.0,
            cache_hit=True,
            provider_request=False,
            billable=False,
            success=True,
        )

    def _record_cache_miss(self) -> None:
        self.stats.cache_misses += 1


class TranscribeClient(BaseClient):
    """Indic-Transcribe. Returns `text` only; timing comes from VAD/chunking."""

    model = "indic-transcribe"

    def transcribe(
        self,
        wav_path: Path,
        language: str,
        *,
        segment_id: str = "",
        qa: bool = False,
    ) -> str:
        payload = {"op": "transcribe", "language": language, "model": self.model, "bytes": wav_path.read_bytes()}
        operation = QA_ASR if qa else SOURCE_ASR
        logical_id = f"{language}:{segment_id}:{operation}"
        input_seconds = payload_duration(wav_path)
        with self.cache.lock("transcribe", payload):
            cached = self.cache.get_json("transcribe", payload)
            if cached is not None:
                self._record_cache_hit(operation, logical_id, segment_id, language, self.model, int(input_seconds * 1000))
                return str(cached.get("text", ""))
            self._record_cache_miss()
            with wav_path.open("rb") as handle:
                response = self._request(
                    "POST",
                    f"{BODHAN_BASE_URL}/v1/audio/transcriptions",
                    attempts=getattr(self.settings, "max_transcribe_retries", 4),
                    operation=operation,
                    logical_id=logical_id,
                    segment_id=segment_id,
                    language=language,
                    model=self.model,
                    input_size=wav_path.stat().st_size,
                    accounting=lambda _: {
                        "input_seconds": input_seconds,
                        "cost_inr": estimate_cost(operation, audio_seconds=input_seconds),
                    },
                    headers={"Authorization": f"Bearer {self.settings.transcribe_key()}"},
                    files={"file": (wav_path.name, handle, "audio/wav")},
                    data={"model": self.model, "language": language},
                )
            text = str(response.json().get("text", "")).strip()
            self.stats.audio_seconds += input_seconds
            if text:
                self.cache.put_json("transcribe", payload, {"text": text})
            self.logger.info(
                "transcribed chunk",
                extra={"stage": operation, "segment_id": segment_id, "language": language, "chars": len(text)},
            )
            return text


class TranslateClient(BaseClient):
    """Indic-Translate. Uses POST /translate, falling back to the documented
    OpenAI-compatible chat transport when the gateway does not expose that route.
    """

    model = "indic-translate"

    def __init__(
        self,
        settings: Settings,
        logger: logging.Logger,
        semaphore: threading.BoundedSemaphore,
        ledger: CostLedger | None = None,
    ) -> None:
        super().__init__(settings, logger, semaphore, ledger)
        self._chat_only = False
        self._transport_lock = threading.Lock()

    def _usage(self, response: requests.Response, *, chat: bool) -> dict[str, Any]:
        raw = response.json()
        usage = raw.get("usage", {}) if chat else raw.get("usage", {})
        tokens = int(usage.get("completion_tokens", 0) or 0)
        return {
            "translated_tokens": tokens,
            "cost_inr": estimate_cost(TRANSLATION, tokens=tokens),
        }

    def translate(
        self,
        text: str,
        target_language: str,
        *,
        script: str,
        segment_id: str = "",
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]:
        if target_language == "en" and script == "codemix":
            script = "native"  # codemix is not available for English
        body: dict[str, Any] = {"text": text, "target_language": target_language, "script": script}
        if max_output_tokens is not None:
            body["max_output_tokens"] = max_output_tokens
        payload = {"op": "translate", "model": self.model, **body}
        logical_id = f"{target_language}:{segment_id}:{TRANSLATION}"
        with self.cache.lock("translate", payload):
            cached = self.cache.get_json("translate", payload)
            if cached is not None:
                self._record_cache_hit(TRANSLATION, logical_id, segment_id, target_language, self.model, len(text))
                return cached
            self._record_cache_miss()

            result: dict[str, Any] | None = None
            with self._transport_lock:
                if not self._chat_only:
                    try:
                        response = self._request(
                            "POST",
                            f"{BODHAN_BASE_URL}/translate",
                            attempts=getattr(self.settings, "max_translate_retries", 4),
                            operation=TRANSLATION,
                            logical_id=logical_id,
                            segment_id=segment_id,
                            language=target_language,
                            model=self.model,
                            input_size=len(text),
                            accounting=lambda resp: self._usage(resp, chat=False),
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
                            extra={"stage": TRANSLATION, "status": exc.status},
                        )

            if self._chat_only:
                chat_body: dict[str, Any] = {
                    "model": self.model,
                    "target_language": target_language,
                    "script": script,
                    "messages": [{"role": "user", "content": text}],
                }
                if max_output_tokens is not None:
                    chat_body["max_output_tokens"] = max_output_tokens
                response = self._request(
                    "POST",
                    f"{BODHAN_BASE_URL}/v1/chat/completions",
                    attempts=getattr(self.settings, "max_translate_retries", 4),
                    operation=TRANSLATION,
                    logical_id=logical_id,
                    segment_id=segment_id,
                    language=target_language,
                    model=self.model,
                    input_size=len(text),
                    accounting=lambda resp: self._usage(resp, chat=True),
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

            if result is None:
                raise BodhanError(0, "missing_translation", "no translation response")
            if "translation" not in result:
                raise BodhanError(0, "missing_translation", str(result)[:300])
            translation = str(result.get("translation", "")).strip()
            if not translation:
                raise BodhanError(0, "empty_translation", "Indic-Translate returned empty text")
            result["translation"] = translation
            tokens = int(result.get("usage", {}).get("completion_tokens", 0))
            self.stats.translated_tokens += tokens
            self.cache.put_json("translate", payload, result)
            self.logger.info(
                "translated segment",
                extra={
                    "stage": TRANSLATION, "segment_id": segment_id, "lang": target_language,
                    "truncated": bool(result.get("truncated")), "chars": len(translation),
                },
            )
            return result


class SpeakClient(BaseClient):
    """Indic-Speak. Returns WAV bytes (PCM16, 24 kHz, mono)."""

    model = "indic-speak"

    def speak(
        self,
        text: str,
        voice: str,
        language: str,
        style: str | None,
        *,
        segment_id: str = "",
    ) -> bytes:
        instructions: dict[str, str] = {"lang": language}
        if style:
            instructions["style"] = style
        body = {
            "model": self.model,
            "input": text,
            "voice": voice,
            "instructions": json.dumps(instructions, ensure_ascii=False),
        }
        payload = {"op": "speak", "model": self.model, **body}
        logical_id = f"{language}:{segment_id}:{TTS}:{voice}"
        with self.cache.lock("speak", payload):
            cached = self.cache.get_bytes("speak", payload)
            if cached is not None:
                self._record_cache_hit(TTS, logical_id, segment_id, language, self.model, len(text))
                return cached
            self._record_cache_miss()
            response = self._request(
                "POST",
                f"{BODHAN_BASE_URL}/v1/audio/speech",
                attempts=getattr(self.settings, "max_synth_retries", 3),
                operation=TTS,
                logical_id=logical_id,
                segment_id=segment_id,
                language=language,
                model=f"{self.model}:{voice}",
                input_size=len(text),
                accounting=lambda _: {
                    "tts_chars": len(text),
                    "cost_inr": estimate_cost(TTS, tts_chars=len(text)),
                },
                headers={"Authorization": f"Bearer {self.settings.speak_key()}"},
                json=body,
            )
            audio = response.content
            if not audio:
                raise BodhanError(response.status_code, "empty_audio", "Speak returned no audio")
            try:
                info = sf.info(io.BytesIO(audio))
                if info.duration <= 0 or info.samplerate <= 0:
                    raise ValueError("invalid audio header")
            except Exception as exc:
                raise BodhanError(response.status_code, "invalid_audio", f"Speak returned invalid WAV: {exc}") from exc
            self.stats.tts_chars += len(text)
            self.cache.put_bytes("speak", payload, audio)
            self.logger.info(
                "synthesized segment",
                extra={
                    "stage": TTS, "segment_id": segment_id, "voice": voice, "lang": language,
                    "chars": len(text), "bytes": len(audio),
                },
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
        return float(sf.info(str(wav_path)).duration)
    except Exception:
        return 0.0


@dataclass
class Clients:
    settings: Settings
    logger: logging.Logger
    ledger: CostLedger | None = None
    transcribe: TranscribeClient = field(init=False)
    translate: TranslateClient = field(init=False)
    speak: SpeakClient = field(init=False)
    llm: LLMClient = field(init=False)

    def __post_init__(self) -> None:
        semaphore = threading.BoundedSemaphore(self.settings.max_workers)
        self.transcribe = TranscribeClient(self.settings, self.logger, semaphore, self.ledger)
        self.translate = TranslateClient(self.settings, self.logger, semaphore, self.ledger)
        self.speak = SpeakClient(self.settings, self.logger, semaphore, self.ledger)
        self.llm = LLMClient(self.settings, self.logger)
