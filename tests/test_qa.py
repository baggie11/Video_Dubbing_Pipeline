from bodhan_dub.qa import assess, character_error_rate, repetition_ratio


def test_cer_identical_and_different():
    assert character_error_rate("hello world", "hello world") == 0.0
    assert character_error_rate("hello", "hella") > 0.0
    assert character_error_rate("", "abc") == 1.0


def test_repetition_detection():
    assert repetition_ratio("one two three four one two three four one two three four") > 0.4
    assert repetition_ratio("a completely different sentence with many unique words") == 0.0


def test_assess_flags_repetition_and_omission():
    bad = assess("नमस्ते दोस्तों कैसे हैं आप", "नमस्ते नमस्ते नमस्ते नमस्ते")
    assert not bad.passed
    assert bad.repetition > 0.25 or bad.cer > 0.55 or bad.length_ratio < 0.45

    good = assess("नमस्ते दोस्तों कैसे हैं आप", "नमस्ते दोस्तों कैसे हैं आप")
    assert good.passed
    assert good.reason == "ok"
