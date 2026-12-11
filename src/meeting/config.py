"""config.json (preferensi) + .env (API key). Key tidak pernah masuk cfg/log."""
from __future__ import annotations

import json
import os
import tempfile

from . import paths

CODEC_CHOICES = ("flac", "opus")
QUALITY_CHOICES = ("archive", "best", "balanced", "compact")
ASR_PROVIDER_CHOICES = ("litellm", "direct", "whisperx")

DEFAULTS: dict = {
    "model": "gemini-2.5-flash",
    "asr_provider": "litellm",       # litellm|direct|whisperx — direct = google-genai langsung
    "litellm_model": "gemini/gemini-2.5-flash",
    "service_name": "meeting-transcriber",  # tag service di spend-log liteLLM
    "llm_env_tag": "",               # bila kosong: env LLM_ENV_TAG, lalu "local"
    "whisperx_model": "large-v3-turbo",
    "whisperx_device": "auto",       # auto|cuda|cpu — Ryzen iGPU -> cpu int8
    "whisperx_language": "id",       # Indonesia utama; English ikut terdeteksi model multilingual
    "whisperx_batch_size": 8,
    "default_source": "mic",
    "mic_device": None,
    "max_workers": 4,
    "max_parallel_chunks": 2,
    "per_job_memory_mb": 256,
    "thread_cap": 2,
    "flush_interval_sec": 5.0,
    "gpu_mode": "auto",
    "analysis_device": "cpu",
    "codec": "opus",          # lossy VBR fallback when AAC/ffmpeg unavailable
    "quality": "balanced",    # best|balanced|compact|archive
    "sample_rate": 16000,
    "channels": "auto",       # auto = 1 kanal utk mic/sys, 2 utk --both
    "audio_codec": "aac",
    "container": "auto",
}


class ConfigError(RuntimeError):
    pass


def load() -> dict:
    """Muat config.json; buat file default bila belum ada."""
    path = paths.config_file()
    if not path.exists():
        save(DEFAULTS)
        return dict(DEFAULTS)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ConfigError(
            f"config.json korup: {e}. Perbaiki manual di {path} atau hapus untuk reset."
        ) from e
    if not isinstance(data, dict):
        raise ConfigError(
            f"config.json harus objek berisi preferensi, bukan {type(data).__name__}. "
            f"Perbaiki manual di {path} atau hapus untuk reset."
        )
    cfg = dict(DEFAULTS)
    cfg.update(data)
    return cfg


def save(cfg: dict) -> None:
    """Tulis atomik (tmp + replace) agar crash tidak meninggalkan file korup."""
    path = paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def update(**kv) -> dict:
    cfg = load()
    cfg.update(kv)
    save(cfg)
    return cfg


def api_key() -> str | None:
    """Baca API key dari .env: GEMINI_API_KEY utama, GOOGLE_GENAI_API_KEY fallback
    (nama env per-provider ala codebase referensi). Format KEY=VALUE per baris;
    abaikan yang lain. Kutip yang mengelilingi nilai ("abc"/'abc') dibuang —
    konvensi .env umum; tanpa ini key terkutip lolos ke provider dan errornya
    membingungkan. Key tidak pernah di-log/dicetak."""
    path = paths.env_file()
    found: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            for env_name in ("GEMINI_API_KEY", "GOOGLE_GENAI_API_KEY"):
                if line.startswith(env_name + "=") and env_name not in found:
                    val = line.split("=", 1)[1].strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                        val = val[1:-1]
                    found[env_name] = val
    from_file = found.get("GEMINI_API_KEY") or found.get("GOOGLE_GENAI_API_KEY")
    if from_file:
        return from_file
    return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_GENAI_API_KEY") or None
