import shutil

import numpy as np
import pytest
import soundfile as sf

from meeting import cli, finalizer, media, paths, queuer, recorder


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


def test_aac_rejects_when_duration_probe_is_zero(meeting_home, monkeypatch):
    """N2 fail-closed: ffprobe gagal (0s) => jangan pernah hapus WAV."""
    paths.ensure_dirs()
    segs = _write_segments(paths.tmp_dir() / "zero_mic", 16000, 2)
    monkeypatch.setattr(media, "_probe_duration", lambda p, **kw: 0.0)
    with pytest.raises(media.MediaError, match="menyimpang"):
        media.encode_recording_aac(segs, "zero-job", {"audio_codec": "aac", "container": "auto"})
    assert all(p.exists() for p in segs)  # sumber tetap aman


def test_aac_rejects_truncated_output(meeting_home, monkeypatch):
    """N2: output lebih pendek dari sumber (>2%) => tolak, WAV tetap."""
    paths.ensure_dirs()
    segs = _write_segments(paths.tmp_dir() / "trunc_mic", 16000, 4)
    real = media._probe_duration
    monkeypatch.setattr(
        media, "_probe_duration",
        lambda p, **kw: 1.0 if str(p).endswith(".m4a") else real(p, **kw),
    )
    with pytest.raises(media.MediaError, match="menyimpang"):
        media.encode_recording_aac(segs, "trunc-job", {"audio_codec": "aac", "container": "auto"})
    assert all(p.exists() for p in segs)


def test_post_verify_unlink_failure_does_not_fail_job(meeting_home, monkeypatch):
    """N1: WAV dipegang proses lain (Windows sharing violation) setelah verify."""
    paths.ensure_dirs()
    import soundfile as sf

    wav = paths.tmp_dir() / "held.wav"
    sf.write(str(wav), np.zeros(16000, dtype=np.float32), 16000)

    class Stubborn(type(wav)):
        def unlink(self, **kw):
            raise OSError("sharing violation")

    monkeypatch.setattr(wav.__class__, "unlink", Stubborn.unlink)
    out = finalizer.finalize([wav], "held-job", {"codec": "flac", "quality": "archive"})
    assert out.exists() and sf.info(out).frames == 16000


def test_mic_value_error_becomes_stop(meeting_home, monkeypatch):
    """N3: device hilang dari config (sounddevice ValueError) => _Stop, bukan crash."""
    from meeting import session

    paths.ensure_dirs()
    monkeypatch.setattr(session, "stop_requested", lambda: True)
    import sys

    class FakeSD:
        class PortAudioError(Exception):
            pass

        class InputStream:
            def __init__(self, **kw):
                raise ValueError("No such input device: 'Jabra (hilang)'")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

    monkeypatch.setitem(sys.modules, "sounddevice", FakeSD)
    with pytest.raises(recorder._Stop, match="mic device error"):
        recorder._record_mic("j", paths.tmp_dir() / "v_mic", "Jabra (hilang)")


def test_cli_record_error_finishes_session(meeting_home, monkeypatch, capsys):
    """N3: kegagalan rekam umum tidak boleh meninggalkan session yatim."""
    from meeting import session

    paths.ensure_dirs()
    monkeypatch.setattr(cli, "recover", type("R", (), {"offer_recovery": lambda **kw: None}))
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    monkeypatch.setattr(cli.recorder, "check_disk", lambda *a, **kw: None)

    def boom(*a, **kw):
        raise RuntimeError("device meledak")

    monkeypatch.setattr(cli.recorder, "record", boom)
    assert cli.main(["record", "--name", "err"]) == 1
    assert "rekam gagal" in capsys.readouterr().err
    assert not paths.session_file().exists()  # tidak ada yatim
    assert session.orphaned() is None


def test_join_deadline_returns_even_if_thread_hangs():
    import threading
    import time as _t

    released = threading.Event()

    def hang():
        released.wait(5)

    t = threading.Thread(target=hang, daemon=True)
    t.start()
    t0 = _t.monotonic()
    recorder._join_deadline(t, timeout=0.3)
    assert _t.monotonic() - t0 < 2.0
    assert t.is_alive()  # dilaporkan hidup, bukan membekukan CLI
    released.set()
    t.join(2)


def test_group_channels_rejects_missing_first_segment(meeting_home):
    paths.ensure_dirs()
    for i in (1, 2):
        sf.write(str(paths.tmp_dir() / f"late_mic_{i:03d}.wav"), np.zeros(800), 16000)
    with pytest.raises(finalizer.FinalizeError, match="tidak berurutan"):
        finalizer.group_channels(recorder.segments_of(paths.tmp_dir() / "late_mic"))


def test_record_ids_unique_even_without_name():
    ids = {queuer.new_record_id() for _ in range(50)}
    assert len(ids) == 50
