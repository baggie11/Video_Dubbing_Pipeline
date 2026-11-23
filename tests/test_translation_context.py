import json
from pathlib import Path
from types import SimpleNamespace

from bodhan_dub import pipeline
from bodhan_dub.config import Settings
from bodhan_dub.translation_context import (
    build_paragraph_batches,
    parse_paragraph_translation,
    split_tokens,
)
from conftest import RecordingClients, make_test_video

from bodhan_dub.translation_context import MARKER_RE


def _settings(tmp_path: Path, **kwargs) -> Settings:
    defaults = dict(
        input=make_test_video(tmp_path / "input.mp4"),
        langs=["hi"],
        out=tmp_path / "out",
        use_llm=False,
        max_workers=1,
        max_segment_workers=1,
        qa_mode="off",
        retry_base_delay_s=0.0,
        retry_max_delay_s=0.0,
    )
    defaults.update(kwargs)
    return Settings(**defaults)


def _run(tmp_path, monkeypatch, clients, settings):
    for key in ("BODHAN_TRANSCRIBE_KEY", "BODHAN_TRANSLATE_KEY", "BODHAN_SPEAK_KEY"):
        monkeypatch.setenv(key, "test-key")

    def factory(s, logger, ledger):
        clients.settings = s
        clients.logger = logger
        clients.ledger = ledger
        return clients

    monkeypatch.setattr(pipeline, "Clients", factory)
    return pipeline.run_pipeline(settings)


def _marker_aware_client(clients: RecordingClients, *, paragraph_prefix: str, baseline_text: str) -> None:
    def translate(text, target_language, *, script, segment_id="", max_output_tokens=None):
        clients.translate_calls += 1
        clients.stats.translated_tokens += 10
        if MARKER_RE.search(text):
            translated = MARKER_RE.sub(
                lambda match: (
                    f"[{match.group('id')}] {paragraph_prefix} "
                    f"{match.group('text').strip()} [/{match.group('id')}]"
                ),
                text,
            )
        else:
            translated = baseline_text
        return {"translation": translated, "truncated": False, "usage": {"completion_tokens": 10}}

    clients._translate = translate


def test_build_paragraph_batches_respects_limits_and_normalizes_numbers():
    segments = [
        SimpleNamespace(id=f"c001_s{index:02d}", text=f"It was one twenty degrees on day {index}.")
        for index in range(1, 6)
    ]
    batches = build_paragraph_batches(segments, max_segments=2, max_chars=900)

    assert [batch.segment_ids for batch in batches] == [
        ("c001_s01", "c001_s02"),
        ("c001_s03", "c001_s04"),
        ("c001_s05",),
    ]
    assert "[c001_s01] It was 120 degrees on day 1. [/c001_s01]" in batches[0].text


def test_parse_paragraph_translation_maps_markers_and_ignores_noise():
    text = (
        "```\n"
        "Outside text.\n"
        "[c001_s01] पहला वाक्य [/c001_s01] stray [c001_s01]\n"
        "[c001_s02] दूसरा वाक्य [/c001_s02]\n"
        "[c999_s99] अज्ञात [/c999_s99]\n"
        "```"
    )
    parsed = parse_paragraph_translation(text, ["c001_s01", "c001_s02"])

    assert parsed == {
        "c001_s01": "पहला वाक्य",
        "c001_s02": "दूसरा वाक्य",
    }


def test_split_tokens_is_deterministic():
    assert split_tokens(7, 3) == {0: 3, 1: 2, 2: 2}
    assert split_tokens(2, 1) == {0: 2}
    assert split_tokens(0, 2) == {0: 0, 1: 0}


def test_paragraph_mode_reuses_one_translation_call_for_two_segments(tmp_path, monkeypatch):
    source = "First complete sentence here. Second complete sentence here."
    clients = RecordingClients(source_text=source)
    _marker_aware_client(clients, paragraph_prefix="पैराग्राफ", baseline_text="मूल अनुवाद")
    result = _run(
        tmp_path, monkeypatch, clients,
        _settings(tmp_path, translation_context="paragraph"),
    )

    assert result["run"]["status"] == "ok", result["run"]
    hi = result["languages"]["hi"]
    assert hi["total_segments"] == 2
    assert clients.translate_calls == 1
    assert all(record["translation_source"] == "paragraph" for record in hi["segments"])
    assert all("पैराग्राफ" in record["translation"] for record in hi["segments"])

    context_file = tmp_path / "out" / "hi" / "translation_context.hi.json"
    context = json.loads(context_file.read_text(encoding="utf-8"))
    assert context["diagnostics"]["paragraph_calls"] == 1
    assert context["diagnostics"]["paragraph_translations"] == 2
    assert context["diagnostics"]["fallback_calls"] == 0
    assert context["diagnostics"]["unallocated_paragraph_tokens"] == 0


def test_paragraph_mode_falls_back_per_segment_when_markers_are_lost(tmp_path, monkeypatch):
    source = "First complete sentence here. Second complete sentence here."
    clients = RecordingClients(source_text=source)
    result = _run(
        tmp_path, monkeypatch, clients,
        _settings(tmp_path, translation_context="paragraph"),
    )

    assert result["run"]["status"] == "ok", result["run"]
    hi = result["languages"]["hi"]
    assert hi["total_segments"] == 2
    assert clients.translate_calls == 3  # one paragraph attempt + two fallbacks
    assert all(record["translation_source"] == "paragraph_fallback" for record in hi["segments"])
    assert all(record["translation"] == "नमस्ते शिक्षक" for record in hi["segments"])

    context = json.loads(
        (tmp_path / "out" / "hi" / "translation_context.hi.json").read_text(encoding="utf-8")
    )
    assert context["diagnostics"]["fallback_calls"] == 2
    assert context["diagnostics"]["unallocated_paragraph_tokens"] == 10


def test_compare_mode_writes_both_translations_for_review(tmp_path, monkeypatch):
    source = "First complete sentence here. Second complete sentence here."
    clients = RecordingClients(source_text=source)
    _marker_aware_client(clients, paragraph_prefix="पैराग्राफ", baseline_text="मूल अनुवाद")
    result = _run(
        tmp_path, monkeypatch, clients,
        _settings(tmp_path, translation_context="compare"),
    )

    assert result["run"]["status"] == "ok", result["run"]
    hi = result["languages"]["hi"]
    assert hi["translation_context"] == "compare"
    assert hi["translation_comparison_file"] == "hi/translation_context_comparison.hi.json"
    assert clients.translate_calls == 3  # one paragraph + two baseline calls
    assert all(record["translation_source"] == "paragraph" for record in hi["segments"])

    comparison = json.loads(
        (tmp_path / "out" / "hi" / "translation_context_comparison.hi.json").read_text(encoding="utf-8")
    )
    assert comparison["summary"]["segments"] == 2
    assert comparison["summary"]["changed"] == 2
    assert all(entry["changed"] for entry in comparison["entries"])
    assert all("पैराग्राफ" in entry["paragraph_translation"] for entry in comparison["entries"])
    assert all(entry["segment_translation"] == "मूल अनुवाद" for entry in comparison["entries"])
