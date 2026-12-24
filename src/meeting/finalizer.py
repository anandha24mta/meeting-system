"""WAV → FLAC 16 kHz (default/archive) atau Opus VBR cpu-only (codec=opus).
WAV dihapus hanya setelah output diverify terbaca — audio aman dulu, bersih belakangan."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import soundfile as sf

from . import codecs, config, paths


class FinalizeError(RuntimeError):
    pass


BLOCK_FRAMES = 8192


def _note(msg: str) -> None:
    """Pemberitahuan fallback — stderr, bukan log API key."""
    import sys

    print(f"[finalizer] {msg}", file=sys.stderr)


def _read_16k_mono(wav: Path) -> np.ndarray:
    data, sr = sf.read(wav, dtype="float32", always_2d=False)
    if data.ndim > 1:  # WAV multi-kanal unexpected → mixdown
        data = data.mean(axis=1)
    if sr != 16000:
        raise FinalizeError(f"{wav.name}: samplerate {sr}, harap 16000 (recorder selalu menulis 16k)")
    return data.astype(np.float32)


def _uses_opus(cfg: dict) -> bool:
    """Default lossy: codec=opus dan quality lossy; archive tetap FLAC lossless."""
    return (
        cfg.get("codec", "opus") == "opus"
        and cfg.get("quality", "balanced") in codecs.OPUS_BITRATES
    )


def _unlink_sources_quietly(paths: list[Path]) -> None:
    """Hapus sumber setelah verify. Kegagalan unlink (file masih dipegang
    proses rekam di Windows) tidak boleh menggagalkan job yang sudah valid."""
    for p in paths:
        try:
            p.unlink(missing_ok=True)
            p.with_name(p.stem.rsplit("_", 1)[0] + "_segments.json").unlink(missing_ok=True)
        except OSError:
            pass


def _channel_reader(paths: list[Path], block: int = 1 << 16):
    """Reader virtual satu kanal: sambung segmen, output blok tetap.

    Sisa blok dibawa antar file (carry-over) agar segmen pendek di tengah
    tidak menyisipkan silence dan menggeser waktu kanal lain."""
    carry = None
    for p in paths:
        with sf.SoundFile(str(p), "r") as handle:
            while True:
                data = handle.read(block, dtype="float32")
                if len(data) == 0:
                    break
                if data.ndim > 1:
                    data = data.mean(axis=1)
                carry = data if carry is None else np.concatenate([carry, data])
                while len(carry) >= block:
                    yield carry[:block]
                    carry = carry[block:]
    if carry is not None and len(carry):
        yield carry


def _merge_to_temp_wav(wavs: list[Path], out: Path, chunk: int = 1 << 16) -> None:
    """Gabung kanal logis (segmen mic/sys) → WAV per blok: memory bounded."""
    groups = group_channels(wavs)
    out.parent.mkdir(parents=True, exist_ok=True)
    gens = [_channel_reader(g) for g in groups]
    iters = [iter(g) for g in gens]
    sr = 16000
    with sf.SoundFile(str(out), "w", samplerate=sr, channels=len(groups),
                      subtype="PCM_16") as dst:
        while True:
            blocks = []
            for it in iters:
                try:
                    blocks.append(next(it))
                except StopIteration:
                    blocks.append(np.zeros(0, dtype=np.float32))
            if not any(len(b) for b in blocks):
                break
            n = max(len(b) for b in blocks)
            merged = np.zeros((n, len(blocks)), dtype=np.float32)
            for i, b in enumerate(blocks):
                if b.size == 0:
                    continue
                if b.ndim > 1:  # input multi-kanal → mixdown ke mono
                    b = b.mean(axis=1)
                merged[: len(b), i] = b
            dst.write(merged)


def _finalize_flac(wav_paths: list[Path], out_stem: str, cfg: dict) -> Path:
    out_path = paths.recordings_dir() / f"{out_stem}.flac"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    groups = group_channels(wav_paths)
    n_channels = cfg.get("_n_channels", len(groups))
    for group in groups:
        for wav in group:
            info = sf.info(wav)
            if info.samplerate != 16000:
                raise FinalizeError(
                    f"{wav.name}: samplerate {info.samplerate}, harap 16000 (recorder selalu menulis 16k)"
                )
    writer: sf.SoundFile | None = None
    try:
        writer = sf.SoundFile(
            str(out_path), mode="w", samplerate=16000,
            channels=n_channels, subtype="PCM_16", format="FLAC",
        )
        readers = [_channel_reader(g) for g in groups]
        while True:
            blocks = []
            for gen in readers:
                try:
                    blocks.append(next(gen))
                except StopIteration:
                    blocks.append(np.zeros(0, dtype=np.float32))
            if not any(len(block) for block in blocks):
                break
            n = max(len(block) for block in blocks)
            merged = np.zeros((n, len(blocks)), dtype=np.float32)
            for i, block in enumerate(blocks):
                if block.ndim > 1:
                    block = block.mean(axis=1)
                merged[: len(block), i] = block
            writer.write(merged)
    except Exception:
        if writer is not None:
            writer.close()
        out_path.unlink(missing_ok=True)
        raise
    finally:
        if writer is not None:
            writer.close()

    info = sf.info(out_path)
    expected = max(
        (sum(sf.info(p).frames for p in group) for group in groups), default=0
    )
    if (
        info.frames == 0 or info.samplerate != 16000
        or info.channels != n_channels
        or (expected and info.frames != expected)
    ):
        out_path.unlink(missing_ok=True)
        raise FinalizeError(
            f"FLAC gagal verify: {out_path.name} "
            f"(frames {info.frames} vs sumber {expected}, kanal {info.channels}/{n_channels})"
        )

    _unlink_sources_quietly(wav_paths)
    return out_path


def _finalize_opus(wav_paths: list[Path], out_stem: str, cfg: dict) -> Path:
    quality = cfg["quality"]
    cfg_channels = cfg.get("channels", "auto")
    channels = cfg_channels if isinstance(cfg_channels, int) and cfg_channels in (1, 2) \
        else min(2, max(1, int(cfg.get("_n_channels", min(2, len(wav_paths))))))
    samplerate = int(cfg.get("sample_rate") or 16000)
    bitrate = codecs.opus_bitrate(quality, channels)

    out_path = paths.recordings_dir() / f"{out_stem}.opus"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    temp_wav: Path | None = None
    reason: str | None = None
    try:
        groups = group_channels(wav_paths)
        if len(wav_paths) == 1 and channels == 1:
            src = wav_paths[0]  # ffmpeg baca file langsung — tidak ada array numpy penuh
        else:
            temp_wav = paths.tmp_dir() / f"{out_stem}_merged.wav"
            _merge_to_temp_wav(wav_paths, temp_wav)
            src = temp_wav

        codecs.encode_opus(
            src, out_path,
            bitrate_kbps=bitrate, channels=channels, samplerate=samplerate,
        )

        # verify durasi/frame + decode penuh SEBELUM hapus WAV
        _groups = group_channels(wav_paths)
        src_duration = max(
            (sum(codecs.probe_duration(w) or 0.0 for w in g) for g in _groups),
            default=0.0,
        )
        duration = codecs.probe_duration(out_path)
        drift = abs(duration - src_duration) if duration and src_duration else 0.0
        if (
            not duration or duration <= 0
            or not codecs.decode_ok(out_path)
            or drift > max(1.0, src_duration * 0.02)
        ):
            raise FinalizeError(f"Opus gagal verify: {out_path.name}")
    except Exception as e:
        reason = f"{type(e).__name__}: {e}"
    finally:
        if temp_wav is not None:
            temp_wav.unlink(missing_ok=True)

    if reason is not None:
        out_path.unlink(missing_ok=True)  # output cacat tak boleh dikirim ke Gemini
        _note(f"Opus gagal ({reason}) — fallback ke FLAC (ffmpeg opsional)")
        return _finalize_flac(wav_paths, out_stem, cfg)

    _unlink_sources_quietly(wav_paths)
    return out_path


def group_channels(wav_paths: list[Path]) -> list[list[Path]]:
    """Kelompokkan file input menjadi kanal logis.

    Segmen recorder (<id>_mic_000.wav, <id>_mic_001.wav, ...) adalah SATU
    kanal yang disambung urut waktu; file legacy mono non-segmen masing-masing
    satu kanal (mic=sys lama tetap 2 kanal)."""
    import re

    groups: list[list[Path]] = []
    by_stem: dict[str, list[Path]] = {}
    for p in wav_paths:
        if re.search(r"_\d+\.wav$", p.name):
            stem = p.name.rsplit("_", 1)[0]
            by_stem.setdefault(stem, []).append(p)
        else:
            groups.append([p])
    for stem, items in by_stem.items():
        items.sort(key=lambda q: int(re.search(r"_(\d+)\.wav$", q.name).group(1)))
        indices = [int(re.search(r"_(\d+)\.wav$", q.name).group(1)) for q in items]
        if indices[0] != 0 or indices != list(range(indices[0], indices[0] + len(indices))):
            raise FinalizeError(
                f"segmen tidak berurutan untuk {stem}: {indices} (ada segmen hilang)"
            )
        groups.append(items)
    return groups


def finalize(wav_paths: list[Path], out_stem: str, cfg: dict | None = None) -> Path:
    if not wav_paths:
        raise FinalizeError("tidak ada WAV input")
    for w in wav_paths:
        if not w.exists():
            raise FinalizeError(f"WAV hilang: {w}")

    if cfg is None:
        cfg = config.load()
    n_channels = len(group_channels(wav_paths))
    eff_cfg = dict(cfg)
    eff_cfg["_n_channels"] = n_channels
    if _uses_opus(cfg):
        return _finalize_opus(wav_paths, out_stem, eff_cfg)
    return _finalize_flac(wav_paths, out_stem, eff_cfg)


def existing_output(job: dict) -> Path | None:
    """Hasil finalisasi run sebelumnya yang utuh, bila ada.

    Worker bisa mati di antara "WAV dihapus" dan "job tersimpan"; tanpa ini
    rekaman yang sebenarnya selamat dilaporkan sebagai WAV hilang."""
    from . import media

    for ext in ("m4a", "mp4", "mkv", "opus", "flac"):
        out = paths.recordings_dir() / f"{job['id']}.{ext}"
        if not out.exists():
            continue
        actual = codecs.probe_duration(out) or 0.0
        expected = float(job.get("duration_sec") or 0.0)
        if actual <= 0 or actual < expected - max(1.0, expected * 0.02):
            continue
        if ext == "flac" or media.verify_audio(out):
            return out
    return None


def resolve_audio(job: dict) -> Path:
    """Path audio utk worker: WAV utk needs_finalization, file final utk yang sudah final."""
    rel = job["wav"] if job.get("needs_finalization") else job["audio"]
    p = Path(rel)
    return p if p.is_absolute() else paths.home() / "data" / rel
