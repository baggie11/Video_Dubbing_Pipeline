import re
from types import SimpleNamespace

from bodhan_dub.cleanup import canonical_tokens, cleanup_transcript, expected_text

MARKER = re.compile(r"\[(c\d+)\]\s*(.*?)\s*\[/\1\]", flags=re.DOTALL)


class SilentLogger:
    def __init__(self):
        self.warnings = []

    def warning(self, message, extra=None):
        self.warnings.append(message)

    def info(self, message, extra=None):
        pass


class FakeLLM:
    def __init__(self, transform=None, *, enabled=True):
        self.enabled = enabled
        self.transform = transform
        self.calls = []

    def ask_json(self, system, user, fallback, *, stage="", segment_id=""):
        self.calls.append(user)
        if self.transform is None:
            return fallback
        return {"text": self.transform(user)}


def _punctuate(user: str) -> str:
    return MARKER.sub(
        lambda m: f"[{m.group(1)}] {m.group(2).replace('Um, ', '').strip().capitalize()}. [/{m.group(1)}]",
        user,
    )


def test_expected_text_only_removes_fillers_and_immediate_stutters():
    assert expected_text("Um, the the answer is ma-maths, you know.") == "the answer is maths"


def test_canonical_tokens_normalise_number_words():
    assert canonical_tokens("I have TWO apples") == canonical_tokens("I have 2 apples.")


def test_cleanup_is_one_call_for_the_whole_transcript():
    chunks = [SimpleNamespace(id="c001"), SimpleNamespace(id="c002")]
    texts = {
        "c001": "Um, four plus five equals nine",
        "c002": "Um, six plus seven equals thirteen",
    }
    llm = FakeLLM(_punctuate)
    outcome = cleanup_transcript(chunks, texts, llm, SilentLogger())

    assert len(llm.calls) == 1
    assert outcome.texts["c001"] == "Four plus five equals nine."
    assert outcome.texts["c002"] == "Six plus seven equals thirteen."
    assert all(result.changed for result in outcome.results.values())
    assert outcome.batches == [["c001", "c002"]]


def test_cleanup_batches_when_input_exceeds_budget():
    chunks = [SimpleNamespace(id=f"c{i:03d}") for i in range(1, 5)]
    texts = {chunk.id: "alpha beta gamma delta " * 5 for chunk in chunks}
    llm = FakeLLM(_punctuate)
    outcome = cleanup_transcript(chunks, texts, llm, SilentLogger(), max_tokens=80)

    assert len(llm.calls) == 2
    assert list(outcome.texts) == list(texts)
    assert all(result.changed for result in outcome.results.values())
    assert [batch for batch in outcome.batches] == [["c001", "c002"], ["c003", "c004"]]


def test_cleanup_rejects_changed_content_in_one_chunk():
    texts = {
        "c001": "four plus five equals nine",
        "c002": "six plus seven equals thirteen",
    }
    llm = FakeLLM(lambda user: _punctuate(user).replace("five", "six"))
    outcome = cleanup_transcript(list(SimpleNamespace(id=k) for k in texts), texts, llm, SilentLogger())

    assert outcome.texts["c001"] == "four plus five equals nine"
    assert outcome.results["c001"].reason == "rejected_content_change"
    assert outcome.results["c002"].changed


def test_cleanup_rejects_dropped_sentence():
    texts = {"c001": "First sentence here.", "c002": "Second sentence here."}
    llm = FakeLLM(lambda user: MARKER.sub(
        lambda m: f"[{m.group(1)}] First sentence here. [/{m.group(1)}]"
        if m.group(1) == "c002" else m.group(0),
        user,
    ))
    outcome = cleanup_transcript(list(SimpleNamespace(id=k) for k in texts), texts, llm, SilentLogger())
    assert outcome.results["c002"].reason == "rejected_content_change"


def test_cleanup_rejects_non_english_output():
    texts = {"c001": "hello world"}
    llm = FakeLLM(lambda user: MARKER.sub(
        lambda m: f"[{m.group(1)}] नमस्ते दुनिया [/{m.group(1)}]", user,
    ))
    outcome = cleanup_transcript(list(SimpleNamespace(id=k) for k in texts), texts, llm, SilentLogger())
    assert outcome.results["c001"].reason == "rejected_non_english"


def test_cleanup_falls_back_when_markers_are_broken():
    texts = {"c001": "hello world"}
    llm = FakeLLM(lambda user: _punctuate(user).replace("c001", "c999"))
    outcome = cleanup_transcript(list(SimpleNamespace(id=k) for k in texts), texts, llm, SilentLogger())
    assert outcome.results["c001"].reason == "batch_parse_failed"
    assert outcome.texts["c001"] == "hello world"


def test_cleanup_falls_back_on_malformed_output():
    texts = {"c001": "hello world"}
    outcome = cleanup_transcript(
        list(SimpleNamespace(id=k) for k in texts), texts, FakeLLM(lambda user: "not json"), SilentLogger(),
    )
    assert outcome.results["c001"].reason == "batch_parse_failed"


def test_cleanup_is_noop_without_llm():
    texts = {"c001": "Um, hello world"}
    outcome = cleanup_transcript(
        list(SimpleNamespace(id=k) for k in texts), texts, FakeLLM(enabled=False), SilentLogger(),
    )
    assert outcome.texts["c001"] == "Um, hello world"
    assert outcome.results["c001"].reason == "llm_unavailable"
