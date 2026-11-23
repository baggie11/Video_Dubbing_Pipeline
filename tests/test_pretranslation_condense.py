import logging
from pathlib import Path

from bodhan_dub import pipeline
from bodhan_dub.config import Settings
from bodhan_dub.glossary import Glossary
from bodhan_dub.translation_context import build_paragraph_batches
from conftest import RecordingClients, make_test_video

SOURCE = "The answer was ninety and one eighty degrees after the long calculation today."
CONDENSED = "The answer: ninety and one eighty degrees."
CONDENSED_NORMALIZED = "The answer: ninety and 180 degrees."


class _ShorteningLLM:
    enabled = True

    def __init__(self, text: str = CONDENSED) -> None:
        self.text = text

    def ask_json(self, system, user, fallback, *, stage="", segment_id=""):
        if stage == "condense":
            return {"text": self.text}
        return fallback


def _settings(tmp_path: Path, **kwargs) -> Settings:
    defaults = dict(
        input=make_test_video(tmp_path / "input.mp4"),
        langs=["hi"],
        out=tmp_path / "out",
        use_llm=True,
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


def test_condense_english_rejects_candidate_that_drops_numbers():
    clients = RecordingClients()
    clients.llm = _ShorteningLLM("The answer was degrees.")
    result = pipeline.condense_english(
        SOURCE, clients, logging.getLogger("test"), "c001_s01",
        target_s=3.0, max_words=7, protected_terms=["The"],
    )
    assert "ninety" in result
    assert "one eighty" in result
    assert len(result) < len(SOURCE)


def test_condense_protected_terms_ignores_sentence_starters_but_keeps_real_terms():
    text = "The Angle AOC was ninety and one eighty degrees."
    glossary = Glossary(terms=["The", "Angle", "AOC", "90 degrees"])
    assert pipeline.condense_protected_terms(glossary, text) == ["Angle", "AOC"]

    explicit = Glossary(terms=["The", "Angle"], user_terms=["The"])
    assert pipeline.condense_protected_terms(explicit, text) == ["The", "Angle"]


def test_build_paragraph_batches_uses_precondensed_text_when_supplied():
    segment = type("Segment", (), {"id": "c001_s01", "text": SOURCE})()
    batches = build_paragraph_batches(
        [segment], max_segments=4, max_chars=900,
        text_overrides={"c001_s01": CONDENSED},
    )
    assert CONDENSED_NORMALIZED in batches[0].text
    assert "long calculation" not in batches[0].text


def test_pretranslation_condense_is_sent_to_translate_before_tts(tmp_path, monkeypatch):
    clients = RecordingClients(source_text=SOURCE, translation="नमस्ते शिक्षक")
    clients.llm = _ShorteningLLM()
    clients.translate_inputs = []

    def translate(text, target_language, *, script, segment_id="", max_output_tokens=None):
        clients.translate_inputs.append(text)
        clients.translate_calls += 1
        return {"translation": clients.translation, "truncated": False,
                "usage": {"completion_tokens": 10}}

    clients._translate = translate
    result = _run(
        tmp_path, monkeypatch, clients,
        _settings(tmp_path, pre_translation_condense=True),
    )

    assert result["run"]["status"] == "ok", result["run"]
    hi = result["languages"]["hi"]
    assert hi["pre_translation_condensed_segments"] == 1
    record = hi["segments"][0]
    assert record["pre_translation_condensed"] is True
    assert record["source_condensed"] == CONDENSED
    assert record["source_text"] == SOURCE
    assert "long calculation" not in record["expected_text"]
    assert clients.translate_inputs
    assert clients.translate_inputs[0] == CONDENSED_NORMALIZED
    assert clients.speak_calls == 1


def test_pretranslation_condense_is_opt_in(tmp_path, monkeypatch):
    clients = RecordingClients(source_text=SOURCE)
    result = _run(tmp_path, monkeypatch, clients, _settings(tmp_path))
    assert result["run"]["status"] == "ok", result["run"]
    hi = result["languages"]["hi"]
    assert hi["pre_translation_condensed_segments"] == 0
    record = hi["segments"][0]
    assert record["pre_translation_condensed"] is False
    assert record["source_condensed"] == ""
