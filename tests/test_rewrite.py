import re

from bodhan_dub.rewrite import build_batches, parse_batch, rewrite_segments


class Segment:
    def __init__(self, segment_id, text, start=0.0, end=1.0):
        self.id = segment_id
        self.text = text
        self.start = start
        self.end = end


class Logger:
    def __init__(self):
        self.warnings = []

    def warning(self, message, extra=None):
        self.warnings.append((message, extra))

    def info(self, message, extra=None):
        pass


class RewriteLLM:
    enabled = True

    def __init__(self, transform):
        self.transform = transform
        self.calls = []

    def ask_json(self, system, user, fallback, *, stage="", segment_id=""):
        self.calls.append((stage, segment_id, user))
        return {"text": self.transform(user)}


def _split_into_sentences(user):
    return re.sub(
        r"\[(c\d+_s\d+)\]\s*(.*?)\s*\[/\1\]",
        lambda m: (
            f"[{m.group(1)}] First part here. Second part there. [/{m.group(1)}]"
        ),
        user,
    )


def test_batching_groups_segments_in_order_within_budget():
    segments = [Segment(f"c001_s{i:02d}", "word " * 15) for i in range(1, 9)]
    batches = build_batches(segments, max_tokens=100)
    assert len(batches) > 1
    ordered = [segment_id for batch in batches for segment_id in batch]
    assert ordered == [segment.id for segment in segments]
    assert len(set(ordered)) == len(segments)


def test_parse_batch_requires_complete_ordered_markers():
    batch = ["c001_s01", "c001_s02"]
    assert parse_batch("[c001_s01] a [/c001_s01]\n[c001_s02] b [/c001_s02]", batch) == {
        "c001_s01": "a", "c001_s02": "b",
    }
    assert parse_batch("[c001_s02] b [/c001_s02]\n[c001_s01] a [/c001_s01]", batch) is None
    assert parse_batch("[c001_s01] a [/c001_s01] stray", batch) is None


def test_batches_are_capped_for_reliable_local_llm_output():
    segments = [Segment(f"c001_s{i:02d}", "short text") for i in range(1, 31)]
    batches = build_batches(segments, max_tokens=3000)
    assert len(batches) >= 3
    assert all(len(batch) <= 10 for batch in batches)


def test_empty_batch_is_retried_as_smaller_halves():
    segments = [Segment(f"c001_s{i:02d}", f"word {i} here now") for i in range(1, 5)]

    class EmptyForGroups:
        enabled = True

        def __init__(self):
            self.calls = []

        def ask_json(self, system, user, fallback, *, stage="", segment_id=""):
            ids = re.findall(r"\[(c\d+_s\d+)\]", user)
            self.calls.append(ids)
            if len(ids) > 1:
                return {"text": ""}
            segment_id = ids[0]
            return {"text": f"[{segment_id}] Word {segment_id[-1]} here now. [/{segment_id}]"}

    llm = EmptyForGroups()
    outcome = rewrite_segments(segments, llm, Logger())
    assert len(llm.calls) == 7
    assert outcome.calls == 7
    assert all(result.changed for result in outcome.results.values())


def test_rewrite_accepts_sentence_formatting_and_keeps_timing_fields():
    segments = [Segment("c001_s01", "first part here second part there", 3.3, 9.8)]
    llm = RewriteLLM(_split_into_sentences)
    before = (segments[0].start, segments[0].end)

    outcome = rewrite_segments(segments, llm, Logger())
    assert outcome.texts["c001_s01"] == "First part here. Second part there."
    assert outcome.results["c001_s01"].changed
    assert outcome.results["c001_s01"].reason == "accepted"
    assert len(llm.calls) == 1
    assert llm.calls[0][0] == "rewrite"
    assert (segments[0].start, segments[0].end) == before


def test_rewrite_accepts_missing_and_between_degree_values():
    segments = [Segment("c001_s03", "an obtuse angle is between ninety one eighty degrees")]
    llm = RewriteLLM(lambda user: user.replace(
        "ninety one eighty", "ninety and one eighty"
    ).replace("an obtuse", "An obtuse"))

    outcome = rewrite_segments(segments, llm, Logger())
    assert outcome.texts["c001_s03"] == "An obtuse angle is between ninety and one eighty degrees"
    assert outcome.results["c001_s03"].reason == "accepted"
    assert outcome.results["c001_s03"].changed


def test_degree_fix_applied_even_when_llm_misses_it():
    segments = [Segment("c001_s03", "An obtuse angle is between ninety one eighty degrees.")]
    llm = RewriteLLM(lambda user: user)

    outcome = rewrite_segments(segments, llm, Logger())
    assert outcome.texts["c001_s03"] == "An obtuse angle is between ninety and one eighty degrees."
    assert outcome.results["c001_s03"].reason == "degree_connector_fixed"
    assert outcome.results["c001_s03"].changed


def test_rewrite_rejects_and_inserted_outside_number_pair():
    segments = [Segment("c001_s01", "lines and angles")]
    llm = RewriteLLM(lambda user: user.replace("lines and angles", "lines and the angles"))

    outcome = rewrite_segments(segments, llm, Logger())
    assert outcome.texts["c001_s01"] == "lines and angles"
    assert outcome.results["c001_s01"].reason == "rejected_content_change"


def test_rewrite_rejects_changed_words_and_falls_back():
    segments = [Segment("c001_s01", "four plus five equals nine")]
    llm = RewriteLLM(lambda user: user.replace("five", "six"))

    outcome = rewrite_segments(segments, llm, Logger())
    assert outcome.texts["c001_s01"] == "four plus five equals nine"
    assert outcome.results["c001_s01"].reason == "rejected_content_change"
    assert outcome.results["c001_s01"].changed is False


def test_rewrite_without_llm_returns_original_texts():
    segments = [Segment("c001_s01", "raw asr text")]
    llm = type("DisabledLLM", (), {"enabled": False})()
    outcome = rewrite_segments(segments, llm, Logger())
    assert outcome.texts["c001_s01"] == "raw asr text"
    assert outcome.results["c001_s01"].reason == "llm_unavailable"
