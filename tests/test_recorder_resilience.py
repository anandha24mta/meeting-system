"""Perilaku saat hardware bermasalah: macet, putus, pindah speaker, laptop tidur."""
import sys
import threading
import time

import numpy as np
import pytest
import soundfile as sf

from meeting import paths, recorder, session

SR = recorder.SAMPLE_RATE


@pytest.fixture(autouse=True)
def quick(meeting_home, monkeypatch):
    paths.ensure_dirs()
    monkeypatch.setattr(recorder, "STALL_SEC", 0.4)
    monkeypatch.setattr(recorder, "SPEAKER_CHECK_SEC", 0.1)
    monkeypatch.setattr(recorder, "on_event", lambda msg: None)


def _tone(n, amp=0.2):
    return np.full((n, 1), amp, dtype=np.float32)


def _stop_after(sec):
    threading.Timer(sec, session.request_stop).start()


def _fake_sd(monkeypatch, plans):
    """Tiap pembukaan stream memakai satu plan: detik audio sebelum macet,
    None = lancar terus, Exception = gagal dibuka."""
    opened = []

    class SD:
        class PortAudioError(Exception):
            pass

        class InputStream:
            def __init__(self, callback, device=None, **kw):
                self.cb, self.plan = callback, plans[min(len(opened), len(plans) - 1)]
                opened.append(device)
                if isinstance(self.plan, Exception):
                    raise self.plan
                self.halt = threading.Event()

            def start(self):
                threading.Thread(target=self._feed, daemon=True).start()

            def _feed(self):
                t0 = time.monotonic()
                n = 0
                while not self.halt.is_set():
                    if self.plan is not None and n >= self.plan * SR:
                        return
                    self.cb(_tone(800), 800, None, None)
                    n += 800
                    self.halt.wait(max(0, t0 + n / SR - time.monotonic()))

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.halt.set()

    monkeypatch.setitem(sys.modules, "sounddevice", SD)
    return opened


def _fake_sc(monkeypatch, amp=0.1, speakers=("A",), switch_at=None, fail=False):
    used = []
    t0 = time.monotonic()

    class Spk:
        def __init__(self, name):
            self.name = self.id = name

    class Rec:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def record(self, *, numframes):
            if fail:
                raise RuntimeError("0x88890004 device invalidated")
            time.sleep(0.05)
            return _tone(800, amp)

    class SC:
        @staticmethod
        def default_speaker():
            late = switch_at is not None and time.monotonic() - t0 > switch_at
            return Spk(speakers[1 if late else 0])

        @staticmethod
        def get_microphone(id, include_loopback):
            used.append(id)
            return type("M", (), {"recorder": lambda self, **kw: Rec()})()

    monkeypatch.setitem(sys.modules, "soundcard", SC)
    return used


def _audio(job, side):
    return np.concatenate(
        [sf.read(p)[0] for p in recorder.segments_of(paths.tmp_dir() / f"{job}_{side}")])


def test_stalled_mic_is_reopened_and_gap_is_silence(monkeypatch):
    opened = _fake_sd(monkeypatch, [0.3, None])
    _stop_after(3.0)
    meta = recorder.record("mic", "stall")
    assert len(opened) == 2
    assert meta["device_lost"] is False
    assert any("terputus" in e for e in meta["events"])
    assert any("tersambung lagi" in e for e in meta["events"])
    data = _audio("stall", "mic")
    assert len(data) / SR == pytest.approx(3.0, abs=0.7)  # garis waktu tetap utuh
    silent = np.count_nonzero(np.abs(data) < 1e-4) / SR
    assert 0.8 < silent < 1.9


def test_missing_configured_mic_falls_back_to_default(monkeypatch):
    opened = _fake_sd(monkeypatch, [ValueError("No input device"), ValueError("No input device"), None])
    _stop_after(2.5)
    meta = recorder.record("mic", "gone", mic_device="Jabra")
    assert opened == ["Jabra", "Jabra", None]
    assert meta["wav_paths"] and any("mic default" in e for e in meta["events"])


def test_mic_that_never_opens_fails_fast(monkeypatch):
    opened = _fake_sd(monkeypatch, [ValueError("No input device")])
    t0 = time.monotonic()
    meta = recorder.record("mic", "none")
    assert len(opened) == recorder.OPEN_ATTEMPTS
    assert time.monotonic() - t0 < 5
    assert meta["wav_paths"] == [] and meta["device_lost"] is True


def test_both_keeps_mic_when_loopback_is_dead(monkeypatch):
    _fake_sd(monkeypatch, [None])
    _fake_sc(monkeypatch, fail=True)
    _stop_after(3.0)
    meta = recorder.record("both", "half")
    assert meta["device_lost"] is True
    assert "loopback" in meta["device"]
    assert len(_audio("half", "mic")) / SR == pytest.approx(3.0, abs=0.4)


def test_loopback_follows_default_speaker(monkeypatch):
    used = _fake_sc(monkeypatch, speakers=("Laptop", "Headset"), switch_at=0.6)
    _stop_after(1.5)
    meta = recorder.record("sys", "swap")
    assert used == ["Laptop", "Headset"]
    assert any("Headset" in e for e in meta["events"])


def test_both_channels_share_a_timeline_when_one_starts_late(monkeypatch):
    _fake_sd(monkeypatch, [None])
    _fake_sc(monkeypatch)
    real = recorder._record_mic

    def late(*a, **kw):
        time.sleep(0.8)
        return real(*a, **kw)

    monkeypatch.setattr(recorder, "_record_mic", late)
    _stop_after(2.0)
    recorder.record("both", "late")
    mic = _audio("late", "mic")
    first = np.flatnonzero(np.abs(mic) > 0.01)[0] / SR
    assert first == pytest.approx(0.8, abs=0.25)


def test_clock_ignores_time_asleep(monkeypatch):
    t = [100.0]
    monkeypatch.setattr(recorder.time, "monotonic", lambda: t[0])
    clock = recorder._Clock()
    t[0] += 5
    assert clock.now() - clock.origin == 5
    t[0] += 8 * 3600  # lid ditutup semalam
    assert clock.now() - clock.origin == 5
    t[0] += 1
    assert clock.now() - clock.origin == 6


def test_fake_silence_after_sleep_is_dropped():
    track = recorder._Track(paths.tmp_dir() / "wake_sys", None, False, None, "loopback")
    now = track.clock.now()
    track.write(_tone(800), now)
    for _ in range(100):  # soundcard mengembalikan hening sepanjang tidur sekaligus
        track.write(np.zeros((8000, 1), dtype=np.float32), now + 0.5)
    track.close()
    assert track.seconds < recorder.MAX_AHEAD_SEC + 1


def test_write_error_stops_every_stream(monkeypatch):
    _fake_sd(monkeypatch, [None])
    _fake_sc(monkeypatch)
    monkeypatch.setattr(recorder._SegmentedWriter, "write",
                        lambda self, d: (_ for _ in ()).throw(OSError("No space left")))
    t0 = time.monotonic()
    meta = recorder.record("both", "full")
    assert time.monotonic() - t0 < 5
    assert meta["device_lost"] is True and "No space left" in meta["device"]


def test_low_disk_stops_before_it_is_full(monkeypatch):
    _fake_sd(monkeypatch, [None])
    monkeypatch.setattr(recorder, "DISK_CHECK_SEC", 0.3)
    monkeypatch.setattr(recorder, "_disk_low", lambda p: True)
    meta = recorder.record("mic", "low")
    assert meta["wav_paths"] and any("disk hampir penuh" in e for e in meta["events"])


def test_muted_mic_is_reported(monkeypatch):
    _fake_sd(monkeypatch, [None])
    monkeypatch.setattr(recorder, "MIC_SILENT_WARN_SEC", 0.4)
    monkeypatch.setitem(globals(), "_tone", lambda n, amp=0: np.zeros((n, 1), np.float32))
    _stop_after(1.2)
    meta = recorder.record("mic", "mute")
    assert any("belum ada suara" in e for e in meta["events"])
