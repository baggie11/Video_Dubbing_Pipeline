"""CLI entry point: python -m bodhan_dub ..."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from .config import (
    SUPPORTED_LANGUAGES,
    VAD_CLICK_CREST_DB,
    VAD_CLICK_MAX_S,
    VAD_MAX_FLATNESS,
    VAD_MIN_CONTRAST_DB,
    VAD_NOISE_PERCENTILE,
    VAD_PEAK_PERCENTILE,
    VAD_STATIONARY_STD_DB,
    Settings,
)
from .pipeline import run_pipeline


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m bodhan_dub",
        description="Dub an English video into Indian languages with Bodhan models.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--input", required=True, help="Local MP4/MOV/MKV/WebM video, 1-15 minutes")
    parser.add_argument("--langs", required=True, help="Comma-separated target codes, e.g. hi,ta,bn")
    parser.add_argument("--out", required=True, help="Output directory")
    parser.add_argument("--glossary", help="YAML glossary of terms to keep consistent")
    parser.add_argument("--voices", help="YAML voice overrides")
    parser.add_argument("--code-mixed", action="store_true", help="Use Indic-Translate's codemix script")
    parser.add_argument("--style", help="Indic-Speak delivery style (default: educational lecture)")
    parser.add_argument(
        "--voice-gender", choices=("female", "male"), default="female",
        help="Voice to use when only one presenter is detected (default: female/Anitha for Tamil)",
    )
    parser.add_argument(
        "--speaker-backend", choices=("pitch", "off"), default="pitch",
        help="Pitch-based speaker grouping; 'off' forces one speaker",
    )
    parser.add_argument("--speaker-sample-rate", type=int, default=16000)
    parser.add_argument("--speaker-window-s", type=float, default=2.5)
    parser.add_argument("--speaker-window-overlap-s", type=float, default=0.5)
    parser.add_argument("--speaker-min-window-s", type=float, default=0.8)
    parser.add_argument("--speaker-max-windows", type=int, default=64)
    parser.add_argument("--speaker-max-speakers", type=int, default=2)
    parser.add_argument("--speaker-min-windows", type=int, default=4)
    parser.add_argument("--speaker-min-windows-per-cluster", type=int, default=2)
    parser.add_argument("--speaker-min-speech-s-per-cluster", type=float, default=2.0)
    parser.add_argument("--speaker-pitch-fmin-hz", type=float, default=70.0)
    parser.add_argument("--speaker-pitch-fmax-hz", type=float, default=400.0)
    parser.add_argument("--speaker-min-rms", type=float, default=0.005)
    parser.add_argument("--speaker-min-autocorrelation", type=float, default=0.35)
    parser.add_argument("--speaker-min-voiced-fraction", type=float, default=0.30)
    parser.add_argument("--speaker-min-pitch-gap-semitones", type=float, default=2.5)
    parser.add_argument("--speaker-max-pitch-spread-ratio", type=float, default=1.5)
    parser.add_argument("--speaker-min-confidence", type=float, default=0.60)
    parser.add_argument("--vad-noise-percentile", type=float, default=VAD_NOISE_PERCENTILE)
    parser.add_argument("--vad-peak-percentile", type=float, default=VAD_PEAK_PERCENTILE)
    parser.add_argument("--vad-min-contrast-db", type=float, default=VAD_MIN_CONTRAST_DB)
    parser.add_argument("--vad-stationary-std-db", type=float, default=VAD_STATIONARY_STD_DB)
    parser.add_argument("--vad-click-max-s", type=float, default=VAD_CLICK_MAX_S)
    parser.add_argument("--vad-click-crest-db", type=float, default=VAD_CLICK_CREST_DB)
    parser.add_argument("--vad-max-flatness", type=float, default=VAD_MAX_FLATNESS)
    parser.add_argument("--max-workers", type=int, default=4, help="Concurrent API calls / languages")
    parser.add_argument("--max-segment-workers", type=int, default=4, help="Concurrent segment workers per language")
    parser.add_argument("--no-llm", action="store_true", help="Use deterministic fallbacks only")
    parser.add_argument(
        "--cleanup-max-tokens", type=int, default=3000,
        help="Max transcript tokens per cleanup LLM call; larger transcripts are batched (default: 3000)",
    )
    parser.add_argument(
        "--qa-mode", choices=("full", "selective", "off"), default="full",
        help="ASR back-transcription policy; full measures CER for every segment (default: full)",
    )
    parser.add_argument("--qa-sample-rate", type=float, default=0.25, help="Fraction of segments for selective ASR QA")
    parser.add_argument("--qa-sampling", choices=("stratified", "random"), default="stratified")
    parser.add_argument("--qa-seed", type=int, default=0, help="Seed for deterministic QA sampling")
    parser.add_argument(
        "--retry-on-qa-failure", action="store_true",
        help="Regenerate a segment after ASR QA failure (off by default to avoid repeating TTS)",
    )
    parser.add_argument(
        "--max-qa-attempts", type=int, default=2,
        help="Maximum QA/render attempts when --retry-on-qa-failure is enabled (default: 2)",
    )
    parser.add_argument("--max-transcribe-attempts", type=int, default=2)
    parser.add_argument("--max-translate-attempts", type=int, default=2)
    parser.add_argument("--max-synth-attempts", type=int, default=2)
    parser.add_argument("--retry-base-delay", type=float, default=0.5)
    parser.add_argument("--retry-max-delay", type=float, default=8.0)
    parser.add_argument("--min-segment-s", type=float, default=1.0)
    parser.add_argument("--max-segment-s", type=float, default=12.0)
    parser.add_argument("--max-text-chars", type=int, default=180)
    parser.add_argument(
        "--comma-split-chars", type=int, default=120,
        help="Split sentences longer than this many characters at commas (default: 120)",
    )
    parser.add_argument(
        "--fit-policy", choices=("stretch", "speedfit-no-overlap", "raw-overlap"),
        default="speedfit-no-overlap",
        help="Audio fitting strategy (default: speedfit-no-overlap)",
    )
    parser.add_argument(
        "--max-speed", type=float, default=1.20,
        help="Maximum TTS speed-up for speedfit-no-overlap; clamped to the 0.85x-1.20x target (default: 1.20)",
    )
    parser.add_argument(
        "--gentle-max-speed", type=float, default=1.12,
        help="Stretch above this triggers English re-condensation instead of a hollow stretch (default: 1.12)",
    )
    parser.add_argument(
        "--stretch-backend", choices=("ffmpeg", "librosa"), default="ffmpeg",
        help="Audio stretcher used by the fit stage (default: ffmpeg atempo)",
    )
    parser.add_argument(
        "--translation-overrides",
        help="YAML/JSON file mapping segment ids or English sentences to reviewed translations",
    )
    parser.add_argument(
        "--translation-context", choices=("segment", "paragraph", "compare"), default="segment",
        help="Translation context: per segment, grouped paragraphs, or both for comparison",
    )
    parser.add_argument(
        "--paragraph-max-segments", type=int, default=4,
        help="Maximum segments per paragraph translation request (default: 4)",
    )
    parser.add_argument(
        "--paragraph-max-chars", type=int, default=900,
        help="Maximum English characters per paragraph translation request (default: 900)",
    )
    parser.add_argument(
        "--pre-translation-condense", action="store_true",
        help="Shorten overlong English segments before Indic-Translate to avoid TTS speed-up",
    )
    parser.add_argument(
        "--condense-words-per-second", type=float, default=2.6,
        help="Speaking-rate estimate used by --pre-translation-condense (default: 2.6)",
    )
    parser.add_argument(
        "--condense-min-words", type=int, default=10,
        help="Do not condense segments shorter than this many English words (default: 10)",
    )
    parser.add_argument("--silence-threshold-s", type=float, default=0.25)
    parser.add_argument("--boundary-padding-s", type=float, default=0.08)
    parser.add_argument("--cache-dir", help="Directory for cached paid API responses")
    parser.add_argument("--work-dir", help="Directory for intermediate audio")
    parser.add_argument("--log-level", default="INFO", help="DEBUG, INFO, WARNING, ERROR")
    parser.add_argument("--keep-intermediate", action="store_true", help="Keep intermediate WAV files")
    parser.add_argument("--force", action="store_true", help="Ignore existing cache entries")
    parser.add_argument("--resume", action="store_true", help="Resume an interrupted job without repeating completed stages")
    parser.add_argument("--job-id", help="Stable job ID used for state and accounting")
    parser.add_argument("--web", action="store_true", help="Launch the web UI instead of running a job")
    parser.add_argument("--host", default="127.0.0.1", help="Web UI host")
    parser.add_argument("--port", type=int, default=8000, help="Web UI port")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.web:
        from .webui import main as web_main

        return web_main(["--host", args.host, "--port", str(args.port)])

    settings = Settings(
        input=args.input,
        langs=args.langs.split(","),
        out=args.out,
        glossary=args.glossary,
        voices=args.voices,
        code_mixed=args.code_mixed,
        style=args.style,
        voice_gender=args.voice_gender,
        speaker_backend=args.speaker_backend,
        speaker_sample_rate=args.speaker_sample_rate,
        speaker_window_s=args.speaker_window_s,
        speaker_window_overlap_s=args.speaker_window_overlap_s,
        speaker_min_window_s=args.speaker_min_window_s,
        speaker_max_windows=args.speaker_max_windows,
        speaker_max_speakers=args.speaker_max_speakers,
        speaker_min_windows=args.speaker_min_windows,
        speaker_min_windows_per_cluster=args.speaker_min_windows_per_cluster,
        speaker_min_speech_s_per_cluster=args.speaker_min_speech_s_per_cluster,
        speaker_pitch_fmin_hz=args.speaker_pitch_fmin_hz,
        speaker_pitch_fmax_hz=args.speaker_pitch_fmax_hz,
        speaker_min_rms=args.speaker_min_rms,
        speaker_min_autocorrelation=args.speaker_min_autocorrelation,
        speaker_min_voiced_fraction=args.speaker_min_voiced_fraction,
        speaker_min_pitch_gap_semitones=args.speaker_min_pitch_gap_semitones,
        speaker_max_pitch_spread_ratio=args.speaker_max_pitch_spread_ratio,
        speaker_min_confidence=args.speaker_min_confidence,
        vad_noise_percentile=args.vad_noise_percentile,
        vad_peak_percentile=args.vad_peak_percentile,
        vad_min_contrast_db=args.vad_min_contrast_db,
        vad_stationary_std_db=args.vad_stationary_std_db,
        vad_click_max_s=args.vad_click_max_s,
        vad_click_crest_db=args.vad_click_crest_db,
        vad_max_flatness=args.vad_max_flatness,
        max_workers=args.max_workers,
        max_segment_workers=args.max_segment_workers,
        qa_mode=args.qa_mode,
        qa_sample_rate=args.qa_sample_rate,
        qa_sampling=args.qa_sampling,
        qa_seed=args.qa_seed,
        retry_on_qa_failure=args.retry_on_qa_failure,
        max_qa_attempts=args.max_qa_attempts,
        max_transcribe_attempts=args.max_transcribe_attempts,
        max_translate_attempts=args.max_translate_attempts,
        max_synth_attempts=args.max_synth_attempts,
        retry_base_delay_s=args.retry_base_delay,
        retry_max_delay_s=args.retry_max_delay,
        min_segment_s=args.min_segment_s,
        max_segment_s=args.max_segment_s,
        max_text_chars=args.max_text_chars,
        comma_split_chars=args.comma_split_chars,
        segment_silence_threshold_s=args.silence_threshold_s,
        boundary_padding_s=args.boundary_padding_s,
        cache_dir=args.cache_dir,
        work_dir=args.work_dir,
        use_llm=not args.no_llm,
        cleanup_max_tokens=args.cleanup_max_tokens,
        fit_policy=args.fit_policy,
        max_speed=args.max_speed,
        gentle_max_speed=args.gentle_max_speed,
        stretch_backend=args.stretch_backend,
        translation_overrides=args.translation_overrides,
        translation_context=args.translation_context,
        paragraph_max_segments=args.paragraph_max_segments,
        paragraph_max_chars=args.paragraph_max_chars,
        pre_translation_condense=args.pre_translation_condense,
        condense_words_per_second=args.condense_words_per_second,
        condense_min_words=args.condense_min_words,
        log_level=args.log_level,
        keep_intermediate=args.keep_intermediate,
        force=args.force,
        resume=args.resume,
        job_id=args.job_id or "",
    )
    result = run_pipeline(settings)
    summary = {
        "status": result["run"]["status"],
        "elapsed_s": result["run"].get("elapsed_s"),
        "cost_inr": result.get("cost", {}).get("total_inr"),
        "languages": {lang: payload.get("status") for lang, payload in result["languages"].items()},
        "report": str(settings.out / "report.json"),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if result["run"]["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
