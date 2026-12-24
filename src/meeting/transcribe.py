"""Upload → poll → generateContent → tulis output. Satu-satunya modul yang bicara ke Gemini."""
from __future__ import annotations

import json
import math
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
import time
from pathlib import Path

from . import codecs, config, hwaccel, indexmd, media, paths
from .providers import (  # re-export utk worker/test
    DirectGeminiProvider,
    SilentAudioError,
    TranscribeError,
    WhisperXProvider,
    _SILENCE_MSG,
    _normalize_timestamps,
    get_provider,
)

_AUDIO_MIME = dict(media.AUDIO_MIME)
_AUDIO_MIME.setdefault(".opus", "audio/ogg")

TRANSCRIPT_PROMPT = (
    "Transkripsikan audio meeting berikut secara lengkap dan verbatim dalam bahasa "
    "Indonesia. Sertakan penanda pembicara jika teridentifikasi (Pembicara 1, "
    "Pembicara 2, dst). Jangan meringkas, jangan menambahkan interpretasi. Jika ada "
    "bagian yang tidak jelas, tulis [tidak jelas]. Format: timestamp perkiraan per "
    "segmen bila memungkinkan."
)

POLL_INTERVAL_SEC = 2.0
POLL_TIMEOUT_SEC = 600.0

# Verbatim generate_content untuk audio sangat panjang tidak reliable dalam satu
# panggilan — model kadang finish_reason=STOP jauh sebelum audio benar-benar habis
# (dikonfirmasi manual: file 74 menit yang sama, sekali berhenti di menit 8, sekali
# tuntas). Di atas threshold ini, audio dipecah jadi beberapa bagian dan
# ditranskripsi terpisah lalu digabung.
CHUNK_THRESHOLD_SEC = 20 * 60
CHUNK_TARGET_SEC = 15 * 60

_SOUNDFILE_EXTS = {".flac", ".wav"}

# Audio nyaris hening total tetap menghasilkan transkrip meyakinkan dari Gemini
# alih-alih "[tidak jelas]" — dikonfirmasi manual: RMS ~0.00003 (~-90 dBFS)
# menghasilkan kalimat pembuka rapat yang sepenuhnya fiktif. Threshold ini jauh
# di bawah ucapan nyata (biasanya > -40 dBFS) jadi tak berisiko salah tolak audio
# pelan yang masih ada isinya.
SILENCE_RMS_THRESHOLD = 0.001


def _make_client():
    from google import genai  # import lazy: test tak butuh SDK terpasang utk mock path

    key = config.api_key()
    if not key:
        raise TranscribeError(
            "API key Gemini tidak ditemukan. Isi GEMINI_API_KEY di .env "
            "(salin dari .env.example)."
        )
    return genai.Client(api_key=key)


def _wait_active(client, file, timeout: float = POLL_TIMEOUT_SEC) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        info = client.files.get(name=file.name)
        state = getattr(info, "state", None)
        state = str(getattr(state, "name", state))  # enum atau str
        if state == "ACTIVE":
            return
        if state == "FAILED":
            raise TranscribeError(f"Gemini gagal memproses file {file.name}")
        time.sleep(POLL_INTERVAL_SEC)
    raise TranscribeError(f"timeout menunggu file {file.name} menjadi ACTIVE")


def _audio_mime_override(audio_path: Path) -> str | None:
    """Kontainer .mp4/.webm bisa berisi audio-only (voice recorder, WhatsApp).
    Tebakan mime_type default dari ekstensi jadi video/* dan Gemini gagal
    memproses (error code 13 INTERNAL) — dikonfirmasi lewat reproduksi manual.
    Override ke audio/* bila ffprobe (opsional) memastikan tak ada stream video."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    ext = audio_path.suffix.lower()
    if ext not in _AUDIO_MIME:
        return None
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v", "-show_entries",
             "stream=codec_type", "-of", "csv=p=0", str(audio_path)],
            capture_output=True, text=True, timeout=30,
        )
    except Exception:
        return None
    has_video = bool(out.stdout.strip())
    return media.container_mime(audio_path, has_video)


def _response_text(resp) -> str:
    try:
        return resp.text or ""
    except Exception:
        return ""


def _probe_duration(audio_path: Path) -> float | None:
    """Durasi dalam detik. soundfile dulu (murah, tanpa subprocess) utk FLAC/WAV
    yang kita sendiri hasilkan; ffprobe (opsional) sbg fallback utk format lain."""
    if audio_path.suffix.lower() in _SOUNDFILE_EXTS:
        try:
            import soundfile as sf
            info = sf.info(str(audio_path))
            return info.frames / info.samplerate
        except Exception:
            pass
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(audio_path)],
            capture_output=True, text=True, timeout=30,
        )
        return float(out.stdout.strip())
    except Exception:
        return None


def _chunk_offsets(duration: float) -> list[tuple[float, float]]:
    """[(mulai_detik, panjang_detik), ...] — n potongan sama panjang (≤ CHUNK_TARGET_SEC)
    menutupi seluruh `duration`."""
    n = math.ceil(duration / CHUNK_TARGET_SEC)
    size = duration / n
    return [(i * size, size) for i in range(n)]


ANALYSIS_BLOCK_FRAMES = 8192


def _iter_audio_blocks(audio_path: Path):
    """Yield bounded float32 blocks; never loads a whole meeting into RAM."""
    import soundfile as sf

    with sf.SoundFile(str(audio_path), mode="r") as handle:
        while True:
            block = handle.read(ANALYSIS_BLOCK_FRAMES, dtype="float32")
            if len(block) == 0:
                return
            yield block


def _split_soundfile(audio_path: Path, offsets: list[tuple[float, float]], job_id: str) -> list[Path]:
    import soundfile as sf

    sr = sf.info(str(audio_path)).samplerate
    out_paths: list[Path] = []
    with sf.SoundFile(str(audio_path), mode="r") as source:
        for i, (start, length) in enumerate(offsets):
            source.seek(int(start * sr))
            remaining = int(round(length * sr))
            out = paths.tmp_dir() / f"{job_id}_chunk{i}.flac"
            with sf.SoundFile(
                str(out), mode="w", samplerate=sr, channels=1,
                subtype="PCM_16", format="FLAC",
            ) as target:
                while remaining > 0:
                    block = source.read(min(ANALYSIS_BLOCK_FRAMES, remaining), dtype="float32")
                    if len(block) == 0:
                        break
                    if block.ndim > 1:
                        block = block.mean(axis=1)
                    target.write(block)
                    remaining -= len(block)
            out_paths.append(out)
    return out_paths


_COPY_CHUNK_EXT = {
    ".m4a": ".m4a", ".mp4": ".m4a", ".ogg": ".ogg", ".opus": ".ogg",
    ".webm": ".webm", ".mp3": ".mp3", ".mkv": ".mkv",
}


def _split_ffmpeg(audio_path: Path, offsets: list[tuple[float, float]], job_id: str) -> list[Path]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise TranscribeError(
            "Meeting ini perlu dipecah jadi beberapa bagian (durasi panjang) dan format "
            "filenya butuh ffmpeg untuk itu — install dengan: winget install ffmpeg"
        )
    # Format lossy dipotong dengan stream copy: tanpa decode + encode ulang.
    copy_ext = _COPY_CHUNK_EXT.get(audio_path.suffix.lower())
    out_paths: list[Path] = []
    for i, (start, length) in enumerate(offsets):
        ext = copy_ext or ".flac"
        out = paths.tmp_dir() / f"{job_id}_chunk{i}{ext}"
        if copy_ext:
            argv = [ffmpeg, "-y", "-hwaccel", "none", "-ss", str(start),
                    "-i", str(audio_path), "-t", str(length),
                    "-map", "0:a:0", "-vn", "-c:a", "copy",
                    "-threads", str(codecs.CPU_THREADS), str(out)]
        else:
            argv = [ffmpeg, "-y", "-hwaccel", "none", "-ss", str(start),
                    "-i", str(audio_path), "-t", str(length),
                    "-ac", "1", "-ar", "16000",
                    "-threads", str(codecs.CPU_THREADS), str(out)]
        rc = subprocess.run(argv, capture_output=True, env=codecs.cpu_env())
        if copy_ext and (rc.returncode != 0 or not out.exists()):
            out = paths.tmp_dir() / f"{job_id}_chunk{i}.flac"
            rc = subprocess.run(
                [ffmpeg, "-y", "-hwaccel", "none", "-ss", str(start),
                 "-i", str(audio_path), "-t", str(length), "-ac", "1", "-ar", "16000",
                 "-threads", str(codecs.CPU_THREADS), str(out)],
                capture_output=True, env=codecs.cpu_env(),
            )
        if rc.returncode != 0 or not out.exists():
            for p in out_paths:
                p.unlink(missing_ok=True)
            raise TranscribeError(f"ffmpeg gagal memecah bagian {i + 1}: {audio_path.name}")
        out_paths.append(out)
    return out_paths


def _prepare_chunks(audio_path: Path, job_id: str) -> list[tuple[Path, float]]:
    """[(path_potongan, mulai_detik), ...]. Satu elemen [(audio_path, 0.0)] bila
    durasi tak diketahui atau di bawah CHUNK_THRESHOLD_SEC — jalur asli, tak berubah."""
    duration = _probe_duration(audio_path)
    if duration is None or duration <= CHUNK_THRESHOLD_SEC:
        return [(audio_path, 0.0)]
    offsets = _chunk_offsets(duration)
    paths.tmp_dir().mkdir(parents=True, exist_ok=True)
    if audio_path.suffix.lower() in _SOUNDFILE_EXTS:
        chunk_paths = _split_soundfile(audio_path, offsets, job_id)
    else:
        chunk_paths = _split_ffmpeg(audio_path, offsets, job_id)
    return [(cp, start) for cp, (start, _length) in zip(chunk_paths, offsets)]


GPU_ANALYSIS_MIN_SEC = 300.0


def _cpu_rms(audio_path: Path) -> float:
    """RMS over streamed blocks; peak RAM is one block, not the whole file."""
    import numpy as np

    total = 0.0
    count = 0
    for block in _iter_audio_blocks(audio_path):
        if block.ndim > 1:
            block = block.mean(axis=1)
        total += float(np.sum(np.square(block, dtype=np.float32), dtype=np.float64))
        count += len(block)
    if count == 0:
        return 0.0
    return float(np.sqrt(total / count))


def _gpu_rms(audio_path: Path) -> float:
    """Optional CuPy RMS; GPU library imported only after explicit opt-in."""
    import cupy as cp

    total = 0.0
    count = 0
    for block in _iter_audio_blocks(audio_path):
        if block.ndim > 1:
            block = block.mean(axis=1)
        array = cp.asarray(block)
        total += float(cp.sum(array * array).get())
        count += len(block)
    if count == 0:
        return 0.0
    return float((total / count) ** 0.5)


def _should_use_gpu(audio_path: Path) -> bool:
    if config.load().get("analysis_device") != "gpu":
        return False
    if not hwaccel.probe().get("available"):
        return False
    duration = _probe_duration(audio_path)
    return duration is not None and duration >= GPU_ANALYSIS_MIN_SEC


def _rms(audio_path: Path) -> float:
    if _should_use_gpu(audio_path):
        try:
            return _gpu_rms(audio_path)
        except Exception:
            pass
    return _cpu_rms(audio_path)


def _iter_decoded_blocks(audio_path: Path):
    """Blok 0,5 dtk dari format yang tak dibaca soundfile (m4a/mp4/mp3), via ffmpeg."""
    import numpy as np

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return
    proc = subprocess.Popen(
        [ffmpeg, "-v", "error", "-nostdin", "-i", str(audio_path), "-map", "0:a:0", "-vn",
         "-ac", "1", "-ar", "8000", "-threads", str(codecs.CPU_THREADS), "-f", "s16le", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
    )
    try:
        while True:
            raw = proc.stdout.read(8000)
            if len(raw) < 2:
                return
            yield np.frombuffer(raw[: len(raw) // 2 * 2], dtype="<i2").astype("float32") / 32768
    finally:
        proc.kill()
        proc.stdout.close()
        proc.wait()


def _is_silent(audio_path: Path) -> bool:
    """True bila tidak ada satu blok pun yang bersuara. File yang tidak bisa
    didekode dianggap bersuara (lolos ke Gemini, lihat SILENCE_RMS_THRESHOLD).

    Dinilai per blok, bukan rata-rata: satu kalimat dalam 15 menit jeda tetap
    terhitung bersuara, dan pemeriksaan berhenti di blok bersuara pertama."""
    import numpy as np

    native = audio_path.suffix.lower() in _SOUNDFILE_EXTS
    try:
        if native and _should_use_gpu(audio_path):
            return _rms(audio_path) < SILENCE_RMS_THRESHOLD
        blocks = (_iter_audio_blocks if native else _iter_decoded_blocks)(audio_path)
        seen = False
        try:
            for block in blocks:
                seen = True
                if block.ndim > 1:
                    block = block.mean(axis=1)
                if float(np.sqrt(np.mean(np.square(block)))) >= SILENCE_RMS_THRESHOLD:
                    return False
        finally:
            blocks.close()
        return seen
    except Exception:
        return False


SILENT_PART_TEXT = "[tidak ada suara pada bagian ini]"
_TS_RE = re.compile(r"\[(\d{1,3}):(\d{2})\]")
# Transkrip yang berhenti sejauh ini sebelum audio habis kemungkinan terpotong.
COVERAGE_GAP_SEC = 180.0


def _part_cache(job_id: str) -> Path:
    return paths.tmp_dir() / f"{job_id}_parts"


def _transcribe_part(provider, chunk_path: Path, cached: Path | None, key: str) -> str:
    """Satu bagian; hasil disimpan agar retry tidak membayar ulang bagian yang jadi."""
    if cached is not None:
        try:
            saved = json.loads(cached.read_text(encoding="utf-8"))
            if saved["key"] == key:
                return saved["text"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
    try:
        text = provider.transcribe_chunk(chunk_path)
    except SilentAudioError:
        if cached is None:
            raise
        text = SILENT_PART_TEXT  # jeda panjang di tengah rapat bukan kegagalan
    if cached is not None:
        try:
            cached.parent.mkdir(parents=True, exist_ok=True)
            tmp = cached.with_suffix(".tmp")
            tmp.write_text(json.dumps({"key": key, "text": text}, ensure_ascii=False), encoding="utf-8")
            tmp.replace(cached)
        except OSError:
            pass
    return text


def _coverage_warning(text: str, end: float | None) -> str | None:
    """Peringatan bila timestamp terakhir jauh sebelum akhir audio."""
    stamps = [int(m) * 60 + int(s) for m, s in _TS_RE.findall(text)]
    if not stamps or end is None or end - max(stamps) <= COVERAGE_GAP_SEC:
        return None
    return (
        f"transkrip berhenti di {indexmd.fmt_duration(max(stamps))} padahal audio "
        f"sampai {indexmd.fmt_duration(end)} — mungkin terpotong"
    )


def _transcribe_chunk(client, model: str, chunk_path: Path) -> str:
    return DirectGeminiProvider(model=model, client=client).transcribe_chunk(chunk_path)


def transcribe_audio(audio_path: Path, job: dict, client=None) -> dict:
    cfg = config.load()
    provider_name = str(cfg.get("asr_provider", "litellm")).lower()
    provider_label = provider_name
    if client is not None:
        # client tersuntik = klien google-genai (test/jalur lama) → direct.
        provider = DirectGeminiProvider(model=job["model"], client=client)
        provider_label = "direct"
    elif provider_name == "litellm":
        try:
            provider = get_provider(cfg)
        except ImportError:
            # Satu-satunya fallback senyap: paket absen. Error API lain
            # dipropagasi sebagai TranscribeError (tanpa double-billing).
            print(
                "liteLLM tidak terpasang; fallback ke provider direct (google-genai).",
                file=sys.stderr,
            )
            provider = DirectGeminiProvider(model=job["model"], client=_make_client())
            provider_label = "direct"
    elif provider_name == "whisperx":
        try:
            provider = WhisperXProvider(cfg)
        except ImportError:
            print(
                "whisperx tidak terpasang; fallback ke liteLLM/direct. "
                "Install: pip install -e .[local]",
                file=sys.stderr,
            )
            try:
                provider = get_provider({**cfg, "asr_provider": "litellm"})
                provider_label = "litellm"
            except ImportError:
                provider = DirectGeminiProvider(model=job["model"], client=_make_client())
                provider_label = "direct"
    elif provider_name == "direct":
        provider = DirectGeminiProvider(model=job["model"], client=_make_client())
    else:
        raise TranscribeError(
            f"asr_provider tidak dikenal: {provider_name!r} (litellm|direct|whisperx)"
        )

    from . import indexmd as _idx  # durasi utk header
    dur = job.get("duration_sec")
    durasi = _idx.fmt_duration(dur) if dur else "-"

    chunks = _prepare_chunks(audio_path, job["id"])
    is_split = len(chunks) > 1
    parts: list[str] = []
    warnings: list[str] = []
    total = _probe_duration(audio_path)
    cache = _part_cache(job["id"])
    model_key = f"{provider_label}|{getattr(provider, 'model', '')}|{len(chunks)}|{total}"
    workers = max(1, min(len(chunks), int(cfg.get("max_parallel_chunks", 2))))
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    _transcribe_part, provider, chunk_path,
                    cache / f"{i}.json" if is_split else None, f"{model_key}|{offset:.3f}",
                )
                for i, (chunk_path, offset) in enumerate(chunks)
            ]
            try:
                texts = [future.result() for future in futures]
            except Exception:
                for future in futures:
                    future.cancel()
                raise
        if is_split and all(t == SILENT_PART_TEXT for t in texts):
            raise SilentAudioError(_SILENCE_MSG)
        for i, ((_chunk_path, offset), chunk_text) in enumerate(zip(chunks, texts)):
            if is_split:
                # waktu dari awal rapat, bukan dari awal potongan
                chunk_text = _normalize_timestamps(chunk_text, offset)
            end = chunks[i + 1][1] if i + 1 < len(chunks) else total
            warning = _coverage_warning(chunk_text, end)
            if warning:
                warnings.append(warning)
            if is_split:
                parts.append(f"--- Bagian {i + 1} (mulai ≈ {_idx.fmt_duration(offset)}) ---\n\n{chunk_text}")
            else:
                parts.append(chunk_text)
    finally:
        if is_split:
            for chunk_path, _offset in chunks:
                chunk_path.unlink(missing_ok=True)
    text = "\n\n".join(parts)

    outdir = paths.output_dir() / job["id"]
    outdir.mkdir(parents=True, exist_ok=True)

    meta = {
        "id": job["id"],
        "created_at": job["created_at"],
        "duration_sec": job.get("duration_sec"),
        "device": job.get("device"),
        "source": job.get("source"),
        "model": job["model"],
        "provider": provider_label,
        "litellm_model": cfg.get("litellm_model") if provider_label == "litellm" else None,
        "status": "done",
        "transcribed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "audio": job.get("original_path") or job.get("audio"),
        "warnings": warnings,
        "codec": job.get("codec") or media.guess_codec(audio_path),
        "container": job.get("container") or audio_path.suffix.lower().lstrip("."),
        "bitrate": job.get("bitrate"),
        "vbr": job.get("vbr", False),
        "vfr": job.get("vfr", False),
        "video_passthrough": job.get("video_passthrough", False),
    }
    header = (
        f"# Transkrip — {job['id']}\n\n"
        f"- Tanggal: {job['created_at']}\n"
        f"- Durasi: {durasi}\n"
        f"- Device: {job.get('device') or '-'}\n"
        f"- Sumber: {job.get('source')}\n"
        f"- Model: {job['model']}\n- Provider: {provider_label}\n"
        + "".join(f"- Peringatan: {w}\n" for w in warnings)
        + "\n---\n\n"
    )
    (outdir / "transcript.md").write_text(header + text + "\n", encoding="utf-8")
    (outdir / "transcript.txt").write_text(text + "\n", encoding="utf-8")
    (outdir / "meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    shutil.rmtree(cache, ignore_errors=True)
    return meta
