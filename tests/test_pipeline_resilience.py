"""Antrean, worker, dan transkripsi saat ada yang gagal di tengah jalan."""
import json
import os
import shutil
import sys

import numpy as np
import pytest
import soundfile as sf

from meeting import (
    cli, config, finalizer, media, paths, providers, queuer, recover, session,
    submit, transcribe, worker,
)
from meeting.providers import SilentAudioError, TranscribeError

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="butuh ffmpeg")


@pytest.fixture(autouse=True)
def home(meeting_home, monkeypatch):
    paths.ensure_dirs()
    monkeypatch.setattr(worker.time, "sleep", lambda s: None)
    return meeting_home


def _wav(job_id, seconds=3.0, amp=0.2):
    p = paths.tmp_dir() / f"{job_id}_mic_000.wav"
    t = np.arange(int(seconds * 16000)) / 16000
    sf.write(p, (amp * np.sin(2 * np.pi * 300 * t)).astype(np.float32), 16000)
    return p


def _job(job_id, **over):
    return {
        "id": job_id, "created_at": "2026-12-24T10:00:00", "source": "mic",
        "audio": f"recordings/{job_id}.flac", "wav": f"tmp/{job_id}_mic_000.wav",
        "original_path": None, "needs_finalization": True, "duration_sec": 3.0,
        "device": "d", "model": "m", "status": "pending", **over,
    }


def _states():
    return {s: sorted(f.name for f in paths.queue_dir(s).iterdir())
            for s in ("pending", "done", "failed")}


# ---------- worker ----------

def test_job_survives_bad_key_after_finalize(monkeypatch):
    _wav("a")
    queuer.enqueue(_job("a"))

    def bad_key(*a, **kw):
        raise TranscribeError("API key tidak ditemukan")

    monkeypatch.setattr(worker, "transcribe_audio", bad_key)
    with pytest.raises(worker.FatalWorkerError):
        worker.run_once()
    seen = []
    monkeypatch.setattr(worker, "transcribe_audio", lambda audio, job: seen.append(audio))
    worker.run_once()
    assert _states()["done"] == ["a.json"]
    assert seen[0].exists()


@needs_ffmpeg
def test_job_survives_crash_between_wav_delete_and_save(monkeypatch):
    wav = _wav("b")
    media.encode_recording_aac([wav], "b", config.load())
    assert not wav.exists()
    queuer.enqueue(_job("b"))  # JSON lama masih menunjuk WAV
    monkeypatch.setattr(worker, "transcribe_audio", lambda *a: None)
    worker.run_once()
    job = json.loads((paths.queue_dir("done") / "b.json").read_text(encoding="utf-8"))
    assert job["audio"] == "recordings/b.m4a"


def test_short_leftover_output_is_not_mistaken_for_the_recording():
    sf.write(paths.recordings_dir() / "c.flac", np.zeros(16000), 16000)
    assert finalizer.existing_output(_job("c", duration_sec=60.0)) is None


def test_corrupt_job_does_not_block_the_queue(monkeypatch):
    (paths.queue_dir("pending") / "0.json").write_text("{rusak", encoding="utf-8")
    queuer.enqueue(_job("z", needs_finalization=False))
    monkeypatch.setattr(worker, "transcribe_audio", lambda *a: None)
    assert worker.main() == 0
    assert _states() == {"pending": [], "done": ["z.json"], "failed": ["0.json.corrupt"]}


def test_repeated_unexpected_error_ends_in_failed(monkeypatch):
    queuer.enqueue(_job("e", needs_finalization=False))
    monkeypatch.setattr(worker, "process", lambda *a: (_ for _ in ()).throw(KeyError("x")))
    assert worker.main() == 0
    assert _states()["failed"] == ["e.json"] and _states()["pending"] == []


def test_claim_skips_job_taken_by_another_worker(monkeypatch):
    queuer.enqueue(_job("one"))
    queuer.enqueue(_job("two"))
    real = os.replace

    def stolen(src, dst):
        if str(src).endswith("one.json"):
            raise FileNotFoundError(src)
        return real(src, dst)

    monkeypatch.setattr(worker.os, "replace", stolen)
    assert worker._claim_next().name == "two.json.processing"


@pytest.mark.parametrize("error, calls", [
    (TranscribeError("429 RESOURCE_EXHAUSTED: requests per minute", code=429), 2),
    (TranscribeError("overloaded", code=503), 2),
    (ConnectionError("reset"), 2),
    (TranscribeError("spending cap exceeded", code=429), 1),
    (TranscribeError("400 INVALID_ARGUMENT", code=400), 1),
])
def test_only_recoverable_errors_are_retried(monkeypatch, error, calls):
    queuer.enqueue(_job("r", needs_finalization=False))
    seen = []

    def flaky(*a):
        seen.append(1)
        if len(seen) == 1:
            raise error

    monkeypatch.setattr(worker, "transcribe_audio", flaky)
    worker.run_once()
    assert len(seen) == calls


def test_temp_copy_is_removed_but_original_kept(tmp_path, monkeypatch):
    original = tmp_path / "zoom.mp4"
    original.write_bytes(b"asli")
    copy = paths.tmp_dir() / "v_passthrough.m4a"
    copy.write_bytes(b"salinan")
    queuer.enqueue(_job("v", needs_finalization=False, audio=str(copy), original_path=str(original)))
    monkeypatch.setattr(worker, "transcribe_audio", lambda *a: None)
    worker.run_once()
    assert not copy.exists() and original.exists()
    job = json.loads((paths.queue_dir("done") / "v.json").read_text(encoding="utf-8"))
    assert job["audio"] == str(original)


def test_dead_worker_does_not_count_as_active(monkeypatch):
    import time

    owner = paths.queue_dir("pending") / "x.json.processing.owner"
    owner.write_text(json.dumps({"pid": 999999, "ts": time.time()}), encoding="utf-8")
    assert queuer.active_workers() == 0


# ---------- sesi & antre ----------

def test_reused_pid_is_not_an_active_session():
    session.start({"id": "s"})
    data = json.loads(paths.session_file().read_text(encoding="utf-8"))
    assert session.active() is not None
    data["pid_started"] = "1"  # PID sama, proses lain
    paths.session_file().write_text(json.dumps(data), encoding="utf-8")
    assert session.active() is None and session.orphaned()["id"] == "s"


def test_crash_while_submitting_keeps_session_recoverable(monkeypatch):
    session.start({"id": "s"})
    monkeypatch.setattr(queuer, "enqueue", lambda job: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        submit.submit_recording(
            "s", "mic", {"wav_paths": [_wav("s")], "duration_sec": 3, "device": "d"}, None)
    assert paths.session_file().exists()


def test_no_recovery_prompt_for_already_queued_job():
    queuer.enqueue(_job("q"))
    paths.session_file().write_text(json.dumps({"pid": 999999, "id": "q"}), encoding="utf-8")
    assert recover.offer_recovery(lambda msg: pytest.fail("tidak boleh bertanya")) is None
    assert not paths.session_file().exists()


def test_enqueue_never_reuses_a_finished_id():
    (paths.queue_dir("done") / "d.json").write_text("{}", encoding="utf-8")
    job = _job("d")
    queuer.enqueue(job)
    assert job["id"] == "d-2"


def test_stop_command_ends_recording_elsewhere(monkeypatch, capsys):
    session.start({"id": "remote"})
    monkeypatch.setattr(cli.time, "sleep", lambda s: session.finish())
    assert cli.main(["stop"]) == 0
    assert "remote" in capsys.readouterr().out
    assert cli.main(["stop"]) == 0


def test_retry_skips_unreadable_job(monkeypatch, capsys):
    monkeypatch.setattr(queuer, "spawn_worker", lambda: None)
    (paths.queue_dir("failed") / "bad.json").write_text("{", encoding="utf-8")
    (paths.queue_dir("failed") / "ok.json").write_text('{"id": "ok"}', encoding="utf-8")
    assert cli.main(["retry"]) == 0
    assert _states()["pending"] == ["ok.json"]


@pytest.mark.skipif(sys.platform != "win32", reason="flag khusus Windows")
def test_worker_children_do_not_open_console_windows(monkeypatch):
    seen = []
    monkeypatch.setattr(queuer.subprocess, "Popen", lambda *a, **kw: seen.append(kw))
    queuer.spawn_worker()
    flags = seen[0]["creationflags"]
    assert flags & queuer.subprocess.CREATE_NO_WINDOW
    assert not flags & queuer.subprocess.DETACHED_PROCESS


# ---------- transkripsi ----------

@needs_ffmpeg
def test_silent_m4a_is_detected():
    quiet = media.encode_recording_aac([_wav("q", amp=0.00002)], "q", config.load())
    loud = media.encode_recording_aac([_wav("l")], "l", config.load())
    assert transcribe._is_silent(quiet) is True
    assert transcribe._is_silent(loud) is False


def test_one_sentence_in_a_long_pause_is_not_silent(tmp_path):
    data = np.zeros(16000 * 900, dtype=np.float32)
    data[16000 * 600: 16000 * 601] = 0.01
    p = tmp_path / "pause.flac"
    sf.write(p, data, 16000)
    assert transcribe._rms(p) < transcribe.SILENCE_RMS_THRESHOLD
    assert transcribe._is_silent(p) is False


class FakeProvider:
    model = "fake"

    def __init__(self, replies):
        self.replies, self.calls = replies, []

    def transcribe_chunk(self, path):
        i = int(path.stem)
        self.calls.append(i)
        if isinstance(self.replies[i], Exception):
            raise self.replies[i]
        return self.replies[i]


@pytest.fixture
def three_parts(monkeypatch):
    def prepare(audio, job_id):
        out = []
        for i in range(3):
            p = paths.tmp_dir() / f"{i}.flac"
            p.write_bytes(b"x")
            out.append((p, i * 900.0))
        return out

    monkeypatch.setattr(transcribe, "_prepare_chunks", prepare)
    monkeypatch.setattr(transcribe, "_probe_duration", lambda p: 2700.0)

    def run(replies):
        fake = FakeProvider(replies)
        monkeypatch.setattr(transcribe, "get_provider", lambda cfg: fake)
        try:
            meta = transcribe.transcribe_audio(paths.tmp_dir() / "a.flac", _job("t"))
        except TranscribeError as e:
            return fake, e, ""
        return fake, meta, (paths.output_dir() / "t" / "transcript.txt").read_text(encoding="utf-8")

    return run


def test_timestamps_count_from_the_start_of_the_meeting(three_parts):
    _, _, text = three_parts([f"[14:{i}0] Pembicara 1: x{i}" for i in range(3)])
    assert "[14:00] Pembicara 1: x0" in text
    assert "[29:10] Pembicara 1: x1" in text
    assert "[44:20] Pembicara 1: x2" in text


def test_retry_only_redoes_the_failed_part(three_parts):
    ok = [f"[14:00] Pembicara 1: x{i}" for i in range(3)]
    _, err, _ = three_parts([ok[0], ok[1], TranscribeError("overloaded", code=503)])
    assert err.code == 503
    fake, _, text = three_parts(ok)
    assert fake.calls == [2]
    assert all(f"x{i}" in text for i in range(3))
    assert not transcribe._part_cache("t").exists()


def test_silent_part_does_not_fail_the_meeting(three_parts):
    _, meta, text = three_parts(["[14:00] a", SilentAudioError("hening"), "[14:00] c"])
    assert meta["status"] == "done" and transcribe.SILENT_PART_TEXT in text
    _, err, _ = three_parts([SilentAudioError("hening")] * 3)
    assert isinstance(err, SilentAudioError)


def test_truncated_transcript_is_flagged(three_parts):
    _, meta, _ = three_parts(["[14:00] a", "[03:00] berhenti", "[14:00] c"])
    assert len(meta["warnings"]) == 1 and "18:00" in meta["warnings"][0]
    assert "Peringatan" in (paths.output_dir() / "t" / "transcript.md").read_text(encoding="utf-8")


def test_gateway_error_is_reported_with_fallback_error(monkeypatch, tmp_path):
    paths.env_file().write_text("LLM_API_KEY=k\nLLM_BASE_URL=http://gw\n", encoding="utf-8")

    class Overloaded(Exception):
        status_code = 503

    class Client:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    raise Overloaded("upstream penuh")

    monkeypatch.setitem(sys.modules, "litellm", None)  # jalur gateway tidak butuh litellm
    provider = providers.LiteLLMProvider(config.load(), client=Client())
    with pytest.raises(TranscribeError, match="upstream penuh") as err:
        provider.transcribe_chunk(_wav("g"))
    assert err.value.code == 503


@needs_ffmpeg
@pytest.mark.parametrize("rate, copied", [("96k", True), ("192k", False)])
def test_compact_video_audio_is_copied_not_reencoded(tmp_path, monkeypatch, rate, copied):
    monkeypatch.setattr(queuer, "spawn_worker", lambda: None)
    src = tmp_path / "zoom.mp4"
    media.subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=3:size=160x120",
         "-f", "lavfi", "-i", "anoisesrc=duration=3:amplitude=0.5:sample_rate=48000",
         "-c:a", "aac", "-ac", "2", "-b:a", rate, str(src)], check=True)
    assert cli.main(["transcribe", str(src)]) == 0
    job = json.loads(next(paths.queue_dir("pending").glob("*.json")).read_text(encoding="utf-8"))
    out = media.subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,channels",
         "-of", "csv=p=0", job["audio"]], capture_output=True, text=True).stdout.split()
    assert out == ["audio,2" if copied else "audio,1"]  # encode ulang = mono
