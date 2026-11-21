import logging

import numpy as np

from bodhan_dub.audio_mix import Placement, build_audio_track
from bodhan_dub.media import read_wav, write_wav
from bodhan_dub.vad import SpeechInterval

SR = 48000


def rms(audio: np.ndarray) -> float:
    return float(np.sqrt(np.mean(audio ** 2)))


def test_original_speech_is_suppressed_even_when_segment_was_skipped(tmp_path):
    # Original bed: constant tone for the whole clip.
    original = write_wav(tmp_path / "original.wav", np.full(SR * 2, 0.5, dtype=np.float32), SR)
    # Only the first speech window has a dub; the second was skipped due to budget.
    clip = write_wav(tmp_path / "clip.wav", np.full(int(0.5 * SR), 0.8, dtype=np.float32), SR)
    out = tmp_path / "mix.wav"

    build_audio_track(
        [Placement(0.0, 0.5, clip)],
        original,
        out,
        2.0,
        logging.getLogger("test-mix"),
        work_dir=tmp_path / "work",
        source_intervals=[SpeechInterval(0.0, 0.5), SpeechInterval(1.0, 1.5)],
    )
    mixed, sr = read_wav(out, target_sr=SR)
    assert sr == SR

    skipped_window = mixed[int(1.1 * SR) : int(1.4 * SR)]
    non_speech_window = mixed[int(1.7 * SR) : int(1.9 * SR)]
    dubbed_window = mixed[int(0.1 * SR) : int(0.4 * SR)]

    # Skipped original speech is completely silent; non-speech ambience stays.
    assert rms(skipped_window) < 1e-4
    assert rms(non_speech_window) > 0.1
    # The dubbed speech is still present in the covered window.
    assert rms(dubbed_window) > rms(non_speech_window)


def test_short_gaps_between_vad_windows_do_not_leak_original_speech(tmp_path):
    original = write_wav(tmp_path / "original.wav", np.full(SR * 2, 0.5, dtype=np.float32), SR)
    clip = write_wav(tmp_path / "clip.wav", np.full(int(0.5 * SR), 0.8, dtype=np.float32), SR)
    out = tmp_path / "mix.wav"

    build_audio_track(
        [Placement(0.0, 0.5, clip)],
        original,
        out,
        2.0,
        logging.getLogger("test-mix"),
        work_dir=tmp_path / "work",
        source_intervals=[SpeechInterval(0.0, 0.5), SpeechInterval(0.8, 1.3)],
    )
    mixed, _ = read_wav(out, target_sr=SR)

    # The 0.3 s VAD gap is bridged, so no original speech escapes between windows.
    assert rms(mixed[int(0.62 * SR):int(0.68 * SR)]) < 1e-4
    assert rms(mixed[int(1.7 * SR):int(1.9 * SR)]) > 0.1
