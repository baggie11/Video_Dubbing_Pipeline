import json
import re
from pathlib import Path

from bodhan_dub import pipeline
from bodhan_dub.config import Settings
from bodhan_dub.speaker import SpeakerDetection
from conftest import RecordingClients, make_test_video, wav_bytes


def _settings(tmp_path: Path, **kwargs) -> Settings:
    defaults = dict(
        input=make_test_video(tmp_path / "input.mp4"),
        langs=["hi"],
        out=tmp_path / "out",
        use_llm=False,
        max_workers=1,
        max_segment_workers=1,
        qa_mode="full",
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


def test_translation_retry_does_not_trigger_tts_retry(tmp_path, monkeypatch):
    clients = RecordingClients(translate_failures=1)
    result = _run(tmp_path, monkeypatch, clients, _settings(tmp_path))
    assert result["run"]["status"] == "ok", result["run"]
    assert clients.translate_calls == 2
    assert clients.speak_calls == 1
    record = result["languages"]["hi"]["segments"][0]
    assert record["status"] == "ok"


def test_tts_retry_does_not_repeat_translation(tmp_path, monkeypatch):
    clients = RecordingClients(speak_failures=1)
    result = _run(tmp_path, monkeypatch, clients, _settings(tmp_path))
    assert result["run"]["status"] == "ok", result["run"]
    assert clients.translate_calls == 1
    assert clients.speak_calls == 2


def test_qa_failure_does_not_repeat_translation_or_tts(tmp_path, monkeypatch):
    clients = RecordingClients(
        translation="नमस्ते शिक्षक", back_transcript="Samachar alag shabdon ka",
    )
    result = _run(tmp_path, monkeypatch, clients, _settings(tmp_path, qa_mode="full"))
    assert result["run"]["status"] == "ok", result["run"]
    assert clients.translate_calls == 1
    assert clients.speak_calls == 1
    assert clients.qa_calls == 1
    lang = result["languages"]["hi"]
    record = lang["segments"][0]
    assert record["qa_status"] == "failed"
    assert record["status"] == "ok_qa_flagged"
    assert lang["cer_measured_segments"] == 1
    assert lang["per_segment_cer"]
    assert result["quality_targets"]["content_fidelity"]["cer_measured_segments"] == 1


def test_qa_failure_opt_in_regenerates_without_repeating_translation(tmp_path, monkeypatch):
    clients = RecordingClients(
        translation="नमस्ते शिक्षक", back_transcript="Samachar alag shabdon ka",
    )

    def fake_transcribe(wav_path, language, *, segment_id="", qa=False):
        if qa:
            clients.qa_calls += 1
            return clients.back_transcript if clients.qa_calls == 1 else clients.translation
        clients.source_calls += 1
        return clients.source_text

    clients._transcribe = fake_transcribe
    result = _run(
        tmp_path, monkeypatch, clients,
        _settings(tmp_path, qa_mode="full", retry_on_qa_failure=True),
    )
    assert result["run"]["status"] == "ok", result["run"]
    assert clients.translate_calls == 1
    assert clients.speak_calls == 2
    assert clients.qa_calls == 2

    record = result["languages"]["hi"]["segments"][0]
    assert record["qa_status"] == "passed"
    assert record["status"] == "ok"
    assert record["qa_attempts"] == 2
    assert record["retries_by_stage"]["qa"] == 1
    assert record["retries_by_stage"]["tts"] == 1
    assert record["translation"] == clients.translation


def test_multi_language_shares_source_transcription(tmp_path, monkeypatch):
    clients = RecordingClients()
    result = _run(
        tmp_path, monkeypatch, clients,
        _settings(tmp_path, langs=["hi", "ta"]),
    )
    assert result["run"]["status"] == "ok", result["run"]
    assert clients.source_calls == 1
    assert clients.translate_calls == 2
    assert clients.speak_calls == 2
    assert set(result["languages"]) == {"hi", "ta"}


def test_concurrent_segments_keep_original_order(tmp_path, monkeypatch):
    source = "First complete sentence here. Second complete sentence here. Third complete sentence here."
    clients = RecordingClients(source_text=source)
    result = _run(
        tmp_path, monkeypatch, clients,
        _settings(tmp_path, max_segment_workers=3, qa_mode="full"),
    )
    assert result["run"]["status"] == "ok", result["run"]
    hi = result["languages"]["hi"]
    assert hi["total_segments"] == 3
    assert [record["id"] for record in hi["segments"]] == [
        "c001_s01", "c001_s02", "c001_s03",
    ]
    assert all(record["status"] == "ok" for record in hi["segments"])
    assert clients.speak_calls == 3


def test_cleaned_transcript_is_written_separately_and_used_for_dubbing(tmp_path, monkeypatch):
    class PunctuatingLLM:
        enabled = True

        def ask_json(self, system, user, fallback, *, stage="", segment_id=""):
            if stage == "rewrite":
                pattern = re.compile(r"\[(c\d+_s\d+)\]\s*(.*?)\s*\[/\1\]", flags=re.DOTALL)
                return {"text": pattern.sub(
                    lambda m: f"[{m.group(1)}] {m.group(2).replace('Um, ', '').strip().capitalize()}. [/{m.group(1)}]",
                    user,
                )}
            return fallback

    clients = RecordingClients(source_text="Um, four plus five equals nine")
    clients.llm = PunctuatingLLM()
    result = _run(tmp_path, monkeypatch, clients, _settings(tmp_path, use_llm=True))
    assert result["run"]["status"] == "ok", result["run"]

    out = tmp_path / "out"
    raw = json.loads((out / "transcript.en.json").read_text(encoding="utf-8"))
    cleaned = json.loads((out / "transcript.en.cleaned.json").read_text(encoding="utf-8"))
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))

    assert [(s["id"], s["start"], s["end"]) for s in raw["segments"]] == [
        (s["id"], s["start"], s["end"]) for s in cleaned["segments"]
    ]
    assert "um" in raw["segments"][0]["text"].lower()
    assert "um" not in cleaned["segments"][0]["text"].lower()
    assert cleaned["segments"][0]["text"].endswith(".")
    assert report["transcript_cleanup"]["strategy"] == "batched_segment_rewrite"
    assert report["transcript_cleanup"]["changed"] == 1
    assert report["transcript_cleanup"]["fallbacks"] == 0

    record = result["languages"]["hi"]["segments"][0]
    assert record["source_text"] == cleaned["segments"][0]["text"]
    assert "um" in record["raw_source_text"].lower()


def test_default_fit_is_no_overlap_and_records_fit_action(tmp_path, monkeypatch):
    clients = RecordingClients()
    result = _run(tmp_path, monkeypatch, clients, _settings(tmp_path))
    assert result["run"]["status"] == "ok", result["run"]
    hi = result["languages"]["hi"]
    assert hi["overlaps"] == 0
    assert all(
        record["fit_action"] in {"pad", "speed_up", "bounded_speed_up"}
        for record in hi["segments"]
    )
    assert hi["hollow_risk_segments"] == 0
    assert all(record["status"] == "ok" for record in hi["segments"])


def test_speedfit_blocks_clip_over_max_speed(tmp_path, monkeypatch):
    clients = RecordingClients()

    def long_speak(*args, **kwargs):
        clients.speak_calls += 1
        return wav_bytes(6.0)

    clients._speak = long_speak
    result = _run(tmp_path, monkeypatch, clients, _settings(tmp_path, max_speed=1.2))
    assert result["run"]["status"] == "failed", result["run"]
    assert result["quality_gates"]["coverage"]["status"] == "fail"
    hi = result["languages"]["hi"]
    assert hi["skipped_segments"] == 1
    assert "speed_limit_exceeded" in hi["segments"][0]["error"]
    # This fixture is entirely numeric ("four plus five equals nine"), so no
    # safe shorter English exists: dropping a number would change the content.
    # The clip is skipped after one render, and the already-paid translation is
    # still kept for review/subtitles.
    record = hi["segments"][0]
    assert clients.speak_calls == 1
    assert record["english_versions_tried"] == 1
    assert hi["segments"][0]["translation"] == clients.translation
    assert hi["segments"][0]["translation_status"] == "ok"
    assert hi["missing_translations"] == 0
    assert hi["skipped_with_translation"] == 1


def test_speedfit_recovers_over_budget_clip_by_condensing_english(tmp_path, monkeypatch):
    clients = RecordingClients(source_text="Blah, it's super salty.")

    def translating(text, target_language, *, script, segment_id="", max_output_tokens=None):
        clients.translate_calls += 1
        short = "Very salty" in text
        return {
            "translation": "नमक" if short else "नमस्ते शिक्षक",
            "truncated": False, "usage": {"completion_tokens": 10},
        }

    def shrinking_speak(text, *args, **kwargs):
        clients.speak_calls += 1
        return wav_bytes(6.0 if len(text) > 8 else 0.6)

    clients._translate = translating
    clients._speak = shrinking_speak
    clients.llm = type("ShorteningLLM", (), {
        "enabled": True,
        "ask_json": lambda self, system, user, fallback, **kwargs: (
            {"text": "Very salty."} if kwargs.get("stage") == "condense" else fallback
        ),
    })()

    result = _run(
        tmp_path, monkeypatch, clients,
        _settings(tmp_path, max_speed=1.2, use_llm=True),
    )
    hi = result["languages"]["hi"]
    assert hi["skipped_segments"] == 0
    assert result["run"]["status"] == "ok", result["run"]
    record = hi["segments"][0]
    assert record["status"] in {"ok", "ok_qa_flagged"}
    assert record["source_condensed"] == "Very salty."
    assert record["retries_by_stage"]["timing"] == 1
    assert "warn_source_condensed" in record["translation_notes"]
    assert record["translation"] == "नमक"
    assert hi["missing_translations"] == 0


def test_missing_translation_is_reported_not_silently_dropped(tmp_path, monkeypatch):
    clients = RecordingClients()
    clients._translate = lambda *args, **kwargs: (_ for _ in ()).throw(
        RuntimeError("Indic-Translate returned empty text")
    )
    result = _run(tmp_path, monkeypatch, clients, _settings(tmp_path))
    hi = result["languages"]["hi"]
    assert hi["missing_translations"] == 1
    assert hi["segments"][0]["translation_status"] == "missing"
    assert hi["segments"][0]["translation"] == ""
    assert "empty text" in hi["segments"][0]["error"]


def test_translation_validation_blocks_tts(tmp_path, monkeypatch):
    clients = RecordingClients(
        source_text="Read this sentence.",
        translation="একটি বাক্য।",
    )
    result = _run(tmp_path, monkeypatch, clients, _settings(tmp_path, langs=["ta"]))
    assert result["run"]["status"] == "failed", result["run"]
    assert result["quality_gates"]["coverage"]["status"] == "fail"
    ta = result["languages"]["ta"]
    assert ta["skipped_segments"] == 1
    assert "invalid_translation" in ta["segments"][0]["error"]
    assert clients.speak_calls == 0


def test_resume_reuses_completed_translation_and_tts(tmp_path, monkeypatch):
    clients = RecordingClients()
    settings = _settings(tmp_path, keep_intermediate=True)
    first = _run(tmp_path, monkeypatch, clients, settings)
    assert first["run"]["status"] == "ok", first["run"]
    baseline = (clients.source_calls, clients.translate_calls, clients.speak_calls)

    resumed_clients = RecordingClients()
    resumed_settings = _settings(
        tmp_path, job_id=settings.job_id, resume=True, keep_intermediate=True,
    )
    # Reuse the exact output tree generated by the first job.
    resumed_settings = Settings(
        input=settings.input, langs=["hi"], out=settings.out, use_llm=False,
        max_workers=1, max_segment_workers=1, qa_mode="full",
        retry_base_delay_s=0.0, retry_max_delay_s=0.0,
        job_id=settings.job_id, resume=True, keep_intermediate=True,
    )
    def resumed_factory(s, logger, ledger):
        resumed_clients.settings = s
        resumed_clients.logger = logger
        resumed_clients.ledger = ledger
        return resumed_clients

    monkeypatch.setattr(pipeline, "Clients", resumed_factory)
    result = pipeline.run_pipeline(resumed_settings)
    assert result["run"]["status"] == "ok", result["run"]
    assert baseline[0] == 1
    assert resumed_clients.translate_calls == 0
    assert resumed_clients.speak_calls == 0
    assert all("translation" in r.get("cached_stages", []) for r in result["languages"]["hi"]["segments"])


def test_pitch_speaker_map_drives_segment_voices(tmp_path, monkeypatch):
    clients = RecordingClients(source_text="First speaker here. Second speaker there.")
    detection = SpeakerDetection(
        speaker_count=2,
        speakers={"speaker_0": {"confidence": 0.9}, "speaker_1": {"confidence": 0.9}},
        assignments=[(0.0, 1.5, 0), (1.5, 3.1, 1)],
        diagnostics={
            "backend": "pitch", "pitch_windows": 2,
            "cluster_sizes": [1, 1], "confidence": 0.9, "fallback": "",
        },
    )
    seen = {}

    def capture(*args, **kwargs):
        seen["backend"] = args[3].speaker_backend if len(args) > 3 else kwargs.get("settings").speaker_backend
        return detection

    monkeypatch.setattr(pipeline, "identify_speakers", capture)

    result = _run(tmp_path, monkeypatch, clients, _settings(tmp_path))
    assert result["run"]["status"] == "ok", result["run"]
    records = result["languages"]["hi"]["segments"]
    assert {record["speaker"] for record in records} == {0, 1}
    assert len({record["voice"] for record in records}) == 2
    assert result["speaker_detection"]["speaker_count"] == 2
    assert seen["backend"] == "pitch"


def test_unseen_language_and_new_source_text_use_generic_paths(tmp_path, monkeypatch):
    """A language/source never used by the demo runs through the same code."""
    clients = RecordingClients(
        source_text="The interface records a signal.",
        translation="ఒక సంకేతం రికార్డ్ అవుతుంది.",
    )
    result = _run(tmp_path, monkeypatch, clients, _settings(tmp_path, langs=["te"]))
    assert result["run"]["status"] == "ok", result["run"]
    te = result["languages"]["te"]
    assert te["total_segments"] == 1
    record = te["segments"][0]
    assert record["translation"] == clients.translation
    assert record["status"] == "ok"
    assert record["translation_source"] in {"window", "segment"}
    assert (tmp_path / "out" / "te" / "subtitles.te.srt").exists()
    assert (tmp_path / "out" / "te" / "translations_review.te.json").exists()


def test_pipeline_speaker_off_forces_one_voice(tmp_path, monkeypatch):
    result = _run(
        tmp_path, monkeypatch, RecordingClients(),
        _settings(tmp_path, speaker_backend="off"),
    )
    assert result["run"]["status"] == "ok", result["run"]
    assert result["speaker_detection"]["speaker_count"] == 1
    assert result["speaker_detection"]["fallback"] == "disabled"
