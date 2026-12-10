"""Provider transkripsi ASR. Interface: transcribe_chunk(path) -> str.

TranscribeError tinggal di sini; transcribe.py mengimpor ulang agar jalur
import lama (worker, test) tetap jalan.
"""
from __future__ import annotations

from pathlib import Path


class TranscribeError(RuntimeError):
    def __init__(self, message: str = "", code=None):
        super().__init__(message)
        self.code = code


class DirectGeminiProvider:
    """Jalur google-genai langsung: upload → poll ACTIVE → generate → delete."""

    name = "direct"

    def __init__(self, model=None, client=None, cfg=None):
        if isinstance(model, dict):
            cfg, model = model, model.get("model")
        self.cfg = cfg or {}
        self.model = model or self.cfg.get("model", "gemini-2.5-flash")
        self.client = client

    def transcribe_chunk(self, chunk_path: Path) -> str:
        from . import transcribe as _tr  # lambat: hindari import siklik modul

        if _tr._is_silent(chunk_path):
            raise TranscribeError(
                "audio nyaris hening total — tidak ada suara terdeteksi, transkripsi "
                "dibatalkan (kemungkinan mic/sumber tidak menangkap apa pun)"
            )
        client = self.client or _tr._make_client()
        mime_type = _tr._audio_mime_override(chunk_path)
        upload_kwargs = {"file": str(chunk_path)}
        if mime_type:
            upload_kwargs["config"] = {"mime_type": mime_type}
        uploaded = client.files.upload(**upload_kwargs)
        try:
            _tr._wait_active(client, uploaded)
            try:
                resp = client.models.generate_content(
                    model=self.model, contents=[_tr.TRANSCRIPT_PROMPT, uploaded]
                )
            except TranscribeError:
                raise
            except Exception as e:
                raise TranscribeError(f"Gemini generate_content gagal: {e}") from e
            text = _tr._response_text(resp).strip()
            if not text:
                raise TranscribeError(
                    "respons Gemini tanpa teks — job ditandai gagal, tidak ada file kosong ditulis"
                )
            return text
        finally:
            try:
                client.files.delete(name=uploaded.name)
            except Exception:
                pass  # best-effort; file Gemini expire otomatis 48 jam


def get_provider(cfg: dict | None = None, client=None):
    """Pilih provider dari cfg. Default commit ini: direct."""
    if cfg is None:
        from . import config
        cfg = config.load()
    return DirectGeminiProvider(model=cfg.get("model"), client=client, cfg=cfg)
