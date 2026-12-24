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
import traceback
from datetime import datetime
from pathlib import Path

from . import config, finalizer, indexmd, lock, media, paths, resources, session
from .providers import _is_spend_cap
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


MAX_UNEXPECTED_ERRORS = 3
TRANSIENT_CODES = {408, 500, 502, 503, 504}


def _owner_path(processing: Path) -> Path:
    return Path(str(processing) + ".owner")


def _write_owner(processing: Path, started: float | None = None) -> None:
    owner = _owner_path(processing)
    tmp = owner.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({**session.process_identity(), "ts": time.time(),
                    "started": started or time.time()}),
        encoding="utf-8",
    )
    os.replace(tmp, owner)


def _start_heartbeat(processing: Path):
    stop = threading.Event()
    started = time.time()

    def beat():
        while not stop.wait(HEARTBEAT_INTERVAL_SEC):
            try:
                _write_owner(processing, started)
            except OSError:
                continue  # file sedang dibaca proses lain (Windows): coba lagi nanti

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
            session.process_alive(owner)
            and time.time() - float(owner["ts"]) < HEARTBEAT_STALE_SEC
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _write_last_error(message: str) -> None:
    target = paths.home() / "data" / "worker.last_error"
    with lock.FileLock(paths.home() / "data" / "last_error.lock"):
        target.write_text(message, encoding="utf-8")


def _to_rate_limited(e: Exception) -> bool:
    code = getattr(e, "code", None)
    if code == 429 or "429" in str(e) or "quota" in str(e).lower():
        return True
    return isinstance(e, RateLimitedError)


def _is_transient(e: Exception) -> bool:
    """Server kelebihan beban / jaringan putus: pulih sendiri dalam menit."""
    if getattr(e, "code", None) in TRANSIENT_CODES:
        return True
    return isinstance(e, (ConnectionError, TimeoutError))


def _should_retry(e: Exception) -> bool:
    return (_to_rate_limited(e) or _is_transient(e)) and not _is_spend_cap(e)


def _save_job(job: dict, dest: Path) -> None:
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(json.dumps(job, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, dest)


def _upsert_index(job: dict, status: str) -> None:
    """INDEX.md hanya daftar baca — gagal menulisnya tidak boleh menggagalkan job."""
    try:
        _write_index_row(job, status)
    except Exception as e:
        _log("warn", f"{job['id']} INDEX.md tidak terbarui: {e}")


def _write_index_row(job: dict, status: str) -> None:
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
    _save_job(job, dest)
    job_path.unlink(missing_ok=True)
    return dest


def _fail_job(job: dict, job_path: Path, err: Exception) -> None:
    """Bawa job ke failed/ dengan bookkeeping lengkap (INDEX + error field). Audio tak disentuh."""
    job["status"] = "failed"
    job["error"] = f"{type(err).__name__}: {err}"
    _upsert_index(job, "failed")
    _move_job(job_path, "failed", job)
    _log("error", f"{job['id']} failed: {job['error']}")


def _data_rel(p: Path) -> str:
    """Path relatif data/ dengan '/' — job sama di Windows dan WSL."""
    return p.relative_to(paths.home() / "data").as_posix()


def _drop_temp_source(job: dict) -> None:
    """Salinan sementara dari file sumber tidak berguna lagi setelah transkrip
    jadi (ratusan MB per video); file asli milik user tetap ada."""
    original = job.get("original_path")
    audio = Path(job.get("audio") or "")
    if not original or audio.parent != paths.tmp_dir() or not Path(original).exists():
        return
    try:
        audio.unlink(missing_ok=True)
    except OSError:
        return
    job["audio"] = original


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
            finished = (
                None if all(w.exists() for w in wavs) else finalizer.existing_output(job)
            )
            if finished is not None:
                job["audio"] = _data_rel(finished)
            elif media.wants_aac(cfg) and shutil.which("ffmpeg"):
                # langsung WAV → m4a/AAC, tanpa FLAC perantara
                try:
                    out = media.encode_recording_aac(wavs, job["id"], cfg)
                except Exception as e:
                    _log("warn", f"{job['id']} AAC gagal ({e}); memakai FLAC")
                    out = finalizer.finalize(
                        wavs, job["id"], {"codec": "flac", "quality": "archive"}
                    )  # fallback lossless aman
                    job["audio"] = _data_rel(out)
                else:
                    channels = min(2, max(1, len(finalizer.group_channels(wavs))))
                    job["audio"] = _data_rel(out)
                    job["codec"] = "aac"
                    job["container"] = media.container_for(cfg)
                    job["bitrate"] = media.aac_bitrate(channels)
                    job["vbr"] = True
                    job["vfr"] = False
            else:
                final = finalizer.finalize(wavs, job["id"])
                job["audio"] = _data_rel(final)
        except Exception as e:
            _fail_job(job, job_path, e)
            return
        job["needs_finalization"] = False
        # WAV sudah tidak ada: simpan sekarang, sebelum transkripsi yang bisa
        # berhenti kapan saja (API key salah, proses mati).
        _save_job(job, job_path)

    _upsert_index(job, "pending")

    last_err: Exception | None = None
    for attempt in range(len(BACKOFF_SCHEDULE) + 1):
        try:
            transcribe_audio(finalizer.resolve_audio(job), job)
            _upsert_index(job, "done")
            job["status"] = "done"
            _drop_temp_source(job)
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
            retryable = _should_retry(e)
        except Exception as e:  # network, unexpected
            last_err = RateLimitedError(str(e)) if _to_rate_limited(e) else e
            retryable = _should_retry(e)

        if not retryable:
            break  # error permanen → langsung failed
        if attempt < len(BACKOFF_SCHEDULE):
            _log("warn", f"{job['id']} attempt {attempt + 1} gagal ({last_err}); backoff")
            time.sleep(BACKOFF_SCHEDULE[attempt])

    assert last_err is not None
    _fail_job(job, job_path, last_err)


def _claim_next() -> Path | None:
    """Klaim job tertua secara atomik; job yang direbut worker lain dilewati."""
    for src in sorted(paths.queue_dir("pending").glob("*.json")):
        processing = src.with_name(src.name + ".processing")
        try:
            os.utime(src)  # segarkan masa tenggang klaim sebelum sidecar .owner ada
            os.replace(src, processing)
        except OSError:
            continue
        return processing
    return None


def reclaim_processing() -> int:
    """Kembalikan *.json.processing yang tidak punya owner hidup ke pending.

    Job yang sedang diproses worker lain dilindungi sidecar .owner (PID + ts).
    File tanpa sidecar dianggap yatim — kasus worker lama yang mati mendadak."""
    n = 0
    for f in paths.queue_dir("pending").glob("*.processing"):
        if _owner_alive(f):
            continue
        try:
            os.replace(f, f.with_name(f.name[: -len(".processing")]))
        except OSError:
            continue  # worker lain lebih dulu mengambilnya
        _owner_path(f).unlink(missing_ok=True)
        _log("info", f"reclaim {f.name} → pending (owner mati/stale)")
        n += 1
    return n


def _release(processing: Path) -> None:
    os.replace(processing, processing.with_name(processing.name[: -len(".processing")]))


def _handle_unexpected(processing: Path, job: dict | None, err: Exception) -> None:
    """Error di luar jalur normal: ulangi beberapa kali, lalu singkirkan job agar
    tidak menahan antrean di belakangnya."""
    name = processing.name[: -len(".json.processing")]
    _log("error", f"job {name} error tak terduga: {type(err).__name__}: {err}")
    if job is None:  # JSON rusak — tidak akan pernah terbaca
        os.replace(processing, paths.queue_dir("failed") / f"{name}.json.corrupt")
        return
    job["unexpected_errors"] = int(job.get("unexpected_errors", 0)) + 1
    if job["unexpected_errors"] >= MAX_UNEXPECTED_ERRORS:
        job.pop("unexpected_errors")
        _fail_job(job, processing, err)
        return
    _save_job(job, processing)
    _release(processing)
    time.sleep(1.0)


def run_once() -> bool:
    """Proses satu job. Return False bila antrian kosong."""
    processing = _claim_next()
    if processing is None:
        return False
    try:
        _write_owner(processing)
    except OSError:
        pass  # heartbeat menulisnya lagi; masa tenggang klaim melindungi sementara
    stop_heartbeat = _start_heartbeat(processing)
    job: dict | None = None
    try:
        try:
            job = json.loads(processing.read_text(encoding="utf-8"))
            if not isinstance(job, dict) or "id" not in job:
                job = None
                raise ValueError("isi job tidak valid")
        except ValueError as e:
            _handle_unexpected(processing, None, e)
            return True
        process(job, processing)
    except FatalWorkerError:
        _release(processing)  # job kembali antre; jalan lagi setelah key diperbaiki
        raise
    except Exception as e:
        _handle_unexpected(processing, job, e)
    finally:
        stop_heartbeat()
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
    except Exception:
        # stderr worker dibuang — tanpa ini crash tidak meninggalkan jejak
        _log("error", f"worker crash: {traceback.format_exc()}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
