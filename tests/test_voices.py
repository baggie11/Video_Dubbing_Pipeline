import logging

from bodhan_dub.voices import alternate_voice, choose_voice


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


def test_per_speaker_override_beats_language_slot_override():
    plan = chooser(
        speaker=1,
        speaker_count=2,
        overrides={
            "ta": {"female": "Anitha"},
            "speaker_1": {"ta": {"voice": "Arun"}},
        },
    )

    assert plan.voice == "Arun"
    assert plan.gender == "male"


def test_voice_mapping_is_deterministic_and_uses_only_library_voices():
    first = [chooser(speaker=i, speaker_count=2).voice for i in range(2)]
    second = [chooser(speaker=i, speaker_count=2).voice for i in range(2)]

    assert first == second
    assert first[0] != first[1]
    assert set(first) <= {"Arun", "Anitha"}


def test_unknown_override_falls_back_to_library():
    plan = chooser(speaker=0, speaker_count=1, overrides={"ta": {"voice": "NotARealVoice"}})
    assert plan.voice == "Anitha"


def test_qa_recovery_voice_is_different_and_language_local():
    for lang in ("hi", "ta", "bn", "te", "mr"):
        plan = choose_voice(
            lang, 0, None, {}, DisabledLLM(), logging.getLogger("test"),
            speaker_count=1,
        )
        retry = alternate_voice(plan, lang, plan.style)
        assert retry is not None
        assert retry.voice != plan.voice
        assert retry.gender in {"male", "female"}
