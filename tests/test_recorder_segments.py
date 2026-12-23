import numpy as np
import soundfile as sf

from meeting import recorder


def test_segmented_writer_rotates_and_keeps_all(meeting_home, tmp_path, monkeypatch):
    from meeting import paths

    paths.ensure_dirs()
    monkeypatch.setattr(recorder, "_flush_interval", lambda: 0.0)
    base = paths.tmp_dir() / "segjob_mic"
    # 0.05s = 800 frame/segmen; tulis 3x800 frame -> 3 segmen (rotasi per-frame).
    writer = recorder._SegmentedWriter(base, segment_sec=0.05)
    for _ in range(3):
        writer.write(np.zeros((800, 1), dtype=np.float32))
    writer.close()
    segs = recorder.segments_of(base)
    assert len(segs) >= 2
    assert all(sf.info(p).frames > 0 for p in segs)
    assert (paths.tmp_dir() / "segjob_mic_segments.json").exists()


def test_segmented_writer_single_short_segment_kept(meeting_home, monkeypatch):
    from meeting import paths

    paths.ensure_dirs()
    monkeypatch.setattr(recorder, "_flush_interval", lambda: 0.0)
    base = paths.tmp_dir() / "short_mic"
    writer = recorder._SegmentedWriter(base, segment_sec=60.0)
    writer.write(np.zeros((4000, 1), dtype=np.float32))
    writer.close()
    segs = recorder.segments_of(base)
    assert len(segs) == 1
    assert sf.info(segs[0]).frames == 4000


def test_finalize_concatenates_mic_segments_into_one_channel(meeting_home, tmp_path, monkeypatch):
    from meeting import config, finalizer, paths

    paths.ensure_dirs()
    monkeypatch.setattr(recorder, "_flush_interval", lambda: 0.0)
    base = paths.tmp_dir() / "concat_mic"
    writer = recorder._SegmentedWriter(base, segment_sec=0.05)
    for _ in range(2):
        writer.write(np.full((800, 1), 0.2, dtype=np.float32))
    writer.close()
    segs = recorder.segments_of(base)
    total = sum(sf.info(p).frames for p in segs)
    cfg = {**config.load(), "codec": "flac", "quality": "archive"}
    out = finalizer.finalize(segs, "concat-job", cfg)
    info = sf.info(out)
    assert info.channels == 1
    assert info.frames == total
    assert not any(p.exists() for p in segs)


def test_recovery_globs_orphaned_segments(meeting_home, monkeypatch):
    from meeting import config, paths, recover

    paths.ensure_dirs()
    monkeypatch.setattr(recorder, "_flush_interval", lambda: 0.0)
    base = paths.tmp_dir() / "orphan1_mic"
    writer = recorder._SegmentedWriter(base, segment_sec=60.0)
    writer.write(np.zeros((4000, 1), dtype=np.float32))
    writer.close()
    meta = {"id": "orphan1", "source": "mic", "wav_paths": []}
    cands = recover._wav_paths(meta)
    assert cands and all("_mic_" in p.name for p in cands)
    assert recover._frames(cands) == 4000
    assert config.load()["segment_sec"] == 60.0
