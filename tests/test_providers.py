"""Provider dispatch + liteLLM palsu (tanpa paket liteLLM asli / jaringan)."""
import base64
import sys
from types import SimpleNamespace

import pytest

from meeting import config, paths, providers, transcribe


class FakeLiteLLM:
    def __init__(self, text="Halo dari liteLLM.", supports=True, create_error=None,
                 completion_error=None, file_id="files/fake-1"):
        self.text = text
        self.supports = supports
        self.create_error = create_error
        self.completion_error = completion_error
        self.file_id = file_id
        self.create_calls = []
        self.completion_calls = []
        self.supports_calls = []

    def supports_audio_input(self, model):
        self.supports_calls.append(model)
        return self.supports

    def create_file(self, **kw):
        self.create_calls.append(kw)
        if self.create_error:
            raise self.create_error
        return SimpleNamespace(id=self.file_id)

    def completion(self, **kw):
        self.completion_calls.append(kw)
        if self.completion_error:
            raise self.completion_error
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.text))])


class FakeLiteLLMNoSupports(FakeLiteLLM):
    supports_audio_input = None  # atribut absen secara efektif (bukan callable)


class FakeGatewayClient:
    """Bentuk OpenAI SDK (chat.completions.create) — jalur gateway cm-ocr."""

    def __init__(self, text="Halo gateway."):
        self.text = text
        self.calls = []
        outer = self

        class Completions:
            def create(self, **kw):
                outer.calls.append(kw)
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=outer.text))]
                )

        self.chat = SimpleNamespace(completions=Completions())


class FakeDirectClient:
    def __init__(self, text="Halo dari direct."):
        outer = self
        self.text = text
        self.uploaded = []
        self.deleted = []

        class Files:
            def upload(self, *, file, config=None):
                outer.uploaded.append(str(file))
                return SimpleNamespace(name="files/direct-1", state="ACTIVE")

            def get(self, *, name):
                return SimpleNamespace(name=name, state="ACTIVE")

            def delete(self, *, name):
                outer.deleted.append(name)

        class Models:
            def generate_content(self, *, model, contents):
                outer.model = model
                return SimpleNamespace(text=outer.text)

        self.files = Files()
        self.models = Models()


@pytest.fixture
def key_env(meeting_home):
    paths.ensure_dirs()
    paths.env_file().write_text("GEMINI_API_KEY=test-key\n", encoding="utf-8")
    return meeting_home


@pytest.fixture
def audio_m4a(tmp_path):
    p = tmp_path / "potongan.m4a"
    p.write_bytes(b"fake-audio-bytes")
    return p


def make_job():
    return {
        "id": "2026-08-29_1400-standup",
        "created_at": "2026-08-29T14:00:05",
        "source": "mic",
        "audio": "recordings/a.m4a",
        "duration_sec": 60.0,
        "device": "Headset (Jabra)",
        "model": "gemini-3.5-flash-lite",
        "status": "pending",
    }


def _install_fake(monkeypatch, fake):
    monkeypatch.setitem(sys.modules, "litellm", fake)


def test_get_provider_defaults_to_litellm(meeting_home, monkeypatch, key_env):
    _install_fake(monkeypatch, FakeLiteLLM())
    provider = providers.get_provider(config.load())
    assert isinstance(provider, providers.LiteLLMProvider)
    assert provider.model == "gemini/gemini-3.5-flash-lite"

    direct = providers.get_provider({**config.load(), "asr_provider": "direct"})
    assert isinstance(direct, providers.DirectGeminiProvider)


def test_default_dispatch_uses_litellm_via_transcribe_audio(meeting_home, monkeypatch, key_env, audio_m4a):
    paths.ensure_dirs()
    fake = FakeLiteLLM(text="Pembicara 1: Halo semuanya.")
    _install_fake(monkeypatch, fake)
    meta = transcribe.transcribe_audio(audio_m4a, make_job())

    assert meta["provider"] == "litellm"
    assert meta["litellm_model"] == "gemini/gemini-3.5-flash-lite"
    assert len(fake.create_calls) == 1
    create_kw = fake.create_calls[0]
    assert create_kw["purpose"] == "assistants"
    assert create_kw["custom_llm_provider"] == "gemini"
    name, data = create_kw["file"]
    assert name == "potongan.m4a" and data == b"fake-audio-bytes"
    comp = fake.completion_calls[0]
    assert comp["model"] == "gemini/gemini-3.5-flash-lite"
    file_part = comp["messages"][0]["content"][1]
    assert file_part["type"] == "file"
    assert file_part["file"] == {"file_id": "files/fake-1", "format": "audio/mp4"}
    txt = (paths.output_dir() / make_job()["id"] / "transcript.txt").read_text(encoding="utf-8")
    assert "Pembicara 1: Halo semuanya." in txt


def test_direct_mode_still_works(meeting_home, monkeypatch, key_env, audio_m4a):
    paths.ensure_dirs()
    config.update(asr_provider="direct")
    fake_litellm = FakeLiteLLM()
    _install_fake(monkeypatch, fake_litellm)
    client = FakeDirectClient()
    meta = transcribe.transcribe_audio(audio_m4a, make_job(), client=client)

    assert meta["provider"] == "direct"
    assert meta["litellm_model"] is None
    assert client.uploaded == [str(audio_m4a)]
    assert client.deleted == ["files/direct-1"]
    assert fake_litellm.create_calls == [] and fake_litellm.completion_calls == []


def test_non_gemini_model_rejected(meeting_home, monkeypatch, key_env, audio_m4a):
    fake = FakeLiteLLM()
    _install_fake(monkeypatch, fake)
    cfg = {**config.load(), "litellm_model": "openai/whisper-1"}
    with pytest.raises(transcribe.TranscribeError, match="gemini/"):
        providers.get_provider(cfg).transcribe_chunk(audio_m4a)

    config.update(litellm_model="gpt-4o-audio")
    paths.ensure_dirs()
    with pytest.raises(transcribe.TranscribeError):
        transcribe.transcribe_audio(audio_m4a, make_job())
    assert fake.completion_calls == []


def test_inline_fallback_under_threshold_when_create_file_fails(meeting_home, monkeypatch, key_env, audio_m4a):
    fake = FakeLiteLLM(create_error=RuntimeError("create boom"))
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake)
    text = provider.transcribe_chunk(audio_m4a)

    assert text == "Halo dari liteLLM."
    assert len(fake.create_calls) == 1
    file_dict = fake.completion_calls[0]["messages"][0]["content"][1]["file"]
    expected = base64.b64encode(b"fake-audio-bytes").decode("ascii")
    assert file_dict["file_data"] == f"data:audio/mp4;base64,{expected}"
    assert file_dict["format"] == "audio/mp4"


def test_large_chunk_create_file_failure_raises_without_inline(meeting_home, monkeypatch, key_env, audio_m4a):
    monkeypatch.setattr(providers, "INLINE_FALLBACK_MAX_BYTES", 4)
    fake = FakeLiteLLM(create_error=RuntimeError("create boom"))
    client = FakeDirectClient(text="Chunk besar via direct.")
    monkeypatch.setattr(transcribe, "_make_client", lambda: client)
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake)
    # Terlalu besar untuk inline: fallback direct (bukan gagal total).
    assert provider.transcribe_chunk(audio_m4a) == "Chunk besar via direct."
    assert fake.completion_calls == []


def test_import_error_falls_back_to_direct_with_stderr_note(meeting_home, monkeypatch, key_env, audio_m4a, capsys):
    paths.ensure_dirs()
    config.update(asr_provider="litellm")
    monkeypatch.setitem(sys.modules, "litellm", None)  # import litellm -> ImportError
    client = FakeDirectClient(text="Fallback direct.")
    monkeypatch.setattr(transcribe, "_make_client", lambda: client)

    meta = transcribe.transcribe_audio(audio_m4a, make_job())
    assert meta["provider"] == "direct"
    assert meta["litellm_model"] is None
    assert "fallback" in capsys.readouterr().err.lower()
    txt = (paths.output_dir() / make_job()["id"] / "transcript.txt").read_text(encoding="utf-8")
    assert "Fallback direct." in txt


def test_factory_raises_import_error_when_litellm_missing(meeting_home, monkeypatch):
    paths.env_file().parent.mkdir(parents=True, exist_ok=True)
    paths.env_file().write_text("GEMINI_API_KEY=test-key\n", encoding="utf-8")
    monkeypatch.setitem(sys.modules, "litellm", None)
    with pytest.raises(ImportError):
        providers.get_provider({**config.load(), "asr_provider": "litellm"})


def test_google_genai_api_key_fallback_and_gemini_priority(meeting_home):
    paths.env_file().write_text("GOOGLE_GENAI_API_KEY='google-key'\n", encoding="utf-8")
    assert config.api_key() == "google-key"
    paths.env_file().write_text(
        'GOOGLE_GENAI_API_KEY="google-key"\nGEMINI_API_KEY="gemini-key"\n', encoding="utf-8"
    )
    assert config.api_key() == "gemini-key"


def test_litellm_rate_error_surfaces_429(meeting_home, monkeypatch, key_env, audio_m4a):
    fake = FakeLiteLLM(completion_error=RuntimeError("429 quota exceeded"))
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake)
    with pytest.raises(transcribe.TranscribeError) as excinfo:
        provider.transcribe_chunk(audio_m4a)
    assert "429" in str(excinfo.value)
    assert excinfo.value.code == 429


def test_litellm_empty_text_raises(meeting_home, monkeypatch, key_env, audio_m4a):
    fake = FakeLiteLLM(text="   ")
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake)
    with pytest.raises(transcribe.TranscribeError, match="tanpa teks"):
        provider.transcribe_chunk(audio_m4a)


def test_litellm_unsupported_audio_input_rejected_without_upload(meeting_home, monkeypatch, key_env, audio_m4a):
    fake = FakeLiteLLM(supports=False)
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake)
    with pytest.raises(transcribe.TranscribeError, match="input audio"):
        provider.transcribe_chunk(audio_m4a)
    assert fake.create_calls == []


def test_litellm_without_supports_attr_still_works(meeting_home, monkeypatch, key_env, audio_m4a):
    fake = FakeLiteLLMNoSupports()
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake)
    assert provider.transcribe_chunk(audio_m4a) == "Halo dari liteLLM."


def test_llm_api_key_env_fallback_when_no_env_key(meeting_home, monkeypatch, audio_m4a):
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.setenv("LLM_API_KEY", "gateway-key")
    fake = FakeLiteLLM()
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake)
    assert provider.api_key == "gateway-key"
    assert provider.transcribe_chunk(audio_m4a) == "Halo dari liteLLM."
    assert fake.completion_calls[0]["api_key"] == "gateway-key"
    assert "api_base" not in fake.completion_calls[0]


def test_llm_base_url_passed_as_api_base(meeting_home, monkeypatch, key_env, audio_m4a):
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:4000")
    fake = FakeLiteLLM()
    gw = FakeGatewayClient()
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake, client=gw)
    provider.transcribe_chunk(audio_m4a)
    # Gateway via OpenAI SDK (seperti cm-ocr): tanpa create_file, model bare,
    # user + extra_body.metadata.tags utuh ke wire.
    assert fake.create_calls == [] and fake.completion_calls == []
    assert len(gw.calls) == 1
    assert gw.calls[0]["model"] == "gemini-3.5-flash-lite"
    assert gw.calls[0]["user"] == "svc-meeting-transcriber"
    file_dict = gw.calls[0]["messages"][0]["content"][1]["file"]
    assert file_dict["file_data"].startswith("data:audio/mp4;base64,")


def test_gateway_large_chunk_falls_back_to_direct(meeting_home, monkeypatch, key_env, audio_m4a, capsys):
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:4000")
    monkeypatch.setattr(providers, "GATEWAY_INLINE_MAX_BYTES", 4)
    fake = FakeLiteLLM()
    client = FakeDirectClient(text="Direct fallback besar.")
    monkeypatch.setattr(transcribe, "_make_client", lambda: client)
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake)
    assert provider.transcribe_chunk(audio_m4a) == "Direct fallback besar."
    assert fake.completion_calls == []
    assert "fallback" in capsys.readouterr().err.lower()


def test_gateway_large_chunk_splits_inline_pieces(meeting_home, monkeypatch, key_env, audio_m4a, tmp_path):
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:4000")
    monkeypatch.setattr(providers, "GATEWAY_INLINE_MAX_BYTES", 14)
    pieces = []
    for i, content in enumerate((b"piece-one", b"piece-two")):
        p = tmp_path / f"gw{i}.m4a"
        p.write_bytes(content)
        pieces.append(p)
    fake = FakeLiteLLM(text="Halo gateway.")
    gw = FakeGatewayClient(text="Halo gateway.")
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake, client=gw)
    monkeypatch.setattr(provider, "_split_inline_pieces", lambda path: pieces)
    text = provider.transcribe_chunk(audio_m4a)
    assert text == "Halo gateway.\nHalo gateway."
    assert len(gw.calls) == 2
    assert fake.create_calls == [] and fake.completion_calls == []
    assert all(not p.exists() for p in pieces)  # keping sementara dibersihkan


def test_normalize_timestamps_matches_direct_format():
    messy = (
        "[ 0m2s827ms ] Oke mulai.\n"
        "[0m7s257ms] Kedua.\n"
        "[ 1m9s37ms - 1m14s17ms ] Rentang dibuang.\n"
        "[00:03] Sudah benar.\n"
        "[0:01:05] Jam dipadatkan."
    )
    out = providers._normalize_timestamps(messy)
    assert out.splitlines() == [
        "[00:02] Oke mulai.",
        "[00:07] Kedua.",
        "[01:09] Rentang dibuang.",
        "[00:03] Sudah benar.",
        "[01:05] Jam dipadatkan.",
    ]
    shifted = providers._normalize_timestamps("[0m3s16ms] Keping dua.", offset_sec=120)
    assert shifted == "[02:03] Keping dua."


def test_ensure_speakers_fills_and_carries():
    text = (
        "[00:02] Halo.\n"
        "[00:07] Pembicara 2: Jawab.\n"
        "[00:09] Lanjut dua.\n"
        "baris preamble tanpa cap waktu"
    )
    ensured, last = providers._ensure_speakers(text)
    assert ensured.splitlines() == [
        "[00:02] Pembicara 1: Halo.",
        "[00:07] Pembicara 2: Jawab.",
        "[00:09] Pembicara 2: Lanjut dua.",
        "baris preamble tanpa cap waktu",
    ]
    assert last == 2
    carried, _ = providers._ensure_speakers("[00:03] Keping berikut.", start_speaker=last)
    assert carried == "[00:03] Pembicara 2: Keping berikut."


def test_gateway_messy_output_normalized_with_speakers(meeting_home, monkeypatch, key_env, audio_m4a):
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:4000")
    fake = FakeLiteLLM(
        text="[ 0m2s827ms ] Oke mulai.\n[0m7s257ms] Pembicara 2: Siap."
    )
    gw = FakeGatewayClient(text="[ 0m2s827ms ] Oke mulai.\n[0m7s257ms] Pembicara 2: Siap.")
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake, client=gw)
    text = provider.transcribe_chunk(audio_m4a)
    assert text == "[00:02] Pembicara 1: Oke mulai.\n[00:07] Pembicara 2: Siap."
    prompt = gw.calls[0]["messages"][0]["content"][0]["text"]
    assert "FORMAT WAJIB" in prompt and "Pembicara N" in prompt


def test_litellm_failure_falls_back_to_direct(meeting_home, monkeypatch, key_env, audio_m4a, capsys):
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    fake = FakeLiteLLM(
        create_error=RuntimeError("404 page not found"),
        completion_error=RuntimeError("404 page not found"),
    )
    client = FakeDirectClient(text="Direct fallback.")
    monkeypatch.setattr(transcribe, "_make_client", lambda: client)
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake)
    assert provider.transcribe_chunk(audio_m4a) == "Direct fallback."
    assert "fallback" in capsys.readouterr().err.lower()


def test_silent_audio_rejected_before_litellm_upload(meeting_home, monkeypatch, key_env, tmp_path):
    import numpy as np
    import soundfile as sf

    silent = tmp_path / "silent.flac"
    sf.write(str(silent), np.zeros(16000, dtype="float32"), 16000, format="FLAC")
    fake = FakeLiteLLM()
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake)
    with pytest.raises(transcribe.TranscribeError, match="hening"):
        provider.transcribe_chunk(silent)
    assert fake.create_calls == [] and fake.completion_calls == []


def test_litellm_completion_tagged_with_env_and_service(meeting_home, monkeypatch, key_env, audio_m4a):
    monkeypatch.delenv("LLM_ENV_TAG", raising=False)
    monkeypatch.delenv("LLM_SERVICE_NAME", raising=False)
    monkeypatch.delenv("LLM_END_USER", raising=False)
    fake = FakeLiteLLM()
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake)
    provider.transcribe_chunk(audio_m4a)
    call = fake.completion_calls[0]
    assert call["user"] == "svc-meeting-transcriber"
    meta = call["extra_body"]["metadata"]
    assert meta["tags"] == [
        "env:dev", "profile:meeting-transcription", "service:svc-meeting-transcriber"
    ]
    assert meta["service"] == "svc-meeting-transcriber" and meta["env"] == "dev"

    monkeypatch.setenv("LLM_ENV_TAG", "staging")
    monkeypatch.setenv("LLM_SERVICE_NAME", "meeting-api")
    fake2 = FakeLiteLLM()
    provider2 = providers.LiteLLMProvider(config.load(), litellm_module=fake2)
    provider2.transcribe_chunk(audio_m4a)
    assert fake2.completion_calls[0]["extra_body"]["metadata"]["tags"] == [
        "env:staging", "profile:meeting-transcription", "service:svc-meeting-api"
    ]


def test_whisperx_device_resolution():
    assert providers.resolve_whisperx_device("cpu") == ("cpu", "int8")
    assert providers.resolve_whisperx_device("cuda") == ("cuda", "float16")
    no_cuda = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False))
    assert providers.resolve_whisperx_device("auto", no_cuda) == ("cpu", "int8")
    yes_cuda = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: True))
    assert providers.resolve_whisperx_device("auto", yes_cuda) == ("cuda", "float16")


class FakeWhisperXModel:
    def transcribe(self, audio, batch_size=8, language=None):
        assert language == "id"  # Indonesia utama dari config default
        return {"segments": [
            {"start": 0.0, "text": " Halo semuanya. "},
            {"start": 65.2, "text": "Rapat dimulai."},
        ]}


class FakeWhisperX:
    def load_model(self, name, device, compute_type=None):
        self.loaded = (name, device, compute_type)
        return FakeWhisperXModel()

    def load_audio(self, path):
        return f"audio:{path}"


def test_whisperx_provider_formats_segments(meeting_home, key_env, audio_m4a):
    fake = FakeWhisperX()
    cfg = {**config.load(), "whisperx_device": "cpu"}
    provider = providers.WhisperXProvider(cfg, whisperx_module=fake)
    # load_audio/load_model dipanggil malas; model ter-cache sekali
    text = provider.transcribe_chunk(audio_m4a)
    assert text == "[00:00] Halo semuanya.\n[01:05] Rapat dimulai."
    assert fake.loaded[0] == "large-v3-turbo"
    assert fake.loaded[1] == "cpu" and fake.loaded[2] == "int8"


def test_whisperx_missing_falls_back_via_transcribe_audio(meeting_home, monkeypatch, key_env, audio_m4a, capsys):
    paths.ensure_dirs()
    config.update(asr_provider="whisperx")
    monkeypatch.setitem(sys.modules, "whisperx", None)
    monkeypatch.setitem(sys.modules, "litellm", FakeLiteLLM())
    meta = transcribe.transcribe_audio(audio_m4a, make_job())
    assert meta["provider"] == "litellm"
    assert "whisperx" in capsys.readouterr().err.lower()


def test_gateway_keys_read_from_env_file_without_shell_env(meeting_home, monkeypatch, audio_m4a):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    paths.ensure_dirs()
    paths.env_file().write_text(
        "LLM_BASE_URL=http://localhost:4000\nLLM_API_KEY=file-gateway-key\n",
        encoding="utf-8",
    )
    fake = FakeLiteLLM()
    gw = FakeGatewayClient()
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake, client=gw)
    assert provider.gateway_key == "file-gateway-key"
    assert provider.api_base == "http://localhost:4000/v1"
    provider.transcribe_chunk(audio_m4a)
    assert len(gw.calls) == 1
    assert fake.completion_calls == []


def test_gateway_only_file_keys_no_shell_env(meeting_home, monkeypatch, audio_m4a):
    """Gateway-only .env (tanpa GEMINI key/file): provider jalan via gateway."""
    for name in ("GEMINI_API_KEY", "GOOGLE_GENAI_API_KEY", "LLM_API_KEY", "LLM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    paths.ensure_dirs()
    paths.env_file().write_text(
        "LLM_BASE_URL=http://localhost:4000\nLLM_API_KEY=file-gateway-key\n",
        encoding="utf-8",
    )
    gw = FakeGatewayClient(text="Halo gateway saja.")
    provider = providers.LiteLLMProvider(config.load(), litellm_module=FakeLiteLLM(), client=gw)
    assert provider.transcribe_chunk(audio_m4a) == "Halo gateway saja."
    assert len(gw.calls) == 1


def test_fallback_direct_key_error_is_not_fatal_prefix(meeting_home, monkeypatch, key_env, audio_m4a):
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:4000")
    fake = FakeLiteLLM(completion_error=RuntimeError("gateway down"))
    provider = providers.LiteLLMProvider(config.load(), litellm_module=fake)

    def no_key():
        raise transcribe.TranscribeError("API key Gemini tidak ditemukan. Isi GEMINI_API_KEY di .env")

    monkeypatch.setattr(transcribe, "_make_client", no_key)
    with pytest.raises(transcribe.TranscribeError) as excinfo:
        provider.transcribe_chunk(audio_m4a)
    # Worker hanya fatal bila pesan DIAWALI "API key" — fallback dibungkus.
    assert str(excinfo.value).startswith("fallback direct gagal")
