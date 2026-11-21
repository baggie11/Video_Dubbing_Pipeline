from bodhan_dub.translation_guard import (
    load_job_overrides,
    normalize_english_for_translation,
    normalize_key,
    resolve_translation_override,
    validate_translation,
)


def test_normalizes_spoken_degree_values() -> None:
    text = "Angle AOC is one twenty degrees and reflex is three sixty minus one twenty."
    normalized = normalize_english_for_translation(text)
    assert "120 degrees" in normalized
    assert "360 minus 120" in normalized


def test_normalizes_hundred_and_ten_before_one_ten() -> None:
    assert normalize_english_for_translation("one hundred and ten degrees") == "110 degrees"


def test_no_builtin_target_text_is_shipped() -> None:
    english = "Here angle AOC is one twenty degrees."
    translation, source = resolve_translation_override("c999_s99", english, "raw")
    assert source == ""
    assert translation == "raw"


def test_job_override_by_english_text() -> None:
    english = "Here angle AOC is one twenty degrees."
    job = {normalize_key(english): "வேறு மொழிபெயர்ப்பு"}
    translation, source = resolve_translation_override("c004_s03", english, "wrong", job)
    assert source == "job_english_text"
    assert translation == "வேறு மொழிபெயர்ப்பு"


def test_job_override_by_segment_id_wins() -> None:
    job = {"c004_s03": "தனி மொழிபெயர்ப்பு"}
    translation, source = resolve_translation_override(
        "c004_s03", "Any English sentence.", "raw", job
    )
    assert source == "job_segment_id"
    assert translation == "தனி மொழிபெயர்ப்பு"


def test_blank_job_override_does_not_erase_model_translation() -> None:
    english = "Blah, it's super salty."
    translation, source = resolve_translation_override(
        "c001_s05", english, "உப்பு சுவை", {"c001_s05": "   "}
    )
    assert source == ""
    assert translation == "உப்பு சுவை"

    translation, source = resolve_translation_override(
        "c001_s05", english, "உப்பு சுவை", {normalize_key(english): ""}
    )
    assert source == ""
    assert translation == "உப்பு சுவை"


def test_load_job_overrides_drops_blank_values(tmp_path) -> None:
    path = tmp_path / "overrides.yaml"
    path.write_text("c001_s01: ''\nc001_s02: ஒரு சோதனை\n", encoding="utf-8")
    assert load_job_overrides(path) == {"c001_s02": "ஒரு சோதனை"}


def test_load_job_overrides_supports_yaml_and_json(tmp_path) -> None:
    yaml_path = tmp_path / "overrides.yaml"
    yaml_path.write_text("c001_s01: ஒரு சோதனை\n", encoding="utf-8")
    assert load_job_overrides(yaml_path) == {"c001_s01": "ஒரு சோதனை"}

    json_path = tmp_path / "overrides.json"
    json_path.write_text('{"c001_s02": "மற்றொரு சோதனை"}', encoding="utf-8")
    assert load_job_overrides(json_path) == {"c001_s02": "மற்றொரு சோதனை"}


def test_validation_blocks_known_bad_phrase_and_missing_number() -> None:
    notes = validate_translation(
        "TODAY THE WHOLE CHAPTER USES.",
        "இன்று உலக சுகாதார அமைப்பு பயன்படுத்துகிறது.",
        "ta",
    )
    assert "error_known_bad_phrase" in notes

    notes = validate_translation(
        "Angle AOC is 120 degrees.",
        "கோணம் AOC ஒரு இருபது டிகிரி.",
        "ta",
    )
    assert "error_missing_number:120" in notes


def test_validation_accepts_correct_tamil_number_words() -> None:
    assert validate_translation(
        "Angle AOC is 120 degrees.",
        "இங்கே கோணம் AOC நூற்று இருபது டிகிரி.",
        "ta",
    ) == []


def test_validation_flags_foreign_script() -> None:
    notes = validate_translation("A simple sentence.", "একটি বাক্য।", "ta")
    assert "error_no_target_script" in notes
    assert "error_foreign_script:bn" in notes
