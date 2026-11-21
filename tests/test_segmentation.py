from types import SimpleNamespace

from bodhan_dub.pipeline import ordered_transcript_text
from bodhan_dub.segmentation import (
    allocate_timings, build_chunks, llm_split, split_long_pieces, split_on_capitals,
    split_on_commas, split_sentences,
)
from bodhan_dub.vad import SpeechInterval


def test_chunks_never_exceed_api_window():
    intervals = [SpeechInterval(i * 10.0, i * 10.0 + 9.5) for i in range(6)]
    chunks = build_chunks(intervals, target_s=26.0, max_s=30.0)
    assert chunks
    assert all(chunk.duration <= 30.0 for chunk in chunks)
    assert chunks[0].start == 0.0
    assert chunks[-1].end == 59.5


def test_long_interval_is_split():
    chunks = build_chunks([SpeechInterval(0.0, 75.0)], target_s=26.0, max_s=30.0)
    assert len(chunks) == 3
    assert all(chunk.duration <= 26.0 for chunk in chunks)


def test_sentence_split_keeps_all_words():
    text = "Hello there. This is a test! And another one?"
    pieces = split_sentences(text)
    assert " ".join(pieces).replace("!", "").replace("?", "").replace(".", "") == text.replace("!", "").replace("?", "").replace(".", "")
    assert len(pieces) == 3


class FakeLLM:
    enabled = True

    def ask_json(self, system, user, fallback, *, stage="", segment_id=""):
        return {"segments": ["Part one.", "Part two."]}


def test_llm_split_rejects_content_changes():
    class Logger:
        def warning(self, *args, **kwargs):
            pass

    output = llm_split("A completely different set of words that should not be accepted at all.", FakeLLM(), Logger())
    assert output == split_sentences("A completely different set of words that should not be accepted at all.")


def test_transcript_text_is_independent_of_asr_completion_order():
    chunks = [SimpleNamespace(id="a"), SimpleNamespace(id="b")]
    assert ordered_transcript_text(chunks, {"b": "B", "a": "A"}) == "A B"
    assert ordered_transcript_text(chunks, {"a": "A", "b": "B"}) == "A B"


def test_split_on_commas_only_touches_long_pieces():
    short = "A short, clear sentence."
    assert split_on_commas([short], threshold=120, max_chars=180) == [short]

    long = (
        "First, second, third, fourth, fifth, sixth, seventh, "
        "eighth, ninth, tenth, eleventh, twelfth"
    )
    pieces = split_on_commas([long], threshold=40, max_chars=180)
    assert len(pieces) > 1
    assert " ".join(pieces) == long
    assert all(len(piece) <= 180 for piece in pieces)


def test_unpunctuated_asr_splits_on_capitals_without_breaking_number_phrases():
    raw = (
        "Period one of chapter six lines angles From class seven you already know "
        "four kinds of angle An acute angle is less than ninety degrees a right angle "
        "is exactly ninety degrees an obtuse angle is between ninety one eighty degrees "
        "a straight angle is one eighty degrees This chapter is about lines the angles "
        "they make parallel lines"
    )
    pieces = split_long_pieces(
        split_on_commas(split_sentences(raw), threshold=120, max_chars=180),
        max_chars=180,
    )
    assert len(pieces) > 1
    assert " ".join(pieces) == raw
    assert all(len(piece) <= 180 for piece in pieces)
    # The cut can no longer fall between "ninety" and "one eighty degrees".
    assert any("between ninety one eighty degrees" in piece for piece in pieces)
    assert not any(piece.endswith("ninety") for piece in pieces)


def test_capital_split_ignores_acronyms_and_short_fragments():
    pieces = split_on_capitals(
        "Open the GPS before class An obtuse angle is bigger than ninety degrees",
        min_chars=12,
    )
    assert pieces == [
        "Open the GPS before class",
        "An obtuse angle is bigger than ninety degrees",
    ]


def test_punctuation_takes_precedence_over_capitals():
    text = "First sentence here. Delhi is the capital. Third sentence follows."
    assert split_sentences(text) == [
        "First sentence here.", "Delhi is the capital.", "Third sentence follows.",
    ]


def test_timing_allocation_is_monotonic_and_complete():
    timings = allocate_timings(10.0, 18.0, ["short", "a much longer sentence here"])
    assert len(timings) == 2
    assert timings[0][0] == 10.0
    assert timings[-1][1] == 18.0
    assert timings[0][1] <= timings[1][0]
    assert timings[1][1] - timings[1][0] > timings[0][1] - timings[0][0]
