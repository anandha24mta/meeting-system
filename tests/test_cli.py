# tests/test_cli.py — bagian devices (file dilengkapi di Task 12)
import json
from pathlib import Path

from meeting import devices


class FakeSD:
    @staticmethod
    def query_devices():
        return [
            {"name": "Laptop Mic", "max_input_channels": 2, "max_output_channels": 0, "index": 0},
            {"name": "Speakers", "max_input_channels": 0, "max_output_channels": 2, "index": 1},
            {"name": "Jabra Headset", "max_input_channels": 1, "max_output_channels": 1, "index": 2},
        ]


class FakeLoopMic:
    def __init__(self, name, isloopback):
        self.name = name
        self.isloopback = isloopback


class FakeSC:
    @staticmethod
    def all_microphones(include_loopback=False):
        assert include_loopback is True
        return [
            FakeLoopMic("Laptop Mic", False),
            FakeLoopMic("Jabra Headset", False),
            FakeLoopMic("Speaker (Realtek) Loopback", True),
        ]


def test_list_devices_mics_and_loopback(monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "sounddevice", FakeSD)
    monkeypatch.setitem(sys.modules, "soundcard", FakeSC)
    result = devices.list_devices()
    names = [(d["kind"], d["name"]) for d in result]
    assert ("mic", "Laptop Mic") in names
    assert ("mic", "Jabra Headset") in names
    assert ("loopback", "Speaker (Realtek) Loopback") in names
    assert ("mic", "Speakers") not in names  # output-only excluded
    assert ("loopback", "Laptop Mic") not in names


def test_set_mic_persists_config(monkeypatch, meeting_home):
    devices.set_mic("Jabra Headset")
    from meeting import config
    assert config.load()["mic_device"] == "Jabra Headset"
    devices.set_mic(None)
    assert config.load()["mic_device"] is None


# ... lanjutan test_cli.py (setelah bagian devices Task 11)
import pytest

from meeting import cli, config, paths, queuer, session


@pytest.fixture
def fake_record(monkeypatch):
    """recorder.record → segera tulis WAV dummy dan kembalikan meta."""
    import numpy as np
    import soundfile as sf

    def _record(source, job_id, mic_device=None):
        paths.ensure_dirs()
        wav = paths.tmp_dir() / f"{job_id}_mic.wav"
        t = np.linspace(0, 0.2, 3200, endpoint=False)
        sf.write(wav, (0.2 * np.sin(2 * np.pi * 440 * t)).astype(np.float32), 16000, subtype="PCM_16")
        return {"duration_sec": 0.2, "wav_paths": [wav], "device": "fake", "device_lost": False}

    monkeypatch.setattr(cli.recorder, "record", _record)
    return _record


def test_record_default_uses_config_source(meeting_home, fake_record, monkeypatch, capsys):
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    rc = cli.main(["record"])
    assert rc == 0
    job_files = list(paths.queue_dir("pending").glob("*.json"))
    assert len(job_files) == 1
    job = json.loads(job_files[0].read_text(encoding="utf-8"))
    assert job["source"] == "mic"          # default config
    assert job["needs_finalization"] is True
    assert config.load()["default_source"] == "mic"


def test_record_max_workers_updates_config(meeting_home, fake_record, monkeypatch):
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    assert cli.main(["record", "--max-workers", "3"]) == 0
    assert config.load()["max_workers"] == 3


def test_record_sys_flag_updates_config(meeting_home, fake_record, monkeypatch):
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    cli.main(["record", "--sys"])
    assert config.load()["default_source"] == "sys"
    job = json.loads(list(paths.queue_dir("pending").glob("*.json"))[0].read_text(encoding="utf-8"))
    assert job["source"] == "sys"


def test_record_anti_double_start(meeting_home, monkeypatch, capsys):
    from meeting import session as sess
    sess.start({"source": "mic", "id": "x", "wav_paths": [], "device": "d"})
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    rc = cli.main(["record"])
    assert rc == 1
    err = capsys.readouterr().err  # pesan error user-facing → stderr
    assert "sesi rekam aktif" in err


def test_record_enqueue_after_stop(meeting_home, fake_record, monkeypatch):
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    rc = cli.main(["record", "--name", "standup"])
    assert rc == 0
    job = json.loads(list(paths.queue_dir("pending").glob("*.json"))[0].read_text(encoding="utf-8"))
    assert job["id"].endswith("standup")
    assert job["needs_finalization"] is True
    expected_wav = paths.tmp_dir() / f"{job['id']}_mic.wav"
    assert job["wav"] == expected_wav.relative_to(paths.home() / "data").as_posix()
    assert not paths.session_file().exists()  # session dibersihkan
    from meeting import indexmd
    assert indexmd.rows()[0]["status"] == "pending"


def test_transcribe_supported_extension_direct(meeting_home, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    src = tmp_path / "Zoom-2026-08-28.mp4"
    src.write_bytes(b"\x00" * 16)
    rc = cli.main(["transcribe", str(src)])
    assert rc == 0
    job = json.loads(list(paths.queue_dir("pending").glob("*.json"))[0].read_text(encoding="utf-8"))
    assert job["source"] == "file"
    assert job["original_path"] == str(src)
    assert job["needs_finalization"] is False
    assert src.exists()  # file asli tak tersentuh


def test_transcribe_sanitizes_exotic_filename(meeting_home, tmp_path, monkeypatch):
    """Stem dgn titik/kurung (nama file Zoom asli) → id legal, bukan traceback."""
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    src = tmp_path / "Zoom Meeting 2026-08-28 20.15.42.wav"
    src.write_bytes(b"\x00" * 16)
    rc = cli.main(["transcribe", str(src)])
    assert rc == 0
    job = json.loads(list(paths.queue_dir("pending").glob("*.json"))[0].read_text(encoding="utf-8"))
    from meeting import queuer as q
    assert q.is_valid_id(job["id"])
    assert "20_15_42" in job["id"]  # titik diganti _


def test_transcribe_unsupported_without_ffmpeg(meeting_home, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.shutil, "which", lambda x: None)
    src = tmp_path / "old.ape"
    src.write_bytes(b"\x00")
    rc = cli.main(["transcribe", str(src)])
    assert rc == 1
    assert "ffmpeg" in capsys.readouterr().err  # pesan error → stderr


def test_transcribe_ffmpeg_conversion_is_cpu_only(meeting_home, tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(cli.shutil, "which", lambda _n: "/usr/bin/ffmpeg")
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)

    def fake_run(argv, **kw):
        seen["argv"] = argv
        seen["env"] = kw.get("env", {})
        Path(argv[-1]).write_bytes(b"x")
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    src = tmp_path / "old.ape"
    src.write_bytes(b"\x00")
    assert cli.main(["transcribe", str(src)]) == 0
    assert seen["argv"][seen["argv"].index("-hwaccel") + 1] == "none"
    assert seen["argv"][seen["argv"].index("-threads") + 1] == "2"
    assert seen["env"]["OMP_NUM_THREADS"] == "1"


def test_transcribe_unsupported_with_ffmpeg_uses_which_path(meeting_home, tmp_path, monkeypatch):
    cmds = []

    def fake_run(cmd, **kw):
        cmds.append(cmd)
        from pathlib import Path
        Path(cmd[-1]).write_bytes(b"flac")
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    src = tmp_path / "old.ape"
    src.write_bytes(b"\x00")

    assert cli.main(["transcribe", str(src)]) == 0
    assert cmds[0][0] == "/usr/bin/ffmpeg"
    job = json.loads(list(paths.queue_dir("pending").glob("*.json"))[0].read_text())
    assert job["audio"].endswith("-old.ape.flac")


def test_transcribe_default_without_ffmpeg_keeps_quiet(meeting_home, tmp_path, monkeypatch, capsys):
    config.update(audio_codec="flac")
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    src = tmp_path / "zoom.mp4"
    src.write_bytes(b"fake")

    assert cli.main(["transcribe", str(src)]) == 0
    assert capsys.readouterr().err == ""


def test_aac_opt_in_without_ffmpeg_warns_and_falls_back(
    meeting_home, tmp_path, monkeypatch, capsys
):
    config.update(audio_codec="aac")
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    src = tmp_path / "zoom.mp4"
    src.write_bytes(b"fake")

    assert cli.main(["transcribe", str(src)]) == 0
    assert "winget install ffmpeg" in capsys.readouterr().err
    job = json.loads(list(paths.queue_dir("pending").glob("*.json"))[0].read_text())
    assert job["audio"] == str(src)


def test_record_aac_opt_in_without_ffmpeg_warns_and_still_enqueues(
    meeting_home, fake_record, monkeypatch, capsys
):
    config.update(audio_codec="aac")
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)

    assert cli.main(["record"]) == 0
    assert "winget install ffmpeg" in capsys.readouterr().err
    job = json.loads(list(paths.queue_dir("pending").glob("*.json"))[0].read_text())
    assert job["needs_finalization"] is True


def _fake_ffmpeg_run(video, cmds):
    def _run(cmd, **kw):
        cmds.append(cmd)
        if "-show_entries" in cmd:
            return type("R", (), {"stdout": "video\n" if video else "", "returncode": 0})()
        from pathlib import Path
        Path(cmd[-1]).write_bytes(b"remux")
        return type("R", (), {"returncode": 0})()
    return _run


def test_transcribe_mp4_video_passthrough_opt_in(meeting_home, tmp_path, monkeypatch):
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    config.update(audio_codec="aac", container="mp4")
    cmds = []
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli.subprocess, "run", _fake_ffmpeg_run(True, cmds))
    src = tmp_path / "zoom.mp4"
    src.write_bytes(b"fake")

    rc = cli.main(["transcribe", str(src)])

    assert rc == 0
    job = json.loads(list(paths.queue_dir("pending").glob("*.json"))[0].read_text())
    assert job["audio"].endswith("_passthrough.mp4")
    assert job["video_passthrough"] is True
    assert job["vfr"] is True
    assert job["codec"] == "aac"
    encode = [c for c in cmds if "-c:v" in c]
    assert len(encode) == 1
    assert encode[0][encode[0].index("-c:v") + 1] == "copy"
    assert "-vn" not in encode[0]
    assert src.read_bytes() == b"fake"


def test_transcribe_mkv_video_passthrough_opt_in(meeting_home, tmp_path, monkeypatch):
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    config.update(audio_codec="aac", container="mkv")
    cmds = []
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli.subprocess, "run", _fake_ffmpeg_run(True, cmds))
    src = tmp_path / "meet.mkv"
    src.write_bytes(b"fake")

    assert cli.main(["transcribe", str(src)]) == 0
    job = json.loads(list(paths.queue_dir("pending").glob("*.json"))[0].read_text())
    assert job["audio"].endswith("_passthrough.mkv")
    assert job["container"] == "mkv"
    assert job["video_passthrough"] is True


def test_transcribe_video_keeps_only_audio_by_default(meeting_home, tmp_path, monkeypatch):
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    cmds = []
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli.subprocess, "run", _fake_ffmpeg_run(True, cmds))
    src = tmp_path / "zoom.mp4"
    src.write_bytes(b"fake")

    assert cli.main(["transcribe", str(src)]) == 0
    job = json.loads(list(paths.queue_dir("pending").glob("*.json"))[0].read_text())
    assert job["audio"].endswith("_passthrough.m4a")
    assert job["video_passthrough"] is False
    assert not [c for c in cmds if "-c:v" in c]


def test_transcribe_audio_only_container_extracts_without_video(meeting_home, tmp_path, monkeypatch):
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    config.update(audio_codec="aac")
    cmds = []
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli.subprocess, "run", _fake_ffmpeg_run(False, cmds))
    src = tmp_path / "voice.mp4"
    src.write_bytes(b"fake")

    assert cli.main(["transcribe", str(src)]) == 0
    job = json.loads(list(paths.queue_dir("pending").glob("*.json"))[0].read_text())
    assert job["video_passthrough"] is False
    assert job["vfr"] is False
    encode = [c for c in cmds if "-vn" in c]
    assert len(encode) == 1
    assert "-c:v" not in encode[0]


def test_transcribe_no_aac_opt_in_keeps_source_untouched(meeting_home, tmp_path, monkeypatch):
    config.update(audio_codec="flac")
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    cmds = []
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli.subprocess, "run", _fake_ffmpeg_run(True, cmds))
    src = tmp_path / "zoom.mp4"
    src.write_bytes(b"fake")

    assert cli.main(["transcribe", str(src)]) == 0
    assert cmds == []
    job = json.loads(list(paths.queue_dir("pending").glob("*.json"))[0].read_text())
    assert job["audio"] == str(src)
    assert "codec" not in job


def test_transcribe_aac_opt_in_without_ffmpeg_keeps_source(meeting_home, tmp_path, monkeypatch):
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    config.update(audio_codec="aac")
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    src = tmp_path / "zoom.mp4"
    src.write_bytes(b"fake")

    assert cli.main(["transcribe", str(src)]) == 0
    job = json.loads(list(paths.queue_dir("pending").glob("*.json"))[0].read_text())
    assert job["audio"] == str(src)
    assert "video_passthrough" not in job


def test_status_counts_and_last_error(meeting_home, capsys):
    paths.ensure_dirs()
    queuer.enqueue({"id": "a", "status": "pending"})
    (paths.home() / "data" / "worker.last_error").write_text("API key invalid", encoding="utf-8")
    rc = cli.main(["status"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "pending: 1" in out
    assert "API key invalid" in out


def test_status_shows_progress_bar(meeting_home, capsys):
    import json as _json

    paths.ensure_dirs()
    queuer.enqueue({"id": "done1", "status": "pending"})
    (paths.queue_dir("pending") / "done1.json").rename(paths.queue_dir("done") / "done1.json")
    queuer.enqueue({"id": "wait1", "status": "pending"})
    proc = paths.queue_dir("pending") / "run1.json.processing"
    proc.write_text(_json.dumps({"id": "run1"}), encoding="utf-8")
    rc = cli.main(["status"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "progres [" in out and "1/3" in out and "selesai" in out
    assert "aktif: run1" in out
    assert "menunggu: 1 job" in out


def test_retry_moves_failed_back(meeting_home, monkeypatch, capsys):
    monkeypatch.setattr(cli.queuer, "spawn_worker", lambda: None)
    paths.ensure_dirs()
    (paths.queue_dir("failed") / "j1.json").write_text(
        json.dumps({"id": "j1", "status": "failed", "error": "x", "finished_at": "t"}), encoding="utf-8"
    )
    rc = cli.main(["retry"])
    assert rc == 0
    job = json.loads((paths.queue_dir("pending") / "j1.json").read_text(encoding="utf-8"))
    assert job["status"] == "pending"
    assert "error" not in job
    assert not list(paths.queue_dir("failed").glob("*.json"))
    assert "1" in capsys.readouterr().out


def test_list_reads_index(meeting_home, capsys):
    from meeting import indexmd
    indexmd.upsert({"id": "m1", "tanggal": "2026-08-29 14:00", "durasi": "0:30", "status": "done", "path": "p"})
    rc = cli.main(["list"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "m1" in out and "done" in out
