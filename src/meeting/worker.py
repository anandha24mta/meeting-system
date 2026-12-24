"""Worker background: FIFO, kepemilikan per job, finalisasi → transkripsi → done/failed.
Di-spawn detached oleh queuer; exit saat antrian kosong — tidak ada proses menetap."""
from __future__ import annotations

import gc
import json
import os
import shutil
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from . import config, finalizer, indexmd, lock, media, paths, resources
from .transcribe import TranscribeError, transcribe_audio  # nama di-import agar test dapat monkeypatch worker.transcribe_audio

BACKOFF_SCHEDULE = (60.0, 300.0)  # 429: 60s lalu 5 menit, maks 2 retry
HEARTBEAT_INTERVAL_SEC = 30.0
HEARTBEAT_STALE_SEC = 900.0
CLAIM_GRACE_SEC = 10.0


class RateLimitedError(RuntimeError):
    """429 / quota dari Gemini."""


class FatalWorkerError(RuntimeError):
    """Error yang mematikan worker (bukan job): API key invalid dll."""


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _log(level: str, msg: str) -> None:
    line = f"{_now()} [{level}] {msg}\n"
    log = paths.worker_log()
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as f:
        f.write(line)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        # os.kill(pid, 0) di Windows = CTRL_C_EVENT (bukan probe!) — pakai Win32 API.
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True  # EPERM di POSIX = proses ada, milik user lain
    except OSError:
        return False


def _owner_path(processing: Path) -> Path:
    return Path(str(processing) + ".owner")


def _write_owner(processing: Path) -> None:
    owner = _owner_path(processing)
    tmp = owner.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"pid": os.getpid(), "ts": time.time()}), encoding="utf-8"
    )
    os.replace(tmp, owner)


def _start_heartbeat(processing: Path):
    stop = threading.Event()

    def beat():
        while not stop.wait(HEARTBEAT_INTERVAL_SEC):
            try:
                _write_owner(processing)
            except OSError:
                return

    thread = threading.Thread(target=beat, daemon=True)
    thread.start()

    def finish():
        stop.set()
        thread.join(timeout=1.0)
        _owner_path(processing).unlink(missing_ok=True)

    return finish


def _owner_alive(processing: Path) -> bool:
    try:
        if time.time() - processing.stat().st_mtime < CLAIM_GRACE_SEC:
            return True
        owner = json.loads(_owner_path(processing).read_text(encoding="utf-8"))
        return (
            _pid_alive(int(owner["pid"]))
            and time.time() - float(owner["ts"]) < HEARTBEAT_STALE_SEC
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _write_last_error(message: str) -> None:
    target = paths.home() / "data" / "worker.last_error"
    with lock.FileLock(paths.home() / "data" / "last_error.lock"):
        target.write_text(message, encoding="utf-8")


def _is_spend_cap(e: Exception) -> bool:
    """Spend-cap bulanan tidak pulih dalam hitungan menit — jangan retry."""
    text = str(e).lower()
    return "spending cap" in text or "resource_exhausted" in text


def _to_rate_limited(e: Exception) -> bool:
    code = getattr(e, "code", None)
    if code == 429 or "429" in str(e) or "quota" in str(e).lower():
        return True
    return isinstance(e, RateLimitedError)


def _upsert_index(job: dict, status: str) -> None:
    dur = job.get("duration_sec")
    indexmd.upsert(
        {
            "id": job["id"],
            "tanggal": (job.get("created_at") or "").replace("T", " "),
            "durasi": indexmd.fmt_duration(dur) if dur else "-",
            "status": status,
            "path": f"data/output/{job['id']}/transcript.md",
        }
    )


def _move_job(job_path: Path, dest_sub: str, job: dict) -> Path:
    job["finished_at"] = _now()
    # nama file tujuan pakai id (bukan job_path.name yang berakhiran .processing)
    dest = paths.queue_dir(dest_sub) / f"{job['id']}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(job, indent=2, ensure_ascii=False), encoding="utf-8")
    job_path.unlink(missing_ok=True)
    return dest


def _fail_job(job: dict, job_path: Path, err: Exception) -> None:
    """Bawa job ke failed/ dengan bookkeeping lengkap (INDEX + error field). Audio tak disentuh."""
    job["status"] = "failed"
    job["error"] = f"{type(err).__name__}: {err}"
    _upsert_index(job, "failed")
    _move_job(job_path, "failed", job)
    _log("error", f"{job['id']} failed: {job['error']}")


def process(job: dict, job_path: Path) -> None:
    """Satu job: finalisasi (bila perlu) → transkripsi (dengan retry 429) → done/failed."""
    if job.get("needs_finalization"):
        # wav bisa string (mic/sys) atau list (both)
        raw = job["wav"]
        wav_list = [raw] if isinstance(raw, str) else list(raw)
        wavs = [
            Path(w) if Path(w).is_absolute() else paths.home() / "data" / w
            for w in wav_list
        ]
        cfg = config.load()
        try:
            if media.wants_aac(cfg) and shutil.which("ffmpeg"):
                # langsung WAV → m4a/AAC, tanpa FLAC perantara
                try:
                    out = media.encode_recording_aac(wavs, job["id"], cfg)
                except Exception:
                    out = finalizer.finalize(
                        wavs, job["id"], {"codec": "flac", "quality": "archive"}
                    )  # fallback lossless aman
                    job["audio"] = str(out.relative_to(paths.home() / "data"))
                else:
                    channels = min(2, max(1, len(finalizer.group_channels(wavs))))
                    job["audio"] = str(out.relative_to(paths.home() / "data"))
                    job["codec"] = "aac"
                    job["container"] = media.container_for(cfg)
                    job["bitrate"] = media.aac_bitrate(channels)
                    job["vbr"] = True
                    job["vfr"] = False
            else:
                final = finalizer.finalize(wavs, job["id"])
                job["audio"] = str(final.relative_to(paths.home() / "data"))
        except Exception as e:
            _fail_job(job, job_path, e)
            return
        job["needs_finalization"] = False

    _upsert_index(job, "pending")

    last_err: Exception | None = None
    for attempt in range(len(BACKOFF_SCHEDULE) + 1):
        try:
            transcribe_audio(finalizer.resolve_audio(job), job)
            _upsert_index(job, "done")
            job["status"] = "done"
            _move_job(job_path, "done", job)
            _log("info", f"{job['id']} done")
            return
        except FatalWorkerError as e:
            _write_last_error(str(e))
            _log("error", f"{job['id']} fatal: {e}")
            raise
        except TranscribeError as e:
            if str(e).startswith("API key"):
                # key invalid = fatal worker, bukan job failure
                fe = FatalWorkerError(str(e))
                _write_last_error(str(fe))
                _log("error", f"{job['id']} fatal: {fe}")
                raise fe from e
            last_err = e
            retryable = _to_rate_limited(e) and not _is_spend_cap(e)
        except Exception as e:  # network, unexpected
            last_err = RateLimitedError(str(e)) if _to_rate_limited(e) else e
            retryable = _to_rate_limited(e) and not _is_spend_cap(e)

        if not retryable:
            break  # error non-429 → langsung failed (spec: tidak ada backoff)
        if attempt < len(BACKOFF_SCHEDULE):
            _log("warn", f"{job['id']} attempt {attempt + 1} gagal ({last_err}); backoff")
            time.sleep(BACKOFF_SCHEDULE[attempt])

    assert last_err is not None
    _fail_job(job, job_path, last_err)


def _oldest_pending() -> Path | None:
    pend = sorted(paths.queue_dir("pending").glob("*.json"))
    return pend[0] if pend else None


def reclaim_processing() -> int:
    """Kembalikan *.json.processing yang tidak punya owner hidup ke pending.

    Job yang sedang diproses worker lain dilindungi sidecar .owner (PID + ts).
    File tanpa sidecar dianggap yatim — kasus worker lama yang mati mendadak."""
    n = 0
    for f in paths.queue_dir("pending").glob("*.processing"):
        if _owner_alive(f):
            continue
        os.replace(f, f.with_name(f.name[: -len(".processing")]))
        _owner_path(f).unlink(missing_ok=True)
        _log("info", f"reclaim {f.name} → pending (owner mati/stale)")
        n += 1
    return n


def run_once() -> bool:
    """Proses satu job. Return False bila antrian kosong."""
    src = _oldest_pending()
    if src is None:
        return False
    processing = src.with_suffix(".json.processing")
    os.replace(src, processing)  # atomic claim
    _write_owner(processing)
    stop_heartbeat = _start_heartbeat(processing)
    try:
        job = json.loads(processing.read_text(encoding="utf-8"))
        process(job, processing)
    except FatalWorkerError:
        stop_heartbeat()
        # kembalikan job ke pending agar retry setelah key diperbaiki
        os.replace(processing, src)
        raise
    except Exception as e:
        stop_heartbeat()
        _log("error", f"job {src.stem} error tak terduga: {e}")
        os.replace(processing, src)  # job kembali ke pending utk run berikutnya
        time.sleep(1.0)  # jangan tight-loop: error persisten ≠ spin CPU/log tanpa batas
    else:
        stop_heartbeat()
    finally:
        gc.collect()  # lepas array audio antar job — RSS tidak naik seiring antrean
    return True


def main() -> int:
    paths.ensure_dirs()
    resources.apply_thread_limits()
    try:
        reclaim_processing()  # owner mati/stale → pending lagi
        while run_once():
            pass
        # sukses total: hapus error lama agar `meeting status` tak melaporkan
        # "API key invalid" selamanya setelah key diperbaiki
        (paths.home() / "data" / "worker.last_error").unlink(missing_ok=True)
    except FatalWorkerError as e:
        _log("error", f"worker exit fatal: {e}")  # last_error sudah ditulis process()
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
