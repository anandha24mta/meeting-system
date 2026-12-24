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


def _record_mic(job_id: str, wav: Path, mic_device: str | None) -> float:
    """sounddevice blocking stream; return durasi detik. Raise _Stop bila device hilang."""
    import sounddevice as sd

    frames = [0]
    errors: list[Exception] = []

    def callback(indata, frame_count, time_info, status):
        try:
            writer.write(indata.copy())
            frames[0] += frame_count
        except Exception as e:  # disk penuh dll: jangan mati diam-diam
            errors.append(e)
            abort = getattr(sd, "CallbackAbort", None)
            if abort is not None:
                raise abort(str(e)) from e
            raise

    writer = _SegmentedWriter(wav, _segment_sec())
    try:
        with sd.InputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="float32",
            callback=callback, device=mic_device,
        ) as stream:
            stream.start()
            while not session.stop_requested():
                if errors:
                    raise _Stop(f"mic write error: {errors[0]}")
                time.sleep(0.2)
    except (sd.PortAudioError, ValueError) as e:  # ValueError: device hilang dr config
        raise _Stop(f"mic device error: {e}") from e
    finally:
        writer.close()
    if writer.close_error is not None:
        raise _Stop(f"mic write error saat menutup segmen: {writer.close_error}")
    if errors:  # error callback yang sempat lolos sebelum stop flag
        raise _Stop(f"mic write error: {errors[0]}")
    return frames[0] / SAMPLE_RATE


def _record_sys(job_id: str, wav: Path) -> float:
    """soundcard WASAPI loopback; return durasi detik.
    Recorder soundcard bukan iterable — baca blok lewat record(numframes=...) yang blocking."""
    import soundcard as sc

    blocksize = 8000
    spk = sc.default_speaker()
    mic = sc.get_microphone(id=str(spk.name), include_loopback=True)
    writer = _SegmentedWriter(wav, _segment_sec())
    n = 0
    try:
        with mic.recorder(samplerate=SAMPLE_RATE, blocksize=blocksize,
                          channels=1, exclusive_mode=False) as rec:
            while not session.stop_requested():
                block = rec.record(numframes=blocksize)
                writer.write(np.asarray(block, dtype=np.float32).reshape(-1, 1))
                n += len(block)
    except Exception as e:  # termasuk device dicabut
        raise _Stop(f"loopback error: {e}") from e
    finally:
        writer.close()
    if writer.close_error is not None:
        raise _Stop(f"loopback write error saat menutup segmen: {writer.close_error}")
    return n / SAMPLE_RATE


def record(source: str, job_id: str, mic_device: str | None = None) -> dict:
    """Rekam hingga stop-flag. Return meta utk session/CLI."""
    paths.ensure_dirs()
    tmp = paths.tmp_dir()
    device = "mic default"
    lost = False

    if source == "mic":
        base = tmp / f"{job_id}_mic"
        try:
            dur = _record_mic(job_id, base, mic_device)
        except _Stop as e:
            lost = True
            dur = _total_frames(segments_of(base)) / SAMPLE_RATE
            device = str(e)
        if not lost:
            device = mic_device or "mic default"
        wavs = segments_of(base)
    elif source == "sys":
        base = tmp / f"{job_id}_sys"
        try:
            dur = _record_sys(job_id, base)
        except _Stop as e:
            lost = True
            dur = _total_frames(segments_of(base)) / SAMPLE_RATE
            device = str(e)
        if not lost:
            import sys as _s
            if "soundcard" in _s.modules:
                device = f"{_s.modules['soundcard'].default_speaker().name} loopback"
        wavs = segments_of(base)
    elif source == "both":
        base_m = tmp / f"{job_id}_mic"
        base_s = tmp / f"{job_id}_sys"
        errs: list[Exception] = []

        def run_mic():
            try:
                _record_mic(job_id, base_m, mic_device)
            except Exception as e:  # _Stop, disk-full, import gagal — semua berhenti rapi
                errs.append(e)

        def run_sys():
            try:
                _record_sys(job_id, base_s)
            except Exception as e:
                errs.append(e)

        tm = threading.Thread(target=run_mic, daemon=True)
        ts = threading.Thread(target=run_sys, daemon=True)
        tm.start(); ts.start()
        try:
            while (tm.is_alive() or ts.is_alive()) and not session.stop_requested() and not errs:
                time.sleep(0.2)
        except KeyboardInterrupt:
            session.request_stop()
            _join_deadline(tm, ts)
            raise
        if errs:
            lost = True
            session.request_stop()  # satu stream mati → hentikan juga satunya
        _join_deadline(tm, ts)
        mic_segs = segments_of(base_m)
        sys_segs = segments_of(base_s)
        sides = [n for n in (_total_frames(mic_segs), _total_frames(sys_segs)) if n]
        dur = min(sides) / SAMPLE_RATE if sides else 0.0
        wavs = mic_segs + sys_segs
        if tm.is_alive() or ts.is_alive():
            lost = True
            device = f"{device}; stream belum berhenti saat snapshot"
    else:
        raise RecorderError(f"sumber tidak dikenal: {source!r} (mic|sys|both)")

    wavs = [w for w in wavs if w.exists() and _frames_of(w) > 0]
    return {
        "duration_sec": dur,
        "wav_paths": wavs,
        "segments": wavs,
        "device": device,
        "device_lost": lost,
    }
