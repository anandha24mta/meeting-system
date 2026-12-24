"""Rekaman selesai → job antrean. Dipakai CLI, tombol, dan pemulihan."""
from __future__ import annotations

import sys

from . import config, indexmd, paths, queuer, session


def submit_recording(job_id: str, source: str, meta: dict, created_at: str | None) -> dict:
    """Antrekan rekaman lalu tutup sesi — urutan ini disengaja: bila proses mati
    di tengah, sesi masih ada dan rekaman ditawarkan untuk dipulihkan."""
    data = paths.home() / "data"
    wavs = [w.relative_to(data).as_posix() for w in meta["wav_paths"]]
    job = {
        "id": job_id,
        "created_at": created_at,
        "source": source,
        "audio": f"recordings/{job_id}.flac",  # target; worker isi setelah finalisasi
        "wav": wavs[0] if len(wavs) == 1 else wavs,
        "original_path": None,
        "needs_finalization": True,
        "duration_sec": meta["duration_sec"],
        "device": meta["device"],
        "events": meta.get("events", []),
        "model": config.load()["model"],
        "status": "pending",
    }
    queuer.enqueue(job)
    try:
        session.finish()
    except session.SessionActiveError:
        pass  # file sesi sudah hilang; job tetap aman di antrean
    add_index_row(job)
    queuer.spawn_worker()
    return job


def add_index_row(job: dict) -> None:
    """INDEX.md hanya daftar baca — gagal menulisnya tidak membatalkan job."""
    dur = job.get("duration_sec")
    try:
        indexmd.upsert({
            "id": job["id"],
            "tanggal": (job.get("created_at") or "").replace("T", " "),
            "durasi": indexmd.fmt_duration(dur) if dur else "-",
            "status": "pending",
            "path": f"data/output/{job['id']}/transcript.md",
        })
    except Exception as e:
        print(f"INDEX.md tidak terbarui: {e}", file=sys.stderr)
