"""Validation of untrusted uploads before any expensive work is scheduled."""

from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Any, Mapping

from ..media import probe
from .config import ServiceConfig

__all__ = ["UploadValidationError", "sniff_video", "validate_metadata", "validate_probe"]

_SIGNATURES: tuple[tuple[bytes, int, str], ...] = (
    (b"ftyp", 4, "video/mp4"),
    (b"\x1a\x45\xdf\xa3", 0, "video/webm"),
    (b"RIFF", 0, "video/x-msvideo"),
)


class UploadValidationError(ValueError):
    """Raised when an upload fails a security or format check."""


def sniff_video(prefix: bytes, declared: str | None = None) -> str:
    """Return the detected video MIME type from a leading byte sample."""
    detected = ""
    for signature, offset, mime in _SIGNATURES:
        if prefix[offset:offset + len(signature)] == signature:
            if mime == "video/x-msvideo" and prefix[8:12] != b"AVI ":
                continue
            detected = mime
            break
    if not detected:
        raise UploadValidationError("upload does not look like MP4/MOV, WebM/MKV, or AVI")
    if declared:
        clean = declared.split(";", 1)[0].strip().lower()
        if clean not in {detected, "application/octet-stream", "video/octet-stream"}:
            if not (detected == "video/webm" and clean in {"video/mkv", "video/x-matroska"}):
                raise UploadValidationError(
                    f"declared content type {clean!r} does not match detected {detected!r}"
                )
    return detected


def validate_metadata(
    head: Mapping[str, Any],
    prefix: bytes,
    declared: str | None,
    config: ServiceConfig,
) -> tuple[str, str]:
    """Check size and magic bytes; return the MIME type and expected suffix."""
    exists = bool(head.get("exists", True))
    size = int(head.get("size", 0) or 0)
    if not exists or size <= 0:
        raise UploadValidationError("uploaded object is missing or empty")
    if size > config.max_upload_bytes:
        raise UploadValidationError(
            f"uploaded object is {size} bytes; limit is {config.max_upload_bytes}"
        )
    mime = sniff_video(prefix, declared)
    expected = mimetypes.guess_extension(mime) or ".bin"
    return mime, expected[0] if expected.startswith(".") else ".bin"


def validate_probe(path: Path, config: ServiceConfig) -> dict[str, Any]:
    """Run ffprobe and reject files that are not single-purpose A/V inputs."""
    try:
        info = probe(path)
    except Exception as exc:  # ffprobe failures are untrusted-input failures
        raise UploadValidationError(f"ffprobe could not read upload: {exc}") from exc
    streams = list(info.get("streams") or [])
    video = [stream for stream in streams if stream.get("codec_type") == "video"]
    audio = [stream for stream in streams if stream.get("codec_type") == "audio"]
    unexpected = {
        str(stream.get("codec_type")) for stream in streams
        if stream.get("codec_type") not in {"video", "audio"}
    }
    if unexpected:
        raise UploadValidationError(f"unexpected stream type(s): {sorted(unexpected)}")
    if not video or not audio:
        raise UploadValidationError("upload must contain both a video stream and an audio stream")
    duration = float(info.get("duration") or 0)
    if duration < config.min_duration_s:
        raise UploadValidationError(f"upload is too short: {duration:.3f}s")
    if duration > config.max_duration_s:
        raise UploadValidationError(
            f"upload is {duration:.1f}s; limit is {config.max_duration_s:.0f}s"
        )
    info["validated_streams"] = {"video": len(video), "audio": len(audio)}
    return info
