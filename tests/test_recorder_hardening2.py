import shutil

import numpy as np
import pytest
import soundfile as sf

from meeting import finalizer, media, paths, queuer, recorder


def _write_segments(base, frames_per_seg, count, value=0.2):
    writer = recorder._SegmentedWriter(base, segment_sec=frames_per_seg / 16000)
    for _ in range(count):
        writer.write(np.full((frames_per_seg, 1), value, dtype=np.float32))
    writer.close()
    return recorder.segments_of(base)


def test_purge_moves_stale_to_discarded_never_deletes(meeting_home):
    paths.ensure_dirs()
    base = paths.tmp_dir() / "dup_mic"
    old = _write_segments(base, 800, 2)
    _write_segments(base, 800, 1)  # writer baru menyapu segmen lama
    disc = paths.tmp_dir() / "discarded"
    moved = list(disc.glob("dup_mic_*.wav"))
    assert len(moved) == 2  # segmen lama aman, bukan terhapus
    assert len(recorder.segments_of(base)) == 1


def test_purge_aborts_when_job_still_queued(meeting_home):
    paths.ensure_dirs()
    base = paths.tmp_dir() / "busy_mic"
    _write_segments(base, 800, 1)
    queuer.enqueue({"id": "busy", "status": "pending"})
    with pytest.raises(recorder.RecorderError, match="masih di antrean"):
        recorder._SegmentedWriter(base, segment_sec=60.0)
    assert len(recorder.segments_of(base)) == 1  # tidak tersapu


def test_record_ids_are_unique_within_same_minute():
    a = queuer.new_record_id()
    b = queuer.new_record_id("standup")
    assert a != b
    assert queuer.is_valid_id(a) and queuer.is_valid_id(b)
    import re
    assert re.search(r"_\d{6}-[0-9a-f]{4}(-|$)", a)  # HHMMSS-suffix acak


def test_close_error_surfaces_as_stop(meeting_home, monkeypatch):
    paths.ensure_dirs()
    from meeting import session

    class Handle:
        def write(self, d):
            pass

        def flush(self):
            pass

        def close(self):
            raise OSError("header gagal")

    monkeypatch.setattr(recorder, "_writer", lambda p: Handle())
    monkeypatch.setattr(recorder.time, "sleep", lambda s: None)
    monkeypatch.setattr(session, "stop_requested", lambda: True)
    import sys

    class FakeSD:
        class InputStream:
            def __init__(self, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def start(self):
                pass

        PortAudioError = type("PortAudioError", (Exception,), {})

    monkeypatch.setitem(sys.modules, "sounddevice", FakeSD)
    with pytest.raises(recorder._Stop, match="menutup segmen"):
        recorder._record_mic("j", paths.tmp_dir() / "j_mic", None)


def test_media_stream_group_carries_remainder(tmp_path):
    a, b = tmp_path / "a.wav", tmp_path / "b.wav"
    sf.write(str(a), np.linspace(-0.5, 0.5, 100, dtype=np.float32), 16000)
    sf.write(str(b), np.linspace(0.5, -0.5, 100, dtype=np.float32), 16000)
    blocks = list(media._stream_group([a, b]))
    assert [len(x) for x in blocks] == [65536] or len(blocks) == 1
    assert len(np.concatenate(blocks)) == 200


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="butuh ffmpeg")
def test_aac_both_mode_segments_stay_aligned(meeting_home):
    paths.ensure_dirs()
    mic = _write_segments(paths.tmp_dir() / "both_mic", 16000, 2, value=0.4)
    sys_ = _write_segments(paths.tmp_dir() / "both_sys", 16000, 2, value=0.1)
    out = media.merge_wavs_to_temp(mic + sys_, paths.tmp_dir() / "merged.wav")
    info = sf.info(out)
    assert info.channels == 2
    assert info.frames == 32000  # 2 segmen x 1s per kanal, tanpa gap
    data, _ = sf.read(out)
    assert abs(float(data[:16000, 0].mean()) - 0.4) < 0.05
    assert abs(float(data[:16000, 1].mean()) - 0.1) < 0.05


def test_frames_uses_exact_prefix(meeting_home):
    from meeting import recover

    paths.ensure_dirs()
    base = paths.tmp_dir() / "standup_mic_mic"
    segs = _write_segments(base, 800, 1)
    assert recover._frames(segs, "standup_mic") == 800
