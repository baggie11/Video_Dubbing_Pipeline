import logging
import re
from pathlib import Path
from types import SimpleNamespace

from bodhan_dub.config import Settings
from bodhan_dub.state import JobState
from bodhan_dub.translation import (
    WindowTranslator,
    build_translation_windows,
    parse_window_translation,
    split_tokens,
)


class FakeTranslate:
    def __init__(self, function):
        self.function = function
        self.calls = []

    def translate(self, text, lang, *, script, segment_id="", max_output_tokens=None):
        self.calls.append({"text": text, "segment_id": segment_id})
        return self.function(text, lang, segment_id)


class FakeClients:
    def __init__(self, function):
        self.translate = FakeTranslate(function)


def _settings(tmp_path: Path, **kwargs) -> Settings:
    return Settings(
        input=tmp_path / "input.mp4", langs=["hi"], out=tmp_path / "out",
        use_llm=False, retry_base_delay_s=0.0, retry_max_delay_s=0.0,
        **kwargs,
    )


def _state(settings: Settings, ids: list[str]) -> JobState:
    return JobState(settings.out, settings.job_id, ["hi"], ids)


def _segments(*pairs):
    return [SimpleNamespace(id=segment_id, text=text) for segment_id, text in pairs]


MARKER = re.compile(r"\[(?P<id>[A-Za-z0-9_]+)\]\s*(?P<text>.*?)\s*\[/(?P=id)\]", re.DOTALL)


def _marker_preserving(text, lang, segment_id):
    if "[c001_s01]" not in text:
        return {"translation": "लक्ष्य", "truncated": False, "usage": {"completion_tokens": 4}}
    translated = MARKER.sub(
        lambda match: f"[{match.group('id')}] लक्ष्य {match.group('id')} [/{match.group('id')}]",
        text,
    )
    return {"translation": translated, "truncated": False, "usage": {"completion_tokens": 12}}


def test_windows_are_non_overlapping_and_bounded():
    segments = _segments(
        ("c001_s01", "First sentence."),
        ("c001_s02", "Second sentence."),
        ("c001_s03", "Third sentence."),
    )
    windows = build_translation_windows(segments, max_segments=2, max_chars=1000)
    assert [window.segment_ids for window in windows] == [
        ("c001_s01", "c001_s02"), ("c001_s03",),
    ]
    assert "[c001_s01] First sentence. [/c001_s01]" in windows[0].text


def test_parse_window_translation_uses_stable_ids_only():
    parsed = parse_window_translation(
        "[c001_s01] पहला [ /c001_s01 ]\n[c999] stray [/c999]\n[c001_s02] दूसरा [/c001_s02]",
        ["c001_s01", "c001_s02"],
    )
    assert parsed == {"c001_s01": "पहला", "c001_s02": "दूसरा"}


def test_split_tokens_is_deterministic():
    assert split_tokens(10, 3) == {0: 4, 1: 3, 2: 3}
    assert split_tokens(0, 2) == {0: 0, 1: 0}


def test_window_translation_uses_one_call_and_allocates_tokens(tmp_path):
    settings = _settings(tmp_path)
    segments = _segments(("c001_s01", "First sentence."), ("c001_s02", "Second sentence."))
    clients = FakeClients(_marker_preserving)
    plan = WindowTranslator(
        clients, settings, None, logging.getLogger("test"),
    ).prepare(segments, "hi", _state(settings, ["c001_s01", "c001_s02"]))

    assert len(clients.translate.calls) == 1
    assert set(plan.primary) == {"c001_s01", "c001_s02"}
    assert all(item.source == "window" for item in plan.primary.values())
    assert plan.diagnostics["window_calls"] == 1
    assert plan.diagnostics["window_translations"] == 2
    assert plan.diagnostics["fallback_calls"] == 0


def test_lost_markers_fall_back_per_segment(tmp_path):
    settings = _settings(tmp_path)
    segments = _segments(("c001_s01", "First sentence."), ("c001_s02", "Second sentence."))
    clients = FakeClients(
        lambda text, lang, segment_id: {
            "translation": "लक्ष्य", "truncated": False,
            "usage": {"completion_tokens": 4},
        }
    )
    plan = WindowTranslator(
        clients, settings, None, logging.getLogger("test"),
    ).prepare(segments, "hi", _state(settings, ["c001_s01", "c001_s02"]))

    assert all(item.source == "window_fallback" for item in plan.primary.values())
    assert plan.diagnostics["fallback_calls"] == 2
    assert plan.diagnostics["window_translations"] == 0


def test_single_segment_window_does_not_need_markers(tmp_path):
    settings = _settings(tmp_path)
    segments = _segments(("c001_s01", "First sentence."))
    clients = FakeClients(_marker_preserving)
    plan = WindowTranslator(
        clients, settings, None, logging.getLogger("test"),
    ).prepare(segments, "hi", _state(settings, ["c001_s01"]))

    assert clients.translate.calls[0]["text"] == "First sentence."
    assert plan.primary["c001_s01"].source == "window"


def test_invalid_window_and_fallback_are_not_used(tmp_path):
    settings = _settings(tmp_path)
    segments = _segments(("c001_s01", "First sentence."))
    clients = FakeClients(
        lambda text, lang, segment_id: {
            "translation": "একটি বাক্য।", "truncated": False,
            "usage": {"completion_tokens": 4},
        }
    )
    plan = WindowTranslator(
        clients, settings, None, logging.getLogger("test"),
    ).prepare(segments, "hi", _state(settings, ["c001_s01"]))
    assert plan.primary == {}
    assert plan.diagnostics["window_failures"]
