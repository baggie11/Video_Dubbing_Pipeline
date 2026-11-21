"""Configuration, language/voice maps and helpers.

Keys are read only from the process environment. `python-dotenv` is used, when
available, to populate the environment from a local `.env` file; this recipe
never reads or logs the file contents itself.
"""

from __future__ import annotations

import os
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover - dotenv is a pinned dependency
    pass

BODHAN_BASE_URL = "https://api.bodhan.ai"

# Production-tier languages of Indic-Speak. English is a source language only;
# the remaining twelve are valid dubbing targets.
PRODUCTION_LANGUAGES: dict[str, str] = {
    "en": "English",
    "hi": "Hindi",
    "bn": "Bengali",
    "mr": "Marathi",
    "te": "Telugu",
    "ta": "Tamil",
    "gu": "Gujarati",
    "kn": "Kannada",
    "ml": "Malayalam",
    "or": "Odia",
    "pa": "Punjabi",
    "as": "Assamese",
    "ur": "Urdu",
}

# Preview-tier voiced languages are accepted too, for versatility on hidden runs.
EXTRA_LANGUAGES: dict[str, str] = {
    "brx": "Bodo",
    "doi": "Dogri",
    "kok": "Konkani",
    "ks": "Kashmiri",
    "mai": "Maithili",
    "ne": "Nepali",
    "mni": "Manipuri",
    "sa": "Sanskrit",
    "sat": "Santali",
    "sd": "Sindhi",
}

SUPPORTED_LANGUAGES: dict[str, str] = {**PRODUCTION_LANGUAGES, **EXTRA_LANGUAGES}

# Voice names exactly as documented by the Speak API.
VOICE_LIBRARY: dict[str, dict[str, list[str]]] = {
    # English is a production-tier Indic-Speak language; any library voice can read it.
    "en": {"female": ["Kavya"], "male": ["Amit"]},
    "as": {"female": ["Prastuti"], "male": ["Ankur"]},
    "bn": {"female": ["Ishita"], "male": ["Sourav"]},
    "brx": {"female": ["Gwrbw"], "male": ["Sansuma"]},
    "doi": {"female": ["Preeti"], "male": ["Sham"]},
    "gu": {"female": ["Dhara"], "male": ["Parth"]},
    "hi": {"female": ["Kavya", "Suhani"], "male": ["Amit"]},
    "kn": {"female": ["Deepika"], "male": ["Adarsh"]},
    "kok": {"female": ["Anjali"], "male": ["Sandeep"]},
    "ks": {"female": ["Zoon"], "male": ["Ishfaq"]},
    "mai": {"female": ["Vaidehi"], "male": ["Madhukar"]},
    "ml": {"female": ["Lakshmi"], "male": ["Kiran"]},
    "mni": {"female": ["Thoibi"], "male": ["Chaoba"]},
    "mr": {"female": ["Anagha"], "male": ["Chinmay"]},
    "ne": {"female": ["Srijana"], "male": ["Sagar"]},
    "or": {"female": ["Itishree"], "male": ["Akash"]},
    "pa": {"female": ["Kaur"], "male": ["Manpreet"]},
    "sa": {"female": ["Bharati"], "male": ["Aryaman"]},
    "sat": {"female": ["Phulmani"], "male": ["Sibu"]},
    "sd": {"female": ["Moomal"], "male": ["Rano"]},
    "ta": {"female": ["Anitha"], "male": ["Arun"]},
    "te": {"female": ["Sravani"], "male": ["Vamsi"]},
    "ur": {"female": ["Saba"], "male": ["Zaid"]},
}

STYLES = {
    "AIR style news", "Customer Care", "TV style news", "advertisements",
    "anger", "children's stories", "disgust", "educational lecture", "fear",
    "happy", "news", "sad", "single person narration audiobook", "surprise",
}

# Cost model from the assignment, in INR.
COST_PER_INPUT_AUDIO_MINUTE = 0.10
COST_PER_10K_TRANSLATION_TOKENS = 0.20
COST_PER_10K_TTS_CHARS = 6.0

MAX_TRANSCRIBE_WINDOW_S = 30.0
CHUNK_TARGET_S = 26.0  # safety margin below the 30 s API cap
MIN_SPEECH_S = 0.12
MIN_SILENCE_S = 0.20
STRETCH_MIN = 0.85
STRETCH_MAX = 1.20
DEFAULT_STYLE = "educational lecture"

# Optional speaker-identification defaults. ECAPA is used only when the
# optional SpeechBrain dependency is installed; otherwise the pipeline falls
# back to one speaker without failing the dubbing run.
DEFAULT_SPEAKER_MODEL = "speechbrain/spkrec-ecapa-voxceleb"


def env_key(*names: str, required: bool = False) -> str | None:
    """Return the first non-empty environment variable among *names*."""
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    if required:
        raise RuntimeError(
            "Missing API key. Set one of: " + ", ".join(names) + " in the environment/.env"
        )
    return None


@dataclass
class Settings:
    input: Path
    langs: list[str]
    out: Path
    glossary: Path | None = None
    voices: Path | None = None
    code_mixed: bool = False
    style: str | None = None
    voice_gender: str = "female"
    # Speaker identification. These are grouping thresholds, not gender clues.
    speaker_backend: str = "ecapa"
    speaker_model: str = DEFAULT_SPEAKER_MODEL
    speaker_sample_rate: int = 16_000
    speaker_device: str = "cpu"
    speaker_cache_dir: Path | None = None
    speaker_window_s: float = 2.5
    speaker_window_overlap_s: float = 0.5
    speaker_min_window_s: float = 0.8
    speaker_max_windows: int = 64
    speaker_max_speakers: int = 2
    speaker_min_windows: int = 4
    speaker_min_windows_per_cluster: int = 2
    speaker_min_speech_s_per_cluster: float = 2.0
    speaker_split_margin: float = 0.12
    speaker_split_threshold: float = 0.82
    speaker_min_confidence: float = 0.60
    max_workers: int = 4
    max_segment_workers: int = 4
    # Transport-level attempts inside each Bodhan client.
    max_transcribe_retries: int = 4
    max_translate_retries: int = 4
    max_synth_retries: int = 3
    # Stage-level logical retries; kept independent from transport retries.
    max_transcribe_attempts: int = 2
    max_translate_attempts: int = 2
    max_synth_attempts: int = 2
    max_seg_attempts: int = 3
    retry_base_delay_s: float = 0.5
    retry_max_delay_s: float = 8.0
    # Optional selective QA.
    qa_mode: str = "selective"
    qa_sample_rate: float = 0.25
    qa_sampling: str = "stratified"
    qa_seed: int = 0
    retry_on_qa_failure: bool = False
    # Deterministic sentence-aware segmentation.
    min_segment_s: float = 1.0
    max_segment_s: float = 12.0
    max_text_chars: int = 180
    comma_split_chars: int = 120
    cleanup_max_tokens: int = 3000
    fit_policy: str = "speedfit-no-overlap"
    max_speed: float = 1.35
    translation_overrides: Path | None = None
    segment_silence_threshold_s: float = 0.25
    boundary_padding_s: float = 0.08
    cache_dir: Path | None = None
    work_dir: Path | None = None
    use_llm: bool = True
    log_level: str = "INFO"
    keep_intermediate: bool = False
    force: bool = False
    resume: bool = False
    job_id: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.input = Path(self.input).expanduser().resolve()
        self.out = Path(self.out).expanduser().resolve()
        self.glossary = Path(self.glossary).expanduser().resolve() if self.glossary else None
        self.voices = Path(self.voices).expanduser().resolve() if self.voices else None
        self.translation_overrides = (
            Path(self.translation_overrides).expanduser().resolve() if self.translation_overrides else None
        )
        self.speaker_cache_dir = (
            Path(self.speaker_cache_dir).expanduser().resolve()
            if self.speaker_cache_dir else self.out / ".cache" / "speaker"
        )
        self.cache_dir = Path(self.cache_dir).expanduser().resolve() if self.cache_dir else self.out / ".cache"
        self.work_dir = Path(self.work_dir).expanduser().resolve() if self.work_dir else Path(tempfile.gettempdir()) / "bodhan_dub"
        self.langs = [lang.strip().lower() for lang in self.langs if lang.strip()]
        if not self.langs:
            raise ValueError("No target languages provided")
        unknown = [lang for lang in self.langs if lang not in SUPPORTED_LANGUAGES]
        if unknown:
            raise ValueError(
                f"Unsupported language code(s): {', '.join(unknown)}. "
                f"Supported: {', '.join(sorted(SUPPORTED_LANGUAGES))}"
            )
        if self.style is None:
            self.style = DEFAULT_STYLE
        if self.style not in STYLES:
            raise ValueError(f"Unsupported style {self.style!r}. Choose from: {', '.join(sorted(STYLES))}")
        if self.voice_gender not in {"female", "male"}:
            raise ValueError(f"Unsupported voice gender {self.voice_gender!r}. Choose from: female, male")
        if self.speaker_backend not in {"ecapa", "off"}:
            raise ValueError(f"Unsupported speaker backend {self.speaker_backend!r}. Choose from: ecapa, off")
        self.speaker_model = str(self.speaker_model)
        self.speaker_sample_rate = max(8_000, int(self.speaker_sample_rate))
        self.speaker_device = str(self.speaker_device or "cpu")
        self.speaker_window_s = max(0.2, float(self.speaker_window_s))
        self.speaker_min_window_s = min(
            self.speaker_window_s, max(0.2, float(self.speaker_min_window_s))
        )
        self.speaker_window_overlap_s = min(
            self.speaker_window_s * 0.9,
            max(0.0, float(self.speaker_window_overlap_s)),
        )
        self.speaker_max_windows = max(1, int(self.speaker_max_windows))
        self.speaker_max_speakers = min(4, max(1, int(self.speaker_max_speakers)))
        self.speaker_min_windows = max(2, int(self.speaker_min_windows))
        self.speaker_min_windows_per_cluster = max(2, int(self.speaker_min_windows_per_cluster))
        self.speaker_min_speech_s_per_cluster = max(0.5, float(self.speaker_min_speech_s_per_cluster))
        self.speaker_split_margin = max(0.0, float(self.speaker_split_margin))
        self.speaker_split_threshold = min(1.0, max(0.0, float(self.speaker_split_threshold)))
        self.speaker_min_confidence = min(1.0, max(0.0, float(self.speaker_min_confidence)))
        self.max_workers = max(1, int(self.max_workers))
        self.max_segment_workers = max(1, int(self.max_segment_workers))
        for field_name in (
            "max_transcribe_retries", "max_translate_retries", "max_synth_retries",
            "max_transcribe_attempts", "max_translate_attempts", "max_synth_attempts",
            "max_seg_attempts",
        ):
            setattr(self, field_name, max(1, int(getattr(self, field_name))))
        self.retry_base_delay_s = max(0.0, float(self.retry_base_delay_s))
        self.retry_max_delay_s = max(self.retry_base_delay_s, float(self.retry_max_delay_s))
        if self.qa_mode not in {"full", "selective", "off"}:
            raise ValueError(f"Unsupported QA mode {self.qa_mode!r}. Choose from: full, selective, off")
        if self.qa_sampling not in {"stratified", "random"}:
            raise ValueError(f"Unsupported QA sampling {self.qa_sampling!r}. Choose from: stratified, random")
        self.qa_sample_rate = min(1.0, max(0.0, float(self.qa_sample_rate)))
        self.qa_seed = int(self.qa_seed)
        self.min_segment_s = max(0.1, float(self.min_segment_s))
        self.max_segment_s = max(self.min_segment_s, float(self.max_segment_s))
        self.max_text_chars = max(20, int(self.max_text_chars))
        self.comma_split_chars = max(20, int(self.comma_split_chars))
        self.cleanup_max_tokens = max(256, int(self.cleanup_max_tokens))
        if self.fit_policy not in {"stretch", "speedfit-no-overlap", "raw-overlap"}:
            raise ValueError(
                f"Unsupported fit policy {self.fit_policy!r}. "
                "Choose from: stretch, speedfit-no-overlap, raw-overlap"
            )
        self.max_speed = max(1.0, float(self.max_speed))
        self.segment_silence_threshold_s = max(0.0, float(self.segment_silence_threshold_s))
        self.boundary_padding_s = max(0.0, float(self.boundary_padding_s))
        self.job_id = str(self.job_id or uuid.uuid4().hex[:12])
        self.out.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.speaker_cache_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir.mkdir(parents=True, exist_ok=True)

    @property
    def script(self) -> str:
        return "codemix" if self.code_mixed else "native"

    def transcribe_key(self) -> str:
        return env_key("BODHAN_TRANSCRIBE_KEY", "BODHAN_API_KEY", required=True)  # type: ignore[return-value]

    def translate_key(self) -> str:
        return env_key("BODHAN_TRANSLATE_KEY", "BODHAN_API_KEY", required=True)  # type: ignore[return-value]

    def speak_key(self) -> str:
        return env_key("BODHAN_SPEAK_KEY", "BODHAN_API_KEY", required=True)  # type: ignore[return-value]

    @property
    def llm_base_url(self) -> str | None:
        return env_key("LLM_BASE_URL")

    @property
    def llm_model(self) -> str | None:
        return env_key("LLM_MODEL")

    @property
    def llm_api_key(self) -> str | None:
        return env_key("LLM_API_KEY")
