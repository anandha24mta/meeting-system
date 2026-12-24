"""Rekam mic (sounddevice) / loopback (soundcard) / keduanya → WAV incremental 16k.
Backend di-import lazy; stop-flag file = sinyal stop lintas proses (CLI & tombol)."""
from __future__ import annotations

import json
import shutil
import threading
import time
from pathlib import Path

import numpy as np
import soundfile as sf

from . import config, paths, session

SAMPLE_RATE = 16000
BYTES_PER_HOUR_MONO_16BIT = 115 * 1024 * 1024  # ≈ 32 kB/s
DEFAULT_FLUSH_INTERVAL_SEC = 5.0
DEFAULT_SEGMENT_SEC = 60.0
SEGMENT_INDEX_SUFFIX = "_seg"


class RecorderError(RuntimeError):
    pass


def check_disk(wav_dir: Path, est_hours: float, streams: int) -> None:
    free = shutil.disk_usage(wav_dir).free
    need = BYTES_PER_HOUR_MONO_16BIT * streams * max(est_hours, 0.1)
    if free < need:
        raise RecorderError(
            f"ruang disk tidak cukup: butuh ≈{int(need / 1024 / 1024)} MB, "
            f"tersedia {int(free / 1024 / 1024)} MB. Kosongkan disk atau pakai durasi lebih pendek."
        )


def _writer(path: Path) -> sf.SoundFile:
    path.parent.mkdir(parents=True, exist_ok=True)
    return sf.SoundFile(str(path), mode="w", samplerate=SAMPLE_RATE,
                        channels=1, subtype="PCM_16", format="WAV")


class _Stop(Exception):
    pass


class _TimedWriter:
    """Flush maksimal sekali per interval; final flush tetap di finally."""

    def __init__(self, handle, interval: float) -> None:
        self.handle = handle
        self.interval = max(0.0, float(interval))
        self.last = time.monotonic()

    def write(self, data) -> None:
        self.handle.write(data)
        if time.monotonic() - self.last >= self.interval:
            self.flush()

    def flush(self) -> None:
        self.handle.flush()
        self.last = time.monotonic()


class _SegmentedWriter:
    """OBS-style segmented WAV: rotate file tiap segmen agar crash hanya
    kehilangan segmen yang sedang ditulis; segmen selesai terkunci utuh.

    Layout: <base> = <id>_mic — segmen: <id>_mic_000.wav, _001.wav, ...
    Manifest JSON <id>_mic_segments.json ditulis atomik tiap rotasi."""

    def __init__(self, base: Path, segment_sec: float) -> None:
        self.base = base
        self.segment_sec = max(0.05, float(segment_sec))
        self.segments: list[Path] = []
        self.index = -1
        self._handle = None
        self._seg_start = 0.0
        self._seg_frames = 0
        self._writer: _TimedWriter | None = None
        self.frames = 0
        self._closed = False
        self.close_error: Exception | None = None
        self._purge_stale()
        self.open_next()

    def _purge_stale(self) -> None:
        """ID job beresolusi menit: segmen job lama dengan base sama tidak boleh
        ikut tersambung (dan terhapus) oleh job baru.

        JANGAN unlink — pindahkan ke tmp/discarded/ (tidak pernah hapus). Bila
        base dipakai job yang masih antre/proses, abort rekam agar audio job
        itu tidak tertimpa."""
        try:
            from . import queuer as _queuer

            job_id = self.base.name.rsplit("_", 1)[0]
            busy = any(
                p.stem.split(".")[0] == job_id
                for sub in ("pending",)
                for p in paths.queue_dir(sub).glob(f"{job_id}*.json*")
            )
        except Exception:
            busy = False
        if busy:
            raise RecorderError(
                f"job {job_id!r} masih di antrean — segmennya tidak boleh "
                "ditimpa. Tunggu job selesai atau pakai --name lain."
            )
        disc = self.base.parent / "discarded"
        for pattern in (f"{self.base.name}_*.wav", f"{self.base.name}_segments.json*"):
            for p in self.base.parent.glob(pattern):
                try:
                    disc.mkdir(parents=True, exist_ok=True)
                    target = disc / p.name
                    if target.exists():
                        target = target.with_name(
                            f"{target.stem}-{int(time.time())}{target.suffix}"
                        )
                    shutil.move(str(p), str(target))
                except OSError as e:
                    # Gagal memindahkan = jangan lanjut (open_next akan menimpa).
                    raise RecorderError(f"gagal mengamankan segmen lama {p.name}: {e}") from e

    @property
    def current(self) -> Path:
        return self.segments[self.index]

    def open_next(self) -> None:
        self.index += 1
        seg = self.base.with_name(f"{self.base.name}_{self.index:03d}.wav")
        handle = _writer(seg)
        self.segments.append(seg)
        self._handle = handle
        self._writer = _TimedWriter(self._handle, _flush_interval())
        self._seg_start = time.monotonic()
        self._seg_frames = 0
        self._write_manifest()

    def write(self, data) -> None:
        view = data
        limit = max(1, int(round(self.segment_sec * SAMPLE_RATE)))
        while len(view) > 0:
            room = limit - self._seg_frames
            if room <= 0:
                self._writer.flush()
                self._handle.close()
                self.open_next()
                continue
            chunk = view[:room]
            self._writer.write(chunk)
            self.frames += len(chunk)
            self._seg_frames += len(chunk)
            view = view[len(chunk):]
            if self._seg_frames >= limit:
                self._writer.flush()
                self._handle.close()
                self.open_next()

    def flush(self) -> None:
        self._writer.flush()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        close_error: Exception | None = None
        try:
            self._writer.flush()
        except Exception as e:
            close_error = e
        try:
            self._handle.close()
        except Exception as e:
            close_error = close_error or e
        # Drop only a trailing EMPTY segment created by rotation — never the
        # sole segment, and never a segment that merely failed to stat.
        tail = self.segments[-1] if len(self.segments) > 1 else None
        if tail is not None:
            try:
                empty = _frames_of(tail) == 0 and tail.stat().st_size <= 1024
            except OSError:
                empty = False
            if empty:
                self.segments.pop()
                tail.unlink(missing_ok=True)
        self._write_manifest()
        self.close_error = close_error

    def _write_manifest(self) -> None:
        try:
            data = {
                "base": self.base.name,
                "segment_sec": self.segment_sec,
                "segments": [p.name for p in self.segments],
            }
            mpath = self.base.with_name(f"{self.base.name}_segments.json")
            tmp = mpath.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(mpath)
        except Exception:
            pass


def _segment_sec() -> float:
    try:
        import math

        value = float(config.load().get("segment_sec", DEFAULT_SEGMENT_SEC))
        if not math.isfinite(value) or value < 1.0:
            return DEFAULT_SEGMENT_SEC
        return min(value, 3600.0)
    except Exception:
        return DEFAULT_SEGMENT_SEC


def _frames_of(wav: Path) -> int:
    try:
        return sf.info(wav).frames
    except Exception:
        return 0


def _total_frames(paths: list[Path]) -> int:
    return sum(_frames_of(p) for p in paths)


def _join_deadline(*threads, timeout: float = 15.0) -> None:
    """Join dengan batas waktu: thread macet (device hang) tidak boleh
    membekukan CLI selamanya."""
    deadline = time.monotonic() + timeout
    for t in threads:
        t.join(timeout=max(0.0, deadline - time.monotonic()))


def segment_sort_key(path: Path) -> int:
    import re

    m = re.search(r"_(\d+)\.wav$", path.name)
    return int(m.group(1)) if m else -1


def segments_of(base: Path) -> list[Path]:
    """Ordered non-empty segment files for a base stem (manifest advisory)."""
    if not base.parent.exists():
        return []
    prefix = f"{base.name}_"
    found = [
        p for p in base.parent.glob(f"{base.name}_*.wav")
        if p.name.removeprefix(prefix).removesuffix(".wav").isdigit()
    ]
    found.sort(key=segment_sort_key)
    keep = [p for p in found if _frames_of(p) > 0]
    return keep


def _flush_interval() -> float:
    try:
        return float(config.load().get("flush_interval_sec", DEFAULT_FLUSH_INTERVAL_SEC))
    except Exception:
        return DEFAULT_FLUSH_INTERVAL_SEC


class _WriteError(_Stop):
    """Disk gagal ditulis — semua stream harus berhenti, bukan coba ulang."""


# Tanpa frame selama ini = device mati diam-diam (PortAudio tidak melapor saat
# USB dicabut: callback hanya berhenti dipanggil).
STALL_SEC = 3.0
RECONNECT_GIVEUP_SEC = 600.0  # device yang pernah hidup: coba sambung selama ini
OPEN_ATTEMPTS = 3             # device yang belum pernah hidup: gagal cepat
START_PAD_SEC = 0.25          # selisih mulai antar-stream yang disamakan
GAP_PAD_SEC = 1.0             # lubang di tengah yang diisi hening
MAX_AHEAD_SEC = 2.0           # data melebihi jam (hening palsu pasca-sleep) dibuang
SUSPEND_JUMP_SEC = 10.0       # lompatan jam = laptop tidur, bukan hening rapat
SPEAKER_CHECK_SEC = 2.0
MIC_SILENT_WARN_SEC = 20.0
MIC_SILENT_PEAK = 0.0005
DISK_CHECK_SEC = 15.0
MIN_FREE_BYTES = 200 * 1024 * 1024


def _print_event(msg: str) -> None:
    import sys

    print(f"[rekam] {msg}", file=sys.stderr, flush=True)


# Hook pemberitahuan saat merekam; tombol melayang menggantinya dengan indikator.
on_event = _print_event


class _Clock:
    """Jam bersama semua stream; waktu saat laptop tidur tidak dihitung."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last = time.monotonic()
        self._skipped = 0.0
        self.origin = self._last

    def now(self) -> float:
        with self._lock:
            t = time.monotonic()
            if t - self._last > SUSPEND_JUMP_SEC:
                self._skipped += t - self._last
            self._last = t
            return t - self._skipped


class _Track:
    """Satu kanal: menjaga jumlah frame tetap sejalan dengan jam bersama."""

    def __init__(self, base: Path, clock: _Clock | None, aligned: bool,
                 events: list[str] | None, label: str) -> None:
        self.clock = clock or _Clock()
        self.aligned = aligned
        self.events = events if events is not None else []
        self.label = label
        self.peak = 0.0
        self.live = False  # pernah menerima frame
        self._origin: float | None = self.clock.origin if aligned else None
        self.writer = _SegmentedWriter(base, _segment_sec())

    def event(self, msg: str) -> None:
        text = f"{self.label}: {msg}"
        self.events.append(text)
        try:
            on_event(text)
        except Exception:
            pass  # indikator gagal tidak boleh mematikan rekaman

    def write(self, data, at: float | None = None) -> None:
        """`at` = jam saat blok selesai ditangkap."""
        n = len(data)
        if n == 0:
            return
        at = self.clock.now() if at is None else at
        if self._origin is None:
            self._origin = at - n / SAMPLE_RATE
        behind = int((at - self._origin) * SAMPLE_RATE) - (self.writer.frames + n)
        limit = GAP_PAD_SEC if self.live else START_PAD_SEC
        try:
            if behind > limit * SAMPLE_RATE:
                self._pad(behind)
            elif behind < -MAX_AHEAD_SEC * SAMPLE_RATE:
                return
            self.writer.write(data)
        except Exception as e:  # disk penuh dll: jangan mati diam-diam
            raise _WriteError(f"{self.label} write error: {e}") from e
        self.live = True
        self.peak = max(self.peak, float(np.abs(data).max()))

    def _pad(self, frames: int) -> None:
        while frames > 0:
            n = min(frames, SAMPLE_RATE)
            self.writer.write(np.zeros((n, 1), dtype=np.float32))
            frames -= n

    def close(self) -> None:
        self.writer.close()

    def check_closed(self) -> None:
        if self.writer.close_error is not None:
            raise _WriteError(
                f"{self.label} write error saat menutup segmen: {self.writer.close_error}"
            )

    @property
    def seconds(self) -> float:
        return self.writer.frames / SAMPLE_RATE


def _pause(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not session.stop_requested() and time.monotonic() < deadline:
        time.sleep(0.2)


def _run_with_reconnect(track: _Track, capture) -> None:
    """Jalankan `capture()` sampai stop; device yang putus dibuka ulang.

    `capture` kembali normal = stop diminta. Exception = device bermasalah."""
    failing_since: float | None = None
    attempts = 0
    while True:
        frames_before = track.writer.frames
        try:
            capture(attempts)
            return
        except _WriteError:
            raise
        except Exception as e:
            now = time.monotonic()
            if track.writer.frames > frames_before or failing_since is None:
                failing_since, attempts = now, 0
                if track.live:
                    track.event(f"terputus ({e}) — mencoba menyambung ulang")
            attempts += 1
            give_up = (
                now - failing_since >= RECONNECT_GIVEUP_SEC if track.live
                else attempts >= OPEN_ATTEMPTS
            )
            if give_up or session.stop_requested():
                raise _Stop(f"{track.label} device error: {e}") from e
        _pause(min(5.0, 0.5 * attempts))


def _record_mic(job_id: str, wav: Path, mic_device: str | None,
                clock: _Clock | None = None, aligned: bool = False,
                events: list[str] | None = None) -> float:
    """sounddevice; return durasi detik. Raise _Stop bila device hilang.

    Callback PortAudio hanya menaruh blok di antrean — I/O disk di callback
    realtime membuat audio terlewat saat disk lambat."""
    import queue

    import sounddevice as sd

    track = _Track(wav, clock, aligned, events, "mic")
    started = track.clock.now()
    warned = [False]

    def capture(attempt: int) -> None:
        blocks: queue.SimpleQueue = queue.SimpleQueue()
        device = mic_device
        if attempt:
            _refresh_portaudio(sd)  # daftar device PortAudio beku sejak init
            if mic_device is not None and attempt >= 2:
                device = None  # mic pilihan hilang: lebih baik mic default daripada kosong

        def callback(indata, frame_count, time_info, status):
            blocks.put((track.clock.now(), indata.copy()))

        def drain() -> bool:
            got = False
            while True:
                try:
                    at, data = blocks.get_nowait()
                except queue.Empty:
                    return got
                track.write(data, at)
                got = True

        try:
            with sd.InputStream(
                samplerate=SAMPLE_RATE, channels=1, dtype="float32",
                callback=callback, device=device,
            ) as stream:
                stream.start()
                if attempt:
                    track.event("tersambung lagi" + (
                        " (memakai mic default)" if device != mic_device else ""))
                last = time.monotonic()
                while True:
                    stopping = session.stop_requested()
                    if drain():
                        last = time.monotonic()
                    elif time.monotonic() - last > STALL_SEC:
                        raise RuntimeError(f"tidak ada audio selama {STALL_SEC:.0f} detik")
                    if stopping:
                        break
                    if (not warned[0]
                            and track.clock.now() - started > MIC_SILENT_WARN_SEC):
                        warned[0] = True
                        if track.peak < MIC_SILENT_PEAK:
                            track.event(
                                "belum ada suara tertangkap — cek mute, izin "
                                "mikrofon Windows, atau `meeting devices`")
                    time.sleep(0.2)
        finally:
            drain()  # termasuk blok terakhir yang datang saat stream ditutup

    try:
        _run_with_reconnect(track, capture)
    finally:
        track.close()
    track.check_closed()
    return track.seconds


def _refresh_portaudio(sd) -> None:
    try:
        sd._terminate()
        sd._initialize()
    except Exception:
        pass


def _record_sys(job_id: str, wav: Path, clock: _Clock | None = None,
                aligned: bool = False, events: list[str] | None = None) -> float:
    """soundcard WASAPI loopback; return durasi detik.

    Mengikuti speaker default: headset yang dicolok di tengah rapat memindahkan
    suara ke device lain, dan loopback device lama hanya berisi hening."""
    import soundcard as sc

    blocksize = 8000
    track = _Track(wav, clock, aligned, events, "loopback")

    def speaker_id(spk):
        return getattr(spk, "id", None) or str(spk.name)

    def capture(attempt: int) -> None:
        while True:
            spk = sc.default_speaker()
            current = speaker_id(spk)
            mic = sc.get_microphone(id=current, include_loopback=True)
            with mic.recorder(samplerate=SAMPLE_RATE, blocksize=blocksize,
                              channels=1, exclusive_mode=False) as rec:
                if attempt:
                    track.event("tersambung lagi")
                    attempt = 0
                checked = time.monotonic()
                while True:
                    block = rec.record(numframes=blocksize)
                    track.write(np.asarray(block, dtype=np.float32).reshape(-1, 1))
                    if session.stop_requested():
                        return
                    if time.monotonic() - checked >= SPEAKER_CHECK_SEC:
                        checked = time.monotonic()
                        new = sc.default_speaker()
                        if speaker_id(new) != current:
                            track.event(f"speaker default pindah ke {new.name}")
                            break

    try:
        _run_with_reconnect(track, capture)
    finally:
        track.close()
    track.check_closed()
    return track.seconds


class _KeepAwake:
    """Cegah Windows tidur otomatis selama merekam (tutup lid tetap tidur)."""

    ES_CONTINUOUS = 0x80000000
    ES_SYSTEM_REQUIRED = 0x00000001

    def _set(self, flags: int) -> None:
        import sys

        if sys.platform != "win32":
            return
        try:
            import ctypes

            ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags))
        except Exception:
            pass

    def __enter__(self):
        self._set(self.ES_CONTINUOUS | self.ES_SYSTEM_REQUIRED)
        return self

    def __exit__(self, *exc) -> None:
        self._set(self.ES_CONTINUOUS)


def _disk_low(where: Path) -> bool:
    try:
        return shutil.disk_usage(where).free < MIN_FREE_BYTES
    except OSError:
        return False


def _loopback_name() -> str:
    import sys

    try:
        return f"{sys.modules['soundcard'].default_speaker().name} loopback"
    except Exception:
        return "loopback"


def record(source: str, job_id: str, mic_device: str | None = None) -> dict:
    """Rekam hingga stop-flag. Return meta utk session/CLI.

    Tiap stream berjalan di thread sendiri dengan jam bersama. Stream yang mati
    permanen tidak menghentikan stream lain — hanya gagal tulis yang menghentikan
    semuanya."""
    if source not in ("mic", "sys", "both"):
        raise RecorderError(f"sumber tidak dikenal: {source!r} (mic|sys|both)")
    paths.ensure_dirs()
    tmp = paths.tmp_dir()
    clock = _Clock()
    aligned = source == "both"
    events: list[str] = []
    errs: list[Exception] = []
    bases = [tmp / f"{job_id}_{side}" for side in ("mic", "sys") if source in (side, "both")]

    def run(fn, *args) -> None:
        try:
            fn(*args, clock, aligned, events)
        except Exception as e:  # _Stop, import gagal, dll — dilaporkan lewat meta
            errs.append(e)
            if isinstance(e, _WriteError):
                session.request_stop()

    threads = []
    if source in ("mic", "both"):
        threads.append(threading.Thread(
            target=run, args=(_record_mic, job_id, tmp / f"{job_id}_mic", mic_device), daemon=True))
    if source in ("sys", "both"):
        threads.append(threading.Thread(
            target=run, args=(_record_sys, job_id, tmp / f"{job_id}_sys"), daemon=True))

    with _KeepAwake():
        for t in threads:
            t.start()
        try:
            reported = 0
            disk_checked = time.monotonic()
            while any(t.is_alive() for t in threads) and not session.stop_requested():
                clock.now()  # detak: membedakan laptop tidur dari device macet
                if len(errs) > reported:
                    reported = len(errs)
                    if any(t.is_alive() for t in threads):
                        on_event(f"{errs[-1]} — stream lain tetap direkam")
                if time.monotonic() - disk_checked > DISK_CHECK_SEC:
                    disk_checked = time.monotonic()
                    if _disk_low(tmp):
                        events.append("disk hampir penuh — rekaman dihentikan")
                        on_event(events[-1])
                        session.request_stop()
                time.sleep(0.2)
        except KeyboardInterrupt:
            session.request_stop()
            _join_deadline(*threads)
            raise
        _join_deadline(*threads)

    # Error yang bukan masalah device (mis. RecorderError) tanpa audio sama
    # sekali harus terlihat pemanggil, bukan jadi "tidak ada audio".
    wavs = [w for base in bases for w in segments_of(base)]
    if not wavs and errs and not isinstance(errs[0], _Stop):
        raise errs[0]

    stuck = any(t.is_alive() for t in threads)
    device = "mic default" if source == "both" else (
        mic_device or "mic default" if source == "mic" else "")
    if errs:
        device = "; ".join(str(e) for e in errs)
    elif source == "sys":
        device = _loopback_name()
    if stuck:
        device = f"{device}; stream belum berhenti saat snapshot"
    sides = [_total_frames(segments_of(base)) for base in bases]
    return {
        "duration_sec": max(sides) / SAMPLE_RATE,
        "wav_paths": wavs,
        "segments": wavs,
        "device": device,
        "device_lost": bool(errs) or stuck,
        "events": events,
    }
