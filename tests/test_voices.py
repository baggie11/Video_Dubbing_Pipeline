import logging

from bodhan_dub.voices import choose_voice


class DisabledLLM:
    enabled = False


def chooser(**kwargs):
    defaults = {
        "lang": "ta",
        "speaker": 0,
        "style": "educational lecture",
        "overrides": {},
        "llm": DisabledLLM(),
        "logger": logging.getLogger("test"),
    }
    defaults.update(kwargs)
    return choose_voice(**defaults)


def test_override_gender_follows_actual_voice():
    plan = chooser(
        speaker=0,
        overrides={"ta": {"male": "Anitha"}},
        speaker_count=2,
    )

    assert plan.voice == "Anitha"
    assert plan.gender == "female"


def test_default_two_speaker_gender_is_unchanged():
    plan = chooser(speaker=0, speaker_count=2)

    assert plan.voice == "Arun"
    assert plan.gender == "male"


def test_two_speakers_switch_automatically():
    male = chooser(speaker=0, speaker_count=2)
    female = chooser(speaker=1, speaker_count=2)

    assert male.voice == "Arun"
    assert female.voice == "Anitha"


def test_single_speaker_defaults_to_anitha():
    plan = chooser(speaker=0, speaker_count=1)

    assert plan.voice == "Anitha"
    assert plan.gender == "female"


def test_single_speaker_can_be_male_by_choice():
    plan = chooser(speaker=0, speaker_count=1, single_voice_gender="male")

    assert plan.voice == "Arun"
    assert plan.gender == "male"
