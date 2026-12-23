import shutil

import numpy as np
import pytest
import soundfile as sf

from meeting import config, finalizer, media, paths, recorder, recover
from meeting import cli


def _write_segments(base, frames_per_seg, count, value=0.2):
    writer = recorder._SegmentedWriter(base, segment_sec=frames_per_seg / 16000)
    for _ in range(count):
        writer.write(np.full((frames_per_seg, 1), value, dtype=np.float32))
    writer.close()
    return recorder.segments_of(base)


def test_new_writer_purges_stale_segments(meeting_home):
    paths.ensure_dirs()
    base = paths.tmp_dir() / "same_minute_mic"
    _write_segments(base, 800, 3)
    assert len(recorder.segments_of(base)) == 3

    fresh = _write_segments(base, 800, 1)
    assert len(fresh) == 1
    assert not (paths.tmp_dir() / "same_minute_mic_002.wav").exists()


def test_segments_sort_numerically_past_999(meeting_home):
    paths.ensure_dirs()
    base = paths.tmp_dir() / "many_mic"
    for i in (9, 10, 11):
        sf.write(str(paths.tmp_dir() / f"many_mic_{i:03d}.wav"), np.zeros(800), 16000)
    names = [p.name for p in recorder.segments_of(base)]
    assert names == ["many_mic_009.wav", "many_mic_010.wav", "many_mic_011.wav"]


def test_callback_write_error_stops_cleanly(meeting_home, monkeypatch):
    from meeting import session

    paths.ensure_dirs()

    class BrokenWriter:
        def write(self, data):
            raise OSError("disk penuh")

        def flush(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(recorder, "_writer", lambda path: BrokenWriter())
    monkeypatch.setattr(recorder.time, "sleep", lambda s: None)

    class FakeSD:
        class CallbackAbort(Exception):
            pass

        class PortAudioError(Exception):
            pass

        class InputStream:
            def __init__(self, **kw):
                self.cb = kw["callback"]

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def start(self):
                try:
                    self.cb(np.zeros((800, 1), dtype=np.float32), 800, None, 0)
                except FakeSD.CallbackAbort:
                    pass

    import sys

    monkeypatch.setitem(sys.modules, "sounddevice", FakeSD)
    monkeypatch.setattr(session, "stop_requested", lambda: False)
    with pytest.raises(recorder._Stop, match="write error"):
        recorder._record_mic("j", paths.tmp_dir() / "j_mic", None)


def test_meta_from_disk_reads_segments(meeting_home):
    paths.ensure_dirs()
    base = paths.tmp_dir() / "ctrlc_mic"
    _write_segments(base, 800, 2)
    meta = cli._meta_from_disk("ctrlc", "mic")
    assert len(meta["wav_paths"]) == 2
    assert meta["duration_sec"] == pytest.approx(1600 / 16000)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="butuh ffmpeg")
def test_aac_is_segment_aware(meeting_home):
    paths.ensure_dirs()
    base = paths.tmp_dir() / "aac_mic"
    segs = _write_segments(base, 16000, 2)
    out = media.encode_recording_aac(segs, "aac-job", {**config.load(), "audio_codec": "aac"})
    assert out.suffix == ".m4a"
    stream = media.subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
         "stream=channels", "-of", "csv=p=0", str(out)],
        capture_output=True, text=True,
    )
    assert stream.stdout.strip() == "1"  # segmen disambung, bukan jadi 2 kanal
    dur = media.subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(out)],
        capture_output=True, text=True,
    )
    assert float(dur.stdout.strip()) == pytest.approx(2.0, abs=0.2)
    assert not any(p.exists() for p in segs)


def test_recover_prefers_segments_over_legacy(meeting_home):
    paths.ensure_dirs()
    base = paths.tmp_dir() / "mix_mic"
    _write_segments(base, 800, 2)
    legacy = paths.tmp_dir() / "mix_mic.wav"
    sf.write(str(legacy), np.zeros(400), 16000)
    found = recover._wav_paths({"id": "mix", "wav_paths": []})
    assert found and all("_mic_" in p.name for p in found)
    assert legacy not in found


def test_group_channels_rejects_missing_middle_segment(meeting_home):
    paths.ensure_dirs()
    for i in (0, 2):
        sf.write(str(paths.tmp_dir() / f"gap_mic_{i:03d}.wav"), np.zeros(800), 16000)
    with pytest.raises(finalizer.FinalizeError, match="segmen tidak berurutan"):
        finalizer.group_channels(recorder.segments_of(paths.tmp_dir() / "gap_mic"))


def test_channel_reader_carries_remainder_across_files(meeting_home, tmp_path):
    a, b = tmp_path / "a.wav", tmp_path / "b.wav"
    first = np.linspace(-0.5, 0.5, 100, dtype=np.float32)
    second = np.linspace(0.5, -0.5, 100, dtype=np.float32)
    sf.write(str(a), first, 16000)
    sf.write(str(b), second, 16000)
    blocks = list(finalizer._channel_reader([a, b], block=64))
    joined = np.concatenate(blocks)
    assert np.allclose(joined, np.concatenate([first, second]), atol=1e-3)
    assert [len(x) for x in blocks] == [64, 64, 64, 8]  # tanpa padding silence


def test_segment_sec_is_validated(meeting_home):
    for bad in (0, -5, float("inf")):
        config.update(segment_sec=bad)
        assert recorder._segment_sec() == recorder.DEFAULT_SEGMENT_SEC
    config.update(segment_sec=30)
    assert recorder._segment_sec() == 30
