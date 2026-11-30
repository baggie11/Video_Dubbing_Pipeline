from pathlib import Path

import pytest

from bodhan_dub.config import Settings


def test_cli_string_paths_are_coerced_to_path(tmp_path):
    settings = Settings(
        input="sample.mp4",
        langs=["ta"],
        out=tmp_path / "out",
        glossary="glossary.yaml",
        voices="voices.yaml",
        cache_dir="cache",
        work_dir="work",
    )

    assert isinstance(settings.glossary, Path)
    assert isinstance(settings.voices, Path)
    assert isinstance(settings.cache_dir, Path)
    assert isinstance(settings.work_dir, Path)
    assert settings.glossary.name == "glossary.yaml"
    assert settings.voices.name == "voices.yaml"


def test_languages_are_normalised_and_deduplicated(tmp_path):
    settings = Settings(
        input="sample.mp4",
        langs=[" HI ", "hi", "bn", "bn", "TA"],
        out=tmp_path / "out",
    )
    assert settings.langs == ["hi", "bn", "ta"]


def test_single_speaker_voice_gender_defaults_to_female(tmp_path):
    settings = Settings(input="sample.mp4", langs=["ta"], out=tmp_path / "out")

    assert settings.voice_gender == "female"


def test_invalid_single_speaker_voice_gender_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="voice gender"):
        Settings(
            input="sample.mp4", langs=["ta"], out=tmp_path / "out",
            voice_gender="other",
        )


def test_fit_and_translation_defaults_and_validation(tmp_path):
    settings = Settings(input="sample.mp4", langs=["ta"], out=tmp_path / "out")
    assert settings.max_speed == 1.20
    assert settings.qa_mode == "full"
    assert settings.translation_overrides is None
    assert settings.translation_window_segments == 4
    assert settings.translation_window_chars == 1000
    assert settings.style is None

    clamped = Settings(
        input="sample.mp4", langs=["ta"], out=tmp_path / "out", max_speed=1.8,
    )
    assert clamped.max_speed == 1.20

    with pytest.raises(ValueError, match="style"):
        Settings(
            input="sample.mp4", langs=["ta"], out=tmp_path / "out",
            style="not-a-real-style",
        )


def test_translation_override_path_is_coerced(tmp_path):
    settings = Settings(
        input="sample.mp4", langs=["ta"], out=tmp_path / "out",
        translation_overrides="overrides.yaml",
    )
    assert isinstance(settings.translation_overrides, Path)
    assert settings.translation_overrides.name == "overrides.yaml"
