"""Provider transkripsi ASR. Interface: transcribe_chunk(path) -> str.

TranscribeError tinggal di sini; transcribe.py mengimpor ulang agar jalur
import lama (worker, test) tetap jalan. litellm diimpor malas (di konstruktor
LiteLLMProvider), tidak pernah saat modul ini diimpor.
"""
from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from . import config, media

# Di bawah ukuran ini, kegagalan create_file boleh fallback ke inline base64.
INLINE_FALLBACK_MAX_BYTES = 20 * 1024 * 1024
INLINE_MAX_BYTES = INLINE_FALLBACK_MAX_BYTES
# Gateway (OpenAI-compatible) hanya menerima inline; batasi mentah agar
# base64 (+33%) tetap di bawah limit request gateway/Google 20 MB.
GATEWAY_INLINE_MAX_BYTES = 14 * 1024 * 1024


def _normalize_gateway_base(raw: str | None) -> str | None:
    """Gateway cm-ocr-style = OpenAI-compatible di /v1 (root -> 404)."""
    if not raw:
        return None
    base = str(raw).rstrip("/")
    return base if base.endswith("/v1") else f"{base}/v1"

_SILENCE_MSG = (
    "audio nyaris hening total — tidak ada suara terdeteksi, transkripsi "
    "dibatalkan (kemungkinan mic/sumber tidak menangkap apa pun)"
)


class TranscribeError(RuntimeError):
    def __init__(self, message: str = "", code=None):
        super().__init__(message)
        self.code = code


class SilentAudioError(TranscribeError):
    """Potongan tanpa suara — wajar di tengah rapat (jeda), bukan kegagalan API."""


def _raise_if_silent(chunk_path: Path) -> None:
    from . import transcribe as _tr  # lambat: hindari import siklik modul

    if _tr._is_silent(chunk_path):
        raise SilentAudioError(_SILENCE_MSG)


SERVICE_NAME = "svc-meeting-transcriber"


def _llm_end_user(cfg: dict) -> str:
    """End-user spend-log seperti cm-ocr (LLM_END_USER, mis. svc-ocr-parser).

    Urutan: env LLM_END_USER → config llm_end_user → service_name → default.
    Nilai selalu diprefix `svc-` bila belum ada (selaras svc-ocr-parser)."""
    raw = str(
        config.env_value("LLM_END_USER")
        or cfg.get("llm_end_user")
        or cfg.get("service_name")
        or SERVICE_NAME
    )
    return raw if raw.startswith("svc-") else f"svc-{raw}"


def _llm_metadata(cfg: dict) -> dict:
    """Tag spend-log ala GatewayClient cm-ocr: env + profile + service."""
    service = str(
        config.env_value("LLM_SERVICE_NAME")
        or _llm_end_user(cfg)
        or cfg.get("service_name")
        or SERVICE_NAME
    )
    if not service.startswith("svc-"):
        service = f"svc-{service}"
    env_tag = str(config.env_value("LLM_ENV_TAG") or cfg.get("llm_env_tag") or "dev")
    return {
        "tags": [f"env:{env_tag}", "profile:meeting-transcription", f"service:{service}"],
        "service": service,
        "env": env_tag,
    }


_LITELLM_FORMAT_SUFFIX = (
    "\n\nFORMAT WAJIB: setiap segmen persis diawali '[MM:SS] Pembicara N: ' "
    "(contoh [00:03] Pembicara 1: teks). Label pembicara WAJIB di SETIAP "
    "baris — satu suara tetap 'Pembicara 1:', ganti nomor hanya saat suara "
    "berubah. Dilarang format durasi Go (0m2s827ms) dan dilarang rentang "
    "[start - end]; cukup waktu mulai."
)

_GO_TS_RE = re.compile(
    r"\[\s*(?:(\d+)\s*m\s*)?(\d+(?:\.\d+)?)\s*s(?:\s*\d+\s*ms)?\s*"
    r"(?:-\s*(?:\d+\s*m\s*)?\d+(?:\.\d+)?\s*s(?:\s*\d+\s*ms)?\s*)?\]")
_MMSS_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?::(\d{2}))?\]")


def _fmt_ts(total_sec: float) -> str:
    total = int(round(float(total_sec)))
    return f"[{total // 60:02d}:{total % 60:02d}]"


def _normalize_timestamps(text: str, offset_sec: float = 0.0) -> str:
    """Samakan output liteLLM dengan direct: '[MM:SS] ...' + geser offset keping.

    Menangani durasi Go ('[ 0m2s827ms ]', rentang '[start - end]') dan
    '[MM:SS]'/'[H:MM:SS]' yang sudah benar (hanya dirapikan nol di depan)."""
    def mmss_repl(m: re.Match) -> str:
        first, second, third = int(m.group(1)), int(m.group(2)), m.group(3)
        total = first * 3600 + second * 60 + int(third) if third else first * 60 + second
        return _fmt_ts(offset_sec + total)

    def go_repl(m: re.Match) -> str:
        return _fmt_ts(offset_sec + int(m.group(1) or 0) * 60 + float(m.group(2)))

    text = _MMSS_RE.sub(mmss_repl, text)
    return _GO_TS_RE.sub(go_repl, text)


_SPEAKER_RE = re.compile(r"^(\[\d+:\d{2}\]\s+)(Pembicara\s+(\d+)\s*:)?", re.IGNORECASE)


def _ensure_speakers(text: str, start_speaker: int = 1) -> tuple[str, int]:
    """Tambahkan label 'Pembicara N:' ke baris bertimestamp tanpa label.

    Memakai nomor terakhir yang terlihat (default 1) — tidak mengarang
    pergantian speaker baru. Mengembalikan (teks, speaker terakhir)."""
    current = max(1, int(start_speaker or 1))
    out: list[str] = []
    for line in text.splitlines():
        m = _SPEAKER_RE.match(line)
        if not m:
            out.append(line)
            continue
        if m.group(3):
            current = int(m.group(3))
            out.append(line)
        else:
            out.append(f"{m.group(1)}Pembicara {current}: {line[m.end(1):]}")
    return "\n".join(out), current


def _resolve_key(explicit=None):
    """Key gateway/provider tanpa pernah di-log: argumen eksplisit → config
    (.env GEMINI/GOOGLE_GENAI) → env LLM_API_KEY hanya bila keduanya kosong."""
    if explicit:
        return explicit
    key = config.api_key()
    if key:
        return key
    return config.env_value("LLM_API_KEY")


def _is_rate_limited(exc: Exception) -> bool:
    for attr in ("code", "status_code", "status"):
        if getattr(exc, attr, None) == 429:
            return True
    text = str(exc).lower()
    return "429" in text or "quota" in text or "rate limit" in text or "ratelimit" in text


def _is_spend_cap(exc: Exception) -> bool:
    """Batas biaya bulanan: backoff menit tidak akan pulih.

    RESOURCE_EXHAUSTED saja BUKAN tandanya — Gemini memakai status itu untuk
    semua 429, termasuk batas per menit yang pulih sendiri."""
    text = str(exc).lower()
    return "spending cap" in text or "budget has been exceeded" in text


def _error_code(exc: Exception) -> int | None:
    """Kode HTTP dari error SDK; timeout/koneksi putus dianggap 503."""
    for attr in ("code", "status_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    names = {c.__name__ for c in type(exc).__mro__}
    if any("Timeout" in n or "ConnectionError" in n or "ConnectError" in n for n in names):
        return 503
    return None


def _wrap_error(exc: Exception, context: str) -> TranscribeError:
    """Spend-cap dibungkus tanpa kode 429 agar worker gagal cepat (tanpa retry
    sia-sia); rate-limit biasa tetap '429' untuk backoff worker."""
    if _is_spend_cap(exc):
        return TranscribeError(f"Kuota/spend cap Gemini habis ({context}): {exc}")
    if _is_rate_limited(exc):
        return TranscribeError(f"429 rate-limit liteLLM ({context}): {exc}", code=429)
    return TranscribeError(f"{context}: {exc}")


def _file_id_of(uploaded) -> str | None:
    if isinstance(uploaded, dict):
        fid = uploaded.get("id") or uploaded.get("file_id")
    else:
        fid = getattr(uploaded, "id", None) or getattr(uploaded, "file_id", None)
    return str(fid) if fid else None


def _lite_response_text(resp) -> str:
    try:
        choices = resp["choices"] if isinstance(resp, dict) else resp.choices
        message = choices[0]["message"] if isinstance(choices[0], dict) else choices[0].message
        content = message["content"] if isinstance(message, dict) else message.content
    except Exception:
        return ""
    if content is None:
        return ""
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                parts.append(str(part.get("text") or part.get("content") or ""))
            else:
                parts.append(str(getattr(part, "text", "") or getattr(part, "content", "") or ""))
        return "".join(parts)
    return str(content)


class DirectGeminiProvider:
    """Jalur google-genai langsung: upload → poll ACTIVE → generate → delete."""

    name = "direct"

    def __init__(self, model=None, client=None, cfg=None):
        if isinstance(model, dict):
            cfg, model = model, model.get("model")
        self.cfg = cfg or {}
        self.model = model or self.cfg.get("model", "gemini-3.5-flash-lite")
        self.client = client

    def transcribe_chunk(self, chunk_path: Path) -> str:
        from . import transcribe as _tr  # lambat: hindari import siklik modul

        _raise_if_silent(chunk_path)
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
                raise TranscribeError(
                    f"Gemini generate_content gagal: {e}", code=_error_code(e)
                ) from e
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


class LiteLLMProvider:
    """Gemini lewat liteLLM (default). Bila gateway dikonfigurasi
    (LLM_BASE_URL), transport memakai OpenAI SDK persis seperti cm-ocr
    GatewayClient — `user` + `extra_body.metadata.tags` terbukti tercatat
    di dashboard; jalur LiteLLM SDK menelan keduanya. Tanpa gateway:
    LiteLLM Files API (create saja, tanpa poll/delete; expire 48 jam)."""

    name = "litellm"

    def __init__(self, cfg=None, *, model=None, litellm_module=None, api_key=None, client=None):
        if isinstance(cfg, str):
            model, cfg = cfg, {}
        self.cfg = cfg or {}
        self.model = model or self.cfg.get("litellm_model") or "gemini/gemini-3.5-flash-lite"
        if not str(self.model).startswith("gemini/"):
            raise TranscribeError(
                f"model liteLLM harus berawalan 'gemini/' (hanya Gemini yang diizinkan): {self.model!r}"
            )
        self.api_key = _resolve_key(api_key)
        self.gateway_key = config.env_value("LLM_API_KEY")
        raw_base = config.env_value("LLM_BASE_URL")
        self.api_base = _normalize_gateway_base(raw_base)
        _gw_ready = bool(self.gateway_key and raw_base)
        if litellm_module is None and not self.api_key and not _gw_ready:
            raise TranscribeError(
                "API key tidak ditemukan. Isi GEMINI_API_KEY/GOOGLE_GENAI_API_KEY di .env "
                "(direct), atau LLM_API_KEY+LLM_BASE_URL untuk gateway liteLLM."
            )
        self._gateway_seam = client  # test seam: gateway client palsu (OpenAI-shaped)
        if litellm_module is not None:
            self._litellm = litellm_module
        else:
            if _gw_ready:
                self._litellm = None  # gateway memakai SDK openai; import litellm berat
            else:
                import litellm  # malas: ImportError dipropagasi ke factory/dispatch

                self._litellm = litellm

    def _extra_kwargs(self) -> dict:
        extra: dict = {}
        if self.api_key:
            extra["api_key"] = self.api_key
        return extra

    def _gateway_client(self):
        """OpenAI client ala cm-ocr: base_url /v1, max_retries=0 (retry =.run_once worker).

        Client gateway yang di-inject (client=...) dipakai apa adanya; tanpa
        inject, client OpenAI asli dibuat malas dari gateway key/base."""
        if getattr(self, "_gateway_seam", None) is not None:
            return self._gateway_seam  # test seam (FakeGatewayClient)
        import openai

        self._gateway_seam = openai.OpenAI(
            base_url=self.api_base,
            api_key=self.gateway_key or self.api_key,
            max_retries=0,
            timeout=300,
        )
        return self._gateway_seam

    def _bare_model(self) -> str:
        return str(self.model).removeprefix("gemini/")

    def _gateway_model(self) -> str:
        return f"openai/{self._bare_model()}"

    def _split_inline_pieces(self, chunk_path: Path, piece_sec: float = 120.0) -> list[Path]:
        """Potong chunk besar jadi keping inline-aman via stream-copy (tanpa
        decode/encode bila codec cocok); gagal copy -> AAC 64k sekali jalan."""
        from . import transcribe as _tr

        duration = _tr._probe_duration(chunk_path)
        if not duration or duration <= piece_sec:
            return [chunk_path]
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return [chunk_path]
        from . import paths as _paths

        pieces: list[Path] = []
        starts = [i * piece_sec for i in range(int(duration // piece_sec) + 1)]
        for i, start in enumerate(starts):
            if start >= duration:
                break
            out = _paths.tmp_dir() / f"{chunk_path.stem}_gw{i}.m4a"
            length = min(piece_sec, duration - start)
            rc = subprocess.run(
                [ffmpeg, "-y", "-ss", str(start), "-i", str(chunk_path),
                 "-t", str(length), "-map", "0:a:0", "-vn", "-c:a", "copy", str(out)],
                capture_output=True,
            )
            if rc.returncode != 0 or not out.exists():
                rc = subprocess.run(
                    [ffmpeg, "-y", "-ss", str(start), "-i", str(chunk_path),
                     "-t", str(length), "-map", "0:a:0", "-vn",
                     "-c:a", "aac", "-b:a", "64k", str(out)],
                    capture_output=True,
                )
            if rc.returncode != 0 or not out.exists():
                for p in pieces:
                    p.unlink(missing_ok=True)
                raise RuntimeError(f"ffmpeg gagal memecah chunk gateway: {chunk_path.name}")
            pieces.append(out)
        return pieces or [chunk_path]

    def _direct_chunk(self, chunk_path: Path, cause: Exception | None = None) -> str:
        """Fallback google-genai untuk chunk ini (aman: belum ada generation
        yang tertagih bila kegagalan terjadi sebelum completion sukses)."""
        from . import transcribe as _tr

        print(
            "liteLLM gagal untuk chunk ini; fallback ke direct (google-genai).",
            file=sys.stderr,
        )
        # Error pertama ikut dilaporkan: kegagalan fallback (sering hanya "API key
        # tidak ada") menutupi penyebab sebenarnya di gateway.
        origin = f" (awalnya: {type(cause).__name__}: {cause})" if cause else ""
        cause_code = _error_code(cause) if cause else None
        try:
            return DirectGeminiProvider(
                model=self._bare_model(), client=_tr._make_client()
            ).transcribe_chunk(chunk_path)
        except TranscribeError as e:
            # Dibungkus agar tidak terdeteksi fatal worker: fallback gagal =
            # job ini saja yang gagal (bisa di-retry), bukan config global mati.
            raise TranscribeError(
                f"fallback direct gagal: {e}{origin}", code=cause_code or e.code
            ) from e
        except Exception as e:
            raise TranscribeError(
                f"fallback direct gagal: {type(e).__name__}: {e}{origin}",
                code=cause_code or _error_code(e),
            ) from e

    def transcribe_chunk(self, chunk_path: Path) -> str:
        from . import transcribe as _tr  # lambat: hindari import siklik modul

        supports = getattr(self._litellm, "supports_audio_input", None)
        if callable(supports):
            try:
                supported = supports(self.model)
            except Exception as e:
                raise _wrap_error(e, "liteLLM supports_audio_input gagal") from e
            if supported is False:
                raise TranscribeError(f"model liteLLM {self.model} tidak mendukung input audio")
        _raise_if_silent(chunk_path)
        if not self.api_key and not self.api_base:
            raise TranscribeError(
                "API key tidak ditemukan. Isi GEMINI_API_KEY/GOOGLE_GENAI_API_KEY di .env "
                "(direct), atau LLM_API_KEY+LLM_BASE_URL untuk gateway liteLLM."
            )
        mime = _tr._audio_mime_override(chunk_path) or media.audio_mime(chunk_path) or "application/octet-stream"
        # Jangan baca seluruh chunk ke RAM di muka: passthrough video bisa
        # ratusan MB. Ukuran dari stat; byte hanya dibaca per keping kecil.
        size = chunk_path.stat().st_size

        def _messages(file_part: dict) -> list[dict]:
            return [{
                "role": "user",
                "content": [
                    {"type": "text", "text": _tr.TRANSCRIPT_PROMPT + _LITELLM_FORMAT_SUFFIX},
                    {"type": "file", "file": file_part},
                ],
            }]

        def _text_of(resp) -> str:
            text = _lite_response_text(resp).strip()
            if not text:
                raise TranscribeError(
                    "respons liteLLM tanpa teks — job ditandai gagal, tidak ada file kosong ditulis"
                )
            return text

        try:
            if self.api_base:
                # Gateway OpenAI-compatible: Files create tidak tersedia (404
                # terverifikasi) — inline base64; chunk besar dipecah dulu
                # jadi keping kecil (stream-copy) lalu digabung berurutan.
                pieces = (
                    [chunk_path]
                    if size <= GATEWAY_INLINE_MAX_BYTES
                    else self._split_inline_pieces(chunk_path)
                )
                texts: list[str] = []
                speaker = 1
                try:
                    for idx, piece in enumerate(pieces):
                        pdata = Path(piece).read_bytes()
                        if len(pdata) > GATEWAY_INLINE_MAX_BYTES:
                            raise RuntimeError("keping gateway masih terlalu besar untuk inline")
                        pmime = (
                            _tr._audio_mime_override(piece)
                            or media.audio_mime(piece)
                            or "audio/mp4"
                        )
                        encoded = base64.b64encode(pdata).decode("ascii")
                        file_part = {"file_data": f"data:{pmime};base64,{encoded}", "format": pmime}
                        resp = self._gateway_client().chat.completions.create(
                            model=self._bare_model(), messages=_messages(file_part),
                            user=_llm_end_user(self.cfg),
                            extra_body={"metadata": _llm_metadata(self.cfg)},
                            timeout=300,
                        )
                        normalized = _normalize_timestamps(
                            _text_of(resp), offset_sec=idx * 120.0
                        )
                        ensured, speaker = _ensure_speakers(normalized, speaker)
                        texts.append(ensured)
                finally:
                    for piece in pieces:
                        if piece != chunk_path:
                            piece.unlink(missing_ok=True)
                return "\n".join(texts)

            if size > INLINE_FALLBACK_MAX_BYTES:
                # create_file liteLLM butuh bytes di RAM — jangan muat file
                # besar; google-genai Files meng-stream dari path.
                return self._direct_chunk(chunk_path)
            data = Path(chunk_path).read_bytes()
            file_part = None
            try:
                uploaded = self._litellm.create_file(
                    file=(Path(chunk_path).name, data),
                    purpose="assistants",
                    custom_llm_provider="gemini",
                    **self._extra_kwargs(),
                )
                fid = _file_id_of(uploaded)
                if fid:
                    file_part = {"file_id": fid, "format": mime}
            except Exception:
                file_part = None  # fallback inline base64 di bawah ambang 20MB
            if file_part is None:
                encoded = base64.b64encode(data).decode("ascii")
                file_part = {"file_data": f"data:{mime};base64,{encoded}", "format": mime}
            resp = self._litellm.completion(
                model=self.model, messages=_messages(file_part),
                user=_llm_end_user(self.cfg),
                extra_body={"metadata": _llm_metadata(self.cfg)},
                timeout=300, **self._extra_kwargs()
            )
            return _ensure_speakers(_normalize_timestamps(_text_of(resp)))[0]
        except TranscribeError:
            raise
        except Exception as e:
            if _is_rate_limited(e):
                raise _wrap_error(e, "liteLLM gagal") from e
            # Kegagalan pra-generasi (auth/404/network) aman di-fallback:
            # completion belum sukses tertagih. Jangan fallback setelah sukses.
            return self._direct_chunk(chunk_path, cause=e)


def resolve_whisperx_device(pref: str = "auto", torch_module=None) -> tuple[str, str]:
    """(device, compute_type). Auto: CUDA bila tersedia, selain itu CPU int8.

    Ryzen iGPU (Vega, tanpa CUDA/ROCm di jalur ini) selalu jatuh ke CPU int8 —
    aman dan cepat untuk transkripsi offline; jangan asumsikan ROCm."""
    pref = str(pref or "auto").lower()
    if pref == "cpu":
        return ("cpu", "int8")
    if pref == "cuda":
        return ("cuda", "float16")
    try:
        cuda = torch_module if torch_module is not None else __import__("torch")
        if getattr(cuda, "cuda", None) is not None and cuda.cuda.is_available():
            return ("cuda", "float16")
    except Exception:
        pass
    return ("cpu", "int8")


def _fmt_mmss(seconds: float) -> str:
    total = int(round(float(seconds or 0)))
    return f"{total // 60:02d}:{total % 60:02d}"


class WhisperXProvider:
    """Transkripsi lokal offline via WhisperX (faster-whisper). Model dimuat
    sekali per proses; CPU int8 untuk mesin tanpa NVIDIA (mis. Ryzen 5500U)."""

    name = "whisperx"

    def __init__(self, cfg=None, *, whisperx_module=None):
        self.cfg = cfg or {}
        self.model_name = str(self.cfg.get("whisperx_model") or "large-v3-turbo")
        self.device, self.compute_type = resolve_whisperx_device(
            str(self.cfg.get("whisperx_device") or "auto")
        )
        self.language = self.cfg.get("whisperx_language") or None
        try:
            self.batch_size = max(1, int(self.cfg.get("whisperx_batch_size", 8)))
        except (TypeError, ValueError):
            self.batch_size = 8
        if whisperx_module is not None:
            self._whisperx = whisperx_module
        else:
            import whisperx  # eager: ImportError -> dispatch fallback

            self._whisperx = whisperx
        self._model = None
        self._lock = threading.Lock()

    def _load(self):
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is None:
                module = self._whisperx
                if module is None:
                    import whisperx as module  # malas: ImportError ke dispatch

                self._whisperx = module
                self._model = module.load_model(
                    self.model_name, self.device, compute_type=self.compute_type
                )
            return self._model

    def transcribe_chunk(self, chunk_path: Path) -> str:
        _raise_if_silent(chunk_path)
        module = self._whisperx
        model = self._load()
        if module is None:
            module = self._whisperx
        audio = module.load_audio(str(chunk_path))
        result = model.transcribe(
            audio, batch_size=self.batch_size, language=self.language
        )
        segments = result.get("segments") if isinstance(result, dict) else None
        segments = segments or []
        lines = [
            f"[{_fmt_mmss(seg.get('start', 0))}] {(seg.get('text') or '').strip()}".strip()
            for seg in segments
            if (seg.get("text") or "").strip()
        ]
        text = "\n".join(lines).strip()
        if not text:
            raise TranscribeError(
                "respons WhisperX tanpa teks — job ditandai gagal, tidak ada file kosong ditulis"
            )
        return text


def get_provider(cfg: dict | None = None, client=None, litellm_module=None):
    """Pilih provider dari cfg (default litellm). ImportError bila paket
    provider terpilih belum terpasang."""
    if cfg is None:
        cfg = config.load()
    provider_name = str(cfg.get("asr_provider", "litellm")).lower()
    if provider_name == "litellm":
        return LiteLLMProvider(cfg, litellm_module=litellm_module)
    if provider_name == "whisperx":
        return WhisperXProvider(cfg)
    if provider_name == "direct":
        return DirectGeminiProvider(model=cfg.get("model"), client=client, cfg=cfg)
    raise TranscribeError(
        f"asr_provider tidak dikenal: {provider_name!r} (litellm|direct|whisperx)"
    )
