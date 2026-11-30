import json

from bodhan_dub.translation import (
    load_job_overrides,
    normalize_english_for_translation,
    resolve_translation_override,
    validate_translation,
)


def test_normalizer_keeps_english_verbatim():
    assert normalize_english_for_translation("  one twenty   degrees\n") == "one twenty degrees"
    assert normalize_english_for_translation("ninety and one eighty") == "ninety and one eighty"


def test_validation_accepts_target_script():
    assert validate_translation("Read this sentence.", "यह वाक्य पढ़ें।", "hi") == []


def test_validation_flags_a_foreign_script():
    notes = validate_translation("Read this sentence.", "একটি বাক্য।", "ta")
    assert "error_foreign_script:bengali" in notes


def test_codemix_allows_english_words_but_keeps_native_script():
    notes = validate_translation("Use the API key.", "API key का उपयोग करें।", "hi", script="codemix")
    assert notes == []
    warning = validate_translation("Use the API key.", "API key use karein", "hi", script="codemix")
    assert "warn_no_target_script_codemix" in warning


def test_roman_mode_does_not_require_native_script():
    notes = validate_translation("Read this.", "ise padhein", "hi", script="roman")
    assert notes == []
    native = validate_translation("Read this.", "इसे पढ़ें", "hi", script="roman")
    assert "warn_no_latin_script" in native


def test_validation_flags_untranslated_echo_and_missing_number():
    assert "error_untranslated_source" in validate_translation("Hello there.", "Hello there.", "hi")
    notes = validate_translation("The angle is 90 degrees.", "कोण डिग्री है।", "hi")
    assert "warn_numbers_not_preserved" in notes


def test_language_specific_scripts_are_checked():
    assert validate_translation("Read this.", "ఇది చదవండి.", "te") == []
    assert validate_translation("Read this.", "یہ پڑھیں۔", "ur") == []
    assert "error_no_target_script" in validate_translation("Read this.", "Hello.", "ur")


def test_overrides_prefer_segment_id_then_english_text(tmp_path):
    path = tmp_path / "overrides.json"
    path.write_text(json.dumps({
        "c001_s01": "पहला",
        "read this sentence.": "दूसरा",
        "blank": "   ",
    }), encoding="utf-8")
    overrides = load_job_overrides(path)
    assert "blank" not in overrides

    text, source = resolve_translation_override(
        "c001_s01", "Read this sentence.", "मॉडल", overrides,
    )
    assert (text, source) == ("पहला", "job_segment_id")

    text, source = resolve_translation_override(
        "c001_s99", "Read this sentence.", "मॉडल", overrides,
    )
    assert (text, source) == ("दूसरा", "job_english_text")

    text, source = resolve_translation_override(
        "c001_s99", "Another sentence.", "मॉडल", overrides,
    )
    assert (text, source) == ("मॉडल", "")
