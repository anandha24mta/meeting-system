"""Session-file lock: satu sesi rekam aktif lintas proses (CLI + floating button).
PID mati = yatim → bukan aktif; file dibiarkan utk recovery (recover.py)."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

from . import paths


class SessionActiveError(RuntimeError):
    pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        # os.kill(pid, 0) di Windows = CTRL_C_EVENT (bukan probe!) — pakai Win32 API.
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True  # EPERM di POSIX = proses ada, milik user lain
    except OSError:
        return False


def _proc_started(pid: int) -> str | None:
    """Waktu mulai proses — pembeda bila Windows memakai ulang PID yang sama."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        h = kernel32.OpenProcess(0x1000, False, pid)
        if not h:
            return None
        try:
            t = [wintypes.FILETIME() for _ in range(4)]
            if not kernel32.GetProcessTimes(h, *(ctypes.byref(x) for x in t)):
                return None
            return str((t[0].dwHighDateTime << 32) | t[0].dwLowDateTime)
        finally:
            kernel32.CloseHandle(h)
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            return f.read().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def process_alive(data: dict) -> bool:
    """True bila proses pemilik `data` (pid + pid_started) masih yang sama."""
    try:
        pid = int(data.get("pid", 0))
    except (TypeError, ValueError):
        return False
    if not _pid_alive(pid):
        return False
    recorded = data.get("pid_started")
    return not recorded or _proc_started(pid) in (None, recorded)


def process_identity() -> dict:
    pid = os.getpid()
    return {"pid": pid, "pid_started": _proc_started(pid)}


def _read() -> dict | None:
    p = paths.session_file()
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    return data if isinstance(data, dict) else None


def active() -> dict | None:
    data = _read()
    if data and process_alive(data):
        return data
    return None


def orphaned() -> dict | None:
    """Sesi yatim: file ada, PID mati."""
    data = _read()
    if data and not process_alive(data):
        return data
    return None


def start(meta: dict) -> None:
    act = active()
    if act:
        raise SessionActiveError(
            f"Masih ada sesi rekam aktif (id {act.get('id')}, mulai "
            f"{act.get('started_at')}). Hentikan dulu dengan meeting stop "
            f"/ klik tombol stop."
        )
    data = dict(meta)
    data.update(process_identity())
    data["started_at"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    p = paths.session_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)
    clear_stop_flag()


def request_stop() -> None:
    paths.ensure_dirs()
    paths.stop_flag().touch()


def stop_requested() -> bool:
    return paths.stop_flag().exists()


def clear_stop_flag() -> None:
    paths.stop_flag().unlink(missing_ok=True)


def finish() -> dict:
    data = _read()
    if data is None:
        raise SessionActiveError("tidak ada sesi rekam untuk diselesaikan")
    paths.session_file().unlink(missing_ok=True)
    clear_stop_flag()
    return data
