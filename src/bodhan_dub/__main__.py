"""CLI entry point: python -m bodhan_dub ..."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from .config import Settings, SUPPORTED_LANGUAGES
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
    parser.add_argument("--max-workers", type=int, default=4, help="Concurrent API calls / languages")
    parser.add_argument("--no-llm", action="store_true", help="Use deterministic fallbacks only")
    parser.add_argument("--cache-dir", help="Directory for cached paid API responses")
    parser.add_argument("--work-dir", help="Directory for intermediate audio")
    parser.add_argument("--log-level", default="INFO", help="DEBUG, INFO, WARNING, ERROR")
    parser.add_argument("--keep-intermediate", action="store_true", help="Keep intermediate WAV files")
    parser.add_argument("--force", action="store_true", help="Ignore existing cache entries")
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
        max_workers=args.max_workers,
        cache_dir=args.cache_dir,
        work_dir=args.work_dir,
        use_llm=not args.no_llm,
        log_level=args.log_level,
        keep_intermediate=args.keep_intermediate,
        force=args.force,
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
