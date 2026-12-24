"""CLI entry point. Semua perintah tipis — logika di modul domain."""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import codecs, config, devices, indexmd, media, paths, queuer, recorder, recover, session, submit

SUPPORTED_AUDIO = {".mp4", ".mp3", ".m4a", ".flac", ".wav", ".webm", ".ogg", ".opus"}


def _eprint(msg: str) -> None:
    print(msg, file=sys.stderr)


def _ffmpeg_preflight(required: bool) -> str | None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        if required:
            _eprint("Format ini butuh ffmpeg — install dengan: winget install ffmpeg")
        else:
            _eprint("ffmpeg tidak ditemukan — FLAC dipakai; untuk AAC: winget install ffmpeg")
    return ffmpeg


def cmd_record(args) -> int:
    paths.ensure_dirs()  # tmp/ dkk harus ada sebelum check_disk (statvfs butuh path)
    if getattr(args, "max_workers", None) is not None:
        config.update(max_workers=args.max_workers)
    cfg = config.load()
    if media.wants_aac(cfg):
        _ffmpeg_preflight(False)
    source = args.sys and "sys" or args.mic and "mic" or args.both and "both" or cfg["default_source"]
    if args.sys or args.mic or args.both:
        config.update(default_source=source)

    # pemulihan sesi yatim dulu (bila ada) — jangan tumpang tindih
    recover.offer_recovery(ui_confirm=_confirm)

    job_id = queuer.new_record_id(args.name)
    if not queuer.is_valid_id(job_id):
        _eprint(f"nama tidak valid: {job_id!r} (hanya huruf/angka/-/_)")
        return 1

    est_hours = 3.0
    try:
        recorder.check_disk(paths.tmp_dir(), est_hours=est_hours,
                            streams=2 if source == "both" else 1)
    except recorder.RecorderError as e:
        _eprint(str(e))
        return 1

    cfg = config.load()
    try:
        session.start({"source": source, "id": job_id, "wav_paths": [], "device": cfg.get("mic_device") or "default"})
    except session.SessionActiveError as e:
        _eprint(str(e))
        return 1

    started_at = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    print(f"Merekam ({source}) … Ctrl+C untuk stop. Job: {job_id}")
    try:
        meta = recorder.record(source, job_id, mic_device=cfg.get("mic_device"))
    except KeyboardInterrupt:
        # record() sudah menghentikan & menunggu thread stream sebelum meneruskan Ctrl+C.
        session.request_stop()
        meta = _meta_from_disk(job_id, source)

    except Exception as e:
        # Error rekam apa pun (device hilang, RecorderError, dll): jangan
        # meninggalkan session yatim yang memicu prompt pemulihan palsu.
        session.finish()
        _eprint(f"rekam gagal: {type(e).__name__}: {e}")
        return 1

    if not meta["wav_paths"]:
        _eprint("tidak ada audio terekam — sesi dibatalkan")
        session.finish()
        return 1

    if meta.get("device_lost"):
        _eprint(
            "PERINGATAN: satu stream mati sebelum stop — "
            f"rekaman mungkin tidak lengkap ({meta.get('device')})"
        )

    job = submit.submit_recording(job_id, source, meta, started_at)
    print(f"Selesai merekam ({indexmd.fmt_duration(meta['duration_sec'])}). Job antrean: {job['id']}")
    print("Terminal bebas — transkripsi jalan di background. Lihat: meeting status")
    return 0


def cmd_stop(args) -> int:
    """Hentikan rekaman yang berjalan di proses lain (terminal lain / tombol)."""
    act = session.active()
    if not act:
        print("tidak ada rekaman yang berjalan")
        return 0
    session.request_stop()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        now = session.active()
        if not now or now.get("id") != act.get("id"):
            print(f"rekaman dihentikan: {act.get('id')}")
            return 0
        time.sleep(0.2)
    _eprint("rekaman belum berhenti setelah 30 detik — cek jendela perekamnya")
    return 1


def _confirm(msg: str) -> bool:
    try:
        ans = input(f"{msg} ").strip().lower()
    except EOFError:
        return False
    return ans in ("y", "yes", "ya")


def _meta_from_disk(job_id: str, source: str) -> dict:
    """Setelah Ctrl+C: bangun meta dari segmen/WAV yang ada di tmp/.

    Recorder menulis segmen (<id>_mic_000.wav, ...), bukan satu file;
    segmen disambung urut waktu dan durasi dihitung per sumber."""
    suffixes = {"mic": ["_mic"], "sys": ["_sys"], "both": ["_mic", "_sys"]}.get(source, ["_mic", "_sys"])
    wavs: list[Path] = []
    sides: list[int] = []
    for suf in suffixes:
        base = paths.tmp_dir() / f"{job_id}{suf}"
        segs = recorder.segments_of(base)
        if not segs and base.with_suffix(".wav").exists():
            segs = [base.with_suffix(".wav")]
        if segs:
            wavs.extend(segs)
            sides.append(recorder._total_frames(segs))
    dur = (max(sides) if sides else 0) / recorder.SAMPLE_RATE
    return {"duration_sec": dur, "wav_paths": wavs, "device": "unknown", "device_lost": False}


def _aac_passthrough(src: Path, job_id: str, ext: str, cfg: dict) -> tuple[str, dict]:
    """Ambil audionya saja (default) — transkripsi tidak memakai gambar, dan video
    satu jam berukuran ratusan MB. Video hanya ikut disalin (VFR utuh) bila
    `container` di config diisi mp4/mkv secara eksplisit."""
    if not (media.wants_aac(cfg) and ext in media.VIDEO_SOURCE_EXTS):
        return "", {}
    ffmpeg = _ffmpeg_preflight(False)
    if not ffmpeg:
        return "", {}
    container = media.container_for(cfg, source_ext=ext)
    has_video = media.probe_video(
        src, ffprobe=shutil.which("ffprobe"), run=subprocess.run
    )
    if has_video and str(cfg.get("container", "auto")).lower() == "auto":
        container = "m4a"
    copy_video = has_video and container != "m4a"
    paths.ensure_dirs()
    out = paths.tmp_dir() / f"{job_id}_passthrough.{container}"
    copied = None if copy_video else media.copyable_aac_bitrate(
        src, ffprobe=shutil.which("ffprobe"), run=subprocess.run
    )
    if copied:
        argv = ["-y", "-i", str(src), "-map", "0:a:0", "-vn", "-c:a", "copy", str(out)]
    else:
        argv = media.passthrough_argv(src, out, video=copy_video)
    rc = subprocess.run([ffmpeg, *argv], capture_output=True)
    if rc.returncode != 0 or not out.exists():
        out.unlink(missing_ok=True)
        return "", {}
    return str(out.resolve()), {
        "codec": "aac",
        "container": container,
        "bitrate": copied or media.aac_bitrate(1),
        "vbr": True,
        "vfr": copy_video,
        "video_passthrough": copy_video,
    }


def cmd_transcribe(args) -> int:
    if getattr(args, "max_workers", None) is not None:
        config.update(max_workers=args.max_workers)
    src = Path(args.file)
    if not src.exists():
        _eprint(f"file tidak ditemukan: {src}")
        return 1
    ext = src.suffix.lower()
    cfg = config.load()
    stem = re.sub(r"[^A-Za-z0-9_-]", "_", Path(src).stem)[:40]
    job_id = queuer.new_record_id(stem or None)
    if not queuer.is_valid_id(job_id):
        _eprint(f"nama file tidak bisa dijadikan id job: {job_id!r}")
        return 1
    audio_rel: str
    needs_fin = False
    media_meta: dict = {}

    if ext in SUPPORTED_AUDIO:
        audio_rel = str(src.resolve())  # absolut; file asli tak pernah diubah
        passthrough_rel, media_meta = _aac_passthrough(src, job_id, ext, cfg)
        if media_meta:
            audio_rel = passthrough_rel
    else:
        passthrough_rel, media_meta = _aac_passthrough(src, job_id, ext, cfg)
        if media_meta:
            audio_rel = passthrough_rel
        else:
            ffmpeg = _ffmpeg_preflight(True)
            if not ffmpeg:
                return 1
            paths.ensure_dirs()
            out = paths.tmp_dir() / f"{job_id}{ext}.flac"
            rc = subprocess.run(
                [ffmpeg, "-y", "-hwaccel", "none", "-i", str(src),
                 "-ac", "1", "-ar", "16000", "-threads", str(codecs.CPU_THREADS), str(out)],
                capture_output=True, env=codecs.cpu_env(),
            )
            if rc.returncode != 0 or not out.exists():
                _eprint(f"ffmpeg gagal mengonversi {src.name}")
                return 1
            audio_rel = str(out.resolve())

    job = {
        "id": job_id,
        "created_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "source": "file",
        "audio": audio_rel,
        "wav": None,
        "original_path": str(src.resolve()),
        "needs_finalization": needs_fin,
        "duration_sec": None,
        "device": None,
        "model": cfg["model"],
        "status": "pending",
        **media_meta,
    }
    queuer.enqueue(job)
    submit.add_index_row(job)
    queuer.spawn_worker()
    print(f"Job dibuat: {job['id']} — meeting status untuk progres")
    return 0


def _progress_bar(frac: float, width: int = 20) -> str:
    # ASCII-only: konsol Windows cp1252 tidak bisa men-encode blok Unicode.
    filled = max(0, min(width, int(round(max(0.0, min(1.0, frac)) * width))))
    return "#" * filled + "-" * (width - filled)


def _fmt_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


def _status_lines() -> list[str]:
    import time as _time

    pend_files = sorted(paths.queue_dir("pending").glob("*.json"))
    proc_files = sorted(paths.queue_dir("pending").glob("*.processing"))
    pending = len(pend_files) + len(proc_files)
    done = len(list(paths.queue_dir("done").glob("*.json")))
    failed = len(list(paths.queue_dir("failed").glob("*.json")))
    total = pending + done + failed
    lines = [f"antrian — pending: {pending} | done: {done} | failed: {failed}"]
    if total:
        pct = int(round(100 * done / total)) if total else 0
        lines.append(f"progres [{_progress_bar(done / total)}] {done}/{total} selesai ({pct}%)")
    for proc in proc_files[:3]:
        started = proc.stat().st_mtime
        owner = Path(str(proc) + ".owner")
        if owner.exists():
            try:
                info = json.loads(owner.read_text(encoding="utf-8"))
                started = float(info.get("started") or info["ts"])
            except Exception:
                pass
        elapsed = max(0.0, _time.time() - started)
        pos = int(elapsed) % 20
        bar = "".join("#" if i == pos else "-" for i in range(20))
        lines.append(f"aktif: {proc.name[: -len('.processing')]} [{bar}] {_fmt_elapsed(elapsed)}")
    if pend_files:
        lines.append(f"menunggu: {len(pend_files)} job dalam antrean")
    act = session.active()
    if act:
        lines.append(f"sesi rekam aktif: id {act.get('id')} (mulai {act.get('started_at')})")
    le = paths.home() / "data" / "worker.last_error"
    if le.exists():
        lines.append(f"worker error terakhir: {le.read_text(encoding='utf-8').strip()}")
    return lines


def cmd_status(args) -> int:
    paths.ensure_dirs()
    if getattr(args, "watch", False):
        interval = max(0.5, float(getattr(args, "interval", 2.0) or 2.0))
        try:
            while True:
                print("\033[2J\033[H", end="")
                print("\n".join(_status_lines()))
                time.sleep(interval)
        except KeyboardInterrupt:
            return 0
    print("\n".join(_status_lines()))
    return 0


def cmd_list(args) -> int:
    rows = indexmd.rows()
    if not rows:
        print("belum ada meeting — INDEX.md kosong")
        return 0
    print(f"{'tanggal':<18}{'durasi':>8}  {'status':<8} id")
    for r in rows:
        print(f"{r['tanggal']:<18}{r['durasi']:>8}  {r['status']:<8} {r['id']}")
    return 0


def cmd_retry(args) -> int:
    paths.ensure_dirs()
    moved = 0
    for f in paths.queue_dir("failed").glob("*.json"):
        try:
            job = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            _eprint(f"dilewati, file job tidak terbaca: {f.name} ({e})")
            continue
        job["status"] = "pending"
        job.pop("error", None)
        job.pop("finished_at", None)
        (paths.queue_dir("pending") / f.name).write_text(
            json.dumps(job, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        f.unlink()
        moved += 1
    if moved:
        queuer.spawn_worker()
    print(f"{moved} job dikembalikan ke antrian")
    return 0


def cmd_devices(args) -> int:
    if args.mic is not None and args.mic != "none":
        devices.set_mic(args.mic)
        print(f"mic disetel: {args.mic}")
        return 0
    if args.mic == "none":
        devices.set_mic(None)
        print("mic disetel: default Windows")
        return 0
    for d in devices.list_devices():
        tag = "loopback" if d["kind"] == "loopback" else "mic"
        print(f"[{tag}] {d['name']}")
    print("\nSet mic:   meeting devices --mic \"Nama Mic\"")
    print("Reset default: meeting devices --mic none")
    return 0


def cmd_button(args) -> int:
    from . import button  # lazy: tkinter hanya saat dipakai

    button.run()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="meeting", description="Rekam & transkripsi meeting")
    sub = p.add_subparsers(dest="cmd", required=True)

    pr = sub.add_parser("record", help="rekam meeting (default: mode terakhir)")
    pr.add_argument("--sys", action="store_true", help="audio sistem (loopback)")
    pr.add_argument("--mic", action="store_true", help="mikrofon")
    pr.add_argument("--both", action="store_true", help="mic + audio sistem")
    pr.add_argument("--name", default=None, help="nama job (default: tanggal-jam-detik + suffix acak)")
    pr.add_argument(
        "--max-workers", type=int, default=None,
        help="maks worker paralel saat antrean penuh (default: 4, atau config)",
    )
    pr.set_defaults(func=cmd_record)

    pst = sub.add_parser("stop", help="hentikan rekaman yang berjalan di terminal lain / tombol")
    pst.set_defaults(func=cmd_stop)

    pt = sub.add_parser("transcribe", help="transkrip file yang sudah ada")
    pt.add_argument("file")
    pt.add_argument(
        "--max-workers", type=int, default=None,
        help="maks worker paralel saat antrean penuh (default: 4, atau config)",
    )
    pt.set_defaults(func=cmd_transcribe)

    ps = sub.add_parser("status", help="status antrean + progres bar")
    ps.add_argument("--watch", action="store_true", help="perbarui berkala (Ctrl+C berhenti)")
    ps.add_argument("--interval", type=float, default=2.0, help="interval watch (detik, default 2)")
    ps.set_defaults(func=cmd_status)

    pl = sub.add_parser("list", help="daftar meeting dari INDEX.md")
    pl.set_defaults(func=cmd_list)

    prr = sub.add_parser("retry", help="kembalikan job failed ke antrian")
    prr.set_defaults(func=cmd_retry)

    pd = sub.add_parser("devices", help="listing / pilih device")
    pd.add_argument("--mic", default=None, help="nama mic (atau 'none' utk reset)")
    pd.set_defaults(func=cmd_devices)

    pb = sub.add_parser("button", help="floating record button")
    pb.set_defaults(func=cmd_button)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        _eprint("\nDibatalkan.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
