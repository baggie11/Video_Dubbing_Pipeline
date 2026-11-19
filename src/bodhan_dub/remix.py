"""Offline remix: rebuild dubbed MP4s from cached audio, with no API calls.

Useful after a partial run (budget/rate limits) or after changing the audio mix:
the translations, voices, fits, subtitles and segment JSON are already on disk,
so only ffmpeg + numpy work is needed.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .audio_mix import Placement, build_audio_track
from .clients import Cache
from .logging_utils import setup_logging
from .media import extract_audio_48k, mux_video, probe, read_wav, write_wav
from .timing import FitPlan, apply_fit
from .vad import SpeechInterval


def _speech_intervals(transcript: dict[str, Any]) -> list[SpeechInterval]:
    intervals: list[SpeechInterval] = []
    for chunk in transcript.get("chunks", []):
        for item in chunk.get("intervals", []):
            intervals.append(SpeechInterval(float(item["start"]), float(item["end"])))
    if not intervals:
        intervals = [SpeechInterval(float(c["start"]), float(c["end"])) for c in transcript.get("chunks", [])]
    return intervals


def _speak_payload(lang: str, record: dict[str, Any], voice_plans: dict[str, Any]) -> dict[str, Any]:
    instructions: dict[str, str] = {"lang": lang}
    plan = voice_plans.get(str(record.get("speaker", 0))) or {}
    if plan.get("style"):
        instructions["style"] = plan["style"]
    return {
        "op": "speak",
        "model": "indic-speak",
        "input": record["translation"],
        "voice": record["voice"],
        "instructions": json.dumps(instructions, ensure_ascii=False),
    }


def remix_outputs(out: Path, langs: list[str] | None = None, *, logger: Any = None) -> dict[str, Any]:
    out = Path(out).expanduser().resolve()
    logger = logger or setup_logging("INFO")
    report_path = out / "report.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    transcript = json.loads((out / "transcript.en.json").read_text(encoding="utf-8"))
    intervals = _speech_intervals(transcript)
    video_input = Path(report["run"]["input"])
    duration = probe(video_input)["duration"]
    cache = Cache(out / ".cache", logger)
    # Keep staging on the same drive as the output so os.replace() is atomic.
    work = Path(tempfile.mkdtemp(prefix="bodhan_remix_", dir=out))

    original_audio = extract_audio_48k(video_input, work / "original48k.wav")
    results: dict[str, Any] = {}
    try:
        selected = langs or list(report["languages"].keys())
        for lang in selected:
            segment_path = out / lang / f"segments.{lang}.json"
            if not segment_path.exists():
                logger.warning("no segment file; skipping", extra={"stage": "remix", "lang": lang})
                continue
            data = json.loads(segment_path.read_text(encoding="utf-8"))
            voice_plans = data.get("voice_plans", {})
            placements: list[Placement] = []
            missing = 0
            for record in data.get("segments", []):
                if not record.get("translation") or not str(record.get("status", "")).startswith("ok"):
                    continue
                raw = cache.get_bytes("speak", _speak_payload(lang, record, voice_plans))
                if raw is None:
                    missing += 1
                    logger.warning("cached TTS missing", extra={"stage": "remix", "lang": lang, "segment_id": record.get("id")})
                    continue
                synth = work / f"{lang}_{record['id']}_raw.wav"
                synth.write_bytes(raw)
                audio, sr = read_wav(synth, target_sr=24000)
                fit = FitPlan(
                    action=str(record.get("fit_action") or "pad"),
                    speed=float(record.get("speed") or 1.0),
                    reason="reconstructed from cached TTS",
                )
                fitted, _ = apply_fit(audio, sr, max(0.2, float(record["end"]) - float(record["start"])), fit)
                fit_path = work / f"{lang}_{record['id']}_fit.wav"
                write_wav(fit_path, fitted, sr)
                placements.append(Placement(float(record["start"]), float(record["end"]), fit_path))

            mixed = build_audio_track(
                placements, original_audio, work / f"{lang}_mixed.wav", duration, logger,
                work_dir=work, source_intervals=intervals,
            )
            staged = work / f"video.{lang}.mp4"
            mux_video(video_input, mixed, staged, duration)
            final = out / lang / f"video.{lang}.mp4"
            os.replace(staged, final)
            results[lang] = {"clips": len(placements), "missing_cache": missing, "video": str(final)}
            logger.info("remixed language", extra={"stage": "remix", "lang": lang, "clips": len(placements), "missing_cache": missing})

        report.setdefault("run", {})["remix"] = {
            "performed_at": datetime.now(timezone.utc).isoformat(),
            "reason": "Suppress original speech across all VAD speech windows; retain non-speech bed.",
            "method": "Rebuilt cached TTS clips and re-muxed without API calls.",
            "languages": results,
        }
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bodhan_dub.remix")
    parser.add_argument("--out", required=True, help="Existing pipeline output directory")
    parser.add_argument("--langs", help="Comma-separated languages to remix (default: all in report.json)")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    logger = setup_logging(args.log_level)
    langs = [lang.strip() for lang in args.langs.split(",") if lang.strip()] if args.langs else None
    result = remix_outputs(Path(args.out), langs, logger=logger)
    print(json.dumps({"status": "ok", "remixed": result["run"]["remix"]["languages"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
