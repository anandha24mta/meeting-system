"""Deteksi & pemulihan sesi yatim (crash/force-quit): WAV utuh → tawarkan finalisasi
atau simpan ke discarded/ (tidak pernah hapus diam-diam).

WAV kandidat TIDAK diambil dari meta["wav_paths"] saja — producer (cli.cmd_record,
button) selalu menulis `wav_paths: []` karena file session tidak pernah di-update
selama rekaman. Kandidat diglob dari tmp/ (id_mic/id_sys) lalu di-union dgn
wav_paths agar shape lama tetap jalan. Jalur confirmed failure-safe: gagal pun
session file dihapus & WAV dipindah ke discarded/ — tool tidak pernah wedged."""
from __future__ import annotations

import shutil
from pathlib import Path

from . import config, finalizer, indexmd, media, paths, queuer, session


def find_orphans() -> list[dict]:
    """Sesi yatim = session file dgn PID mati. WAV dicocokkan saat recovery."""
    orphan = session.orphaned()
    if orphan:
        return [orphan]
    return []


def offer_recovery(ui_confirm) -> dict | None:
    orphans = find_orphans()
    if not orphans:
        return None
    meta = orphans[0]
    cands = _wav_paths(meta)
    dur = _frames(cands, str(meta.get("id", ""))) / 16000  # hitung SEBELUM finalize — finalize menghapus WAV
    durasi = indexmd.fmt_duration(dur)
    msg = (
        f"Ditemukan rekaman yatim dari sesi yang tidak selesai (id {meta['id']}, "
        f"mulai {meta.get('started_at')}, ≈{durasi}). Finalisasi & transkripsi sekarang? "
        f"[y/N]"
    )
    if not ui_confirm(msg):
        # tolak → pindahkan ke discarded/, JANGAN hapus
        _discard(cands)
        paths.session_file().unlink(missing_ok=True)
        return None

    wavs = [w for w in cands if w.exists()]
    try:
        if not wavs:
            raise finalizer.FinalizeError("tidak ada WAV input")
        cfg = config.load()
        aac = False
        if media.wants_aac(cfg) and shutil.which("ffmpeg"):
            try:
                final = media.encode_recording_aac(wavs, meta["id"], cfg)
                aac = True
            except Exception:
                final = finalizer.finalize(wavs, meta["id"])
        else:
            final = finalizer.finalize(wavs, meta["id"])
        job = {
            "id": meta["id"],
            "created_at": meta.get("started_at") or "unknown",
            "source": meta.get("source", "mic"),
            "audio": str(final.relative_to(paths.home() / "data")),
            "wav": None,
            "original_path": None,
            "needs_finalization": False,
            "duration_sec": dur,
            "device": meta.get("device"),
            "model": _current_model(),
            "status": "pending",
        }
        if aac:
            job["codec"] = "aac"
            job["container"] = media.container_for(cfg)
            job["vbr"] = True
        queuer.enqueue(job)
        indexmd.upsert(
            {
                "id": job["id"],
                "tanggal": (job["created_at"] or "").replace("T", " "),
                "durasi": indexmd.fmt_duration(job["duration_sec"]),
                "status": "pending",
                "path": f"data/output/{job['id']}/transcript.md",
            }
        )
    except Exception as e:
        # gagal finalize/enqueue → JANGAN wedge: selamatkan WAV ke discarded/
        # (tidak pernah hapus), hapus session file, laporkan via return None.
        _discard([w for w in cands if w.exists()])
        paths.session_file().unlink(missing_ok=True)
        print(f"gagal memulihkan sesi yatim {meta['id']}: {e}", file=_stderr())
        return None
    paths.session_file().unlink(missing_ok=True)
    queuer.spawn_worker()
    return job


def _stderr():
    import sys

    return sys.stderr


def _discard(cands: list[Path]) -> None:
    """Pindahkan WAV kandidat ke tmp/discarded/ — tidak pernah hapus."""
    disc = paths.tmp_dir() / "discarded"
    disc.mkdir(parents=True, exist_ok=True)
    for w in cands:
        if w.exists():
            shutil.move(str(w), disc / w.name)


def _wav_paths(meta: dict) -> list[Path]:
    """Urutan: segmen terurut per sumber (mic lalu sys) > wav legacy >
    wav_paths session. Segmen yatim yang tidak di-manifest tetap ikut via glob."""
    from . import recorder

    out: list[Path] = []
    tmp = paths.tmp_dir()
    jid = str(meta.get("id", ""))
    for suf in ("_mic", "_sys"):
        # Eksklusif per sumber: segmen menang; legacy lama hanya bila tak ada.
        segs = recorder.segments_of(tmp / f"{jid}{suf}")
        if segs:
            out.extend(segs)
            continue
        legacy = tmp / f"{jid}{suf}.wav"
        if legacy.exists():
            out.append(legacy)
    for w in meta.get("wav_paths", []) or []:
        p = Path(w)
        p = p if p.is_absolute() else paths.home() / "data" / w
        # Jangan dobel-hitung file sumber yang sudah tercakup di atas.
        if p not in out and not (
            p.name.startswith(f"{jid}_mic") or p.name.startswith(f"{jid}_sys")
        ):
            out.append(p)
    return out


def _frames(cands: list[Path], job_id: str = "") -> int:
    """Total frame jalur terpanjang per sumber (bukan jumlah semua file).

    Klasifikasi pakai prefix persis `<id>_mic`/`<id>_sys` agar ID yang
    kebetulan mengandung _mic/_sys tidak dobel dihitung."""
    from . import recorder

    jid = job_id
    mic = [p for p in cands if jid and p.name.startswith(f"{jid}_mic")]
    sys_ = [p for p in cands if jid and p.name.startswith(f"{jid}_sys")]
    other = [p for p in cands if p not in mic and p not in sys_]
    parts = [
        recorder._total_frames(mic) if mic else 0,
        recorder._total_frames(sys_) if sys_ else 0,
        max((recorder._frames_of(p) for p in other), default=0),
    ]
    return max(parts)


def _current_model() -> str:
    from . import config

    return config.load().get("model", "gemini-3.5-flash-lite")
