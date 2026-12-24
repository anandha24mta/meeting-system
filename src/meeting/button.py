"""Floating record button — frontend GUI di atas core yang sama (session lock,
antrian, worker). Logika state di ButtonState (diuji unit); tkinter hanya shell."""
from __future__ import annotations

import threading
import time

try:  # tkinter opsional saat headless (WSL test) — GUI hanya butuh display
    import tkinter as tk
    from tkinter import messagebox
except ImportError:  # pragma: no cover
    tk = None
    messagebox = None

from . import config, paths, queuer, recorder, recover, session, submit

SIZE = 36
BG = "#1e1e1e"
IDLE_COLOR = "#888888"
REC_COLOR = "#e53935"
OK_COLOR = "#43a047"
WARN_COLOR = "#fb8c00"
TICK_MS = 120


class ButtonState:
    """State machine murni: idle → recording → (stop) → idle."""

    def __init__(self) -> None:
        self.phase = "idle"
        self.t0 = 0.0
        self.source: str | None = None
        self.job_id: str | None = None

    def start(self, source: str, job_id: str) -> None:
        self.phase = "recording"
        self.source = source
        self.job_id = job_id
        self.t0 = time.monotonic()

    @property
    def elapsed_sec(self) -> float:
        return time.monotonic() - self.t0 if self.phase == "recording" else 0.0

    def stop(self) -> float:
        el = self.elapsed_sec
        self.phase = "idle"
        return el


def _fmt(sec: float) -> str:
    m, s = divmod(int(sec), 60)
    return f"{m}:{s:02d}"


class FloatingButton:
    def __init__(self) -> None:
        if tk is None:
            raise RuntimeError("tkinter tidak tersedia — install python3-tk / Python dengan Tcl/Tk")
        self.state = ButtonState()
        self.rec_thread: threading.Thread | None = None
        self.rec_meta: dict | None = None
        self._alert_until = 0.0
        self._alert_text = ""
        # Dipanggil dari thread perekam: hanya set variabel, Tk digambar di _tick.
        recorder.on_event = self._on_recorder_event

        self.root = tk.Tk()
        self.root.title("meeting")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.geometry(f"{SIZE}x{SIZE}")

        cfg = config.load()
        x, y = cfg.get("button_x"), cfg.get("button_y")
        if isinstance(x, int) and isinstance(y, int):
            self.root.geometry(f"+{x}+{y}")

        self.root.configure(bg=BG)
        self.canvas = tk.Canvas(self.root, width=SIZE, height=SIZE, bg=BG,
                                highlightthickness=0)
        self.canvas.pack()
        # NB: <Button-1> dan <ButtonPress-1> adalah sinonim Tk — jangan bind dua-duanya.
        # Klik dideteksi di <ButtonRelease-1> dengan threshold drag: tekan-tahan
        # tanpa gerak >= threshold = klik; gerak = drag.
        self._press_pos = (0, 0)
        self._drag_offset = (0, 0)
        self._dragged = False
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Button-3>", self._show_context_menu)  # klik-kanan → menu Keluar
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)  # praktis tak terpanggil utk overrideredirect; posisi disimpan saat drag

        self._pulse_t = 0.0
        self._tick()

    # ---------- interaksi ----------

    def _on_press(self, ev):
        self._press_pos = (self.root.winfo_pointerx(), self.root.winfo_pointery())
        self._drag_offset = (ev.x, ev.y)  # offset dari pojok jendela — drag tanpa lompat
        self._dragged = False

    def _on_drag(self, ev):
        if not self._dragged:
            px, py = self._press_pos
            if abs(self.root.winfo_pointerx() - px) + abs(self.root.winfo_pointery() - py) < 5:
                return  # belum lewat threshold — belum dianggap drag
            self._dragged = True
        dx, dy = self._drag_offset
        x = self.root.winfo_pointerx() - dx
        y = self.root.winfo_pointery() - dy
        self.root.geometry(f"+{x}+{y}")

    def _on_release(self, ev):
        if self._dragged:
            # simpan posisi setiap selesai drag — jendela overrideredirect tidak
            # menerima WM_DELETE_WINDOW, jadi tidak ada momen "close" yang bisa dipakai
            config.update(button_x=self.root.winfo_x(), button_y=self.root.winfo_y())
            return
        # tekan-tanpa-drag = klik
        if self.state.phase == "idle":
            self._start_recording()
        elif self.state.phase == "recording":
            self._stop_recording()

    def _on_close(self):
        config.update(button_x=self.root.winfo_x(), button_y=self.root.winfo_y())
        if self.state.phase == "recording":
            session.request_stop()
            if self.rec_thread is not None:
                self.rec_thread.join(timeout=20)
            if self.rec_meta is not None:
                self._after_record_stopped()  # langsung antre, tanpa perlu pemulihan
        self.root.destroy()

    def _show_context_menu(self, ev):
        menu = tk.Menu(self.root, tearoff=0)
        if self._alert_text:
            menu.add_command(label=self._alert_text[:100], state="disabled")
        menu.add_command(label="Keluar", command=self._quit)
        menu.tk_popup(ev.x_root, ev.y_root)

    def _quit(self):
        if self.state.phase == "recording":
            if not messagebox.askyesno(
                "Keluar saat merekam?",
                "Rekaman sedang berjalan. Yakin mau keluar? Rekaman dihentikan, "
                "disimpan, dan ditranskrip.",
            ):
                return
        self._on_close()

    def _start_recording(self):
        recover.offer_recovery(
            ui_confirm=lambda msg: messagebox.askyesno("Rekaman yatim", msg)
        )
        cfg = config.load()
        source = cfg.get("default_source", "mic")
        job_id = queuer.new_record_id()
        try:
            paths.ensure_dirs()
            recorder.check_disk(paths.tmp_dir(), est_hours=3.0,
                                streams=2 if source == "both" else 1)
        except recorder.RecorderError as e:
            messagebox.showwarning("Disk penuh", str(e))
            return
        try:
            session.start({
                "source": source, "id": job_id, "wav_paths": [],
                "device": cfg.get("mic_device") or "default",
            })
        except session.SessionActiveError as e:
            messagebox.showwarning("Sesi aktif", str(e))
            return
        self.state.start(source, job_id)
        self.rec_meta = None
        self._alert_text = ""
        self.rec_thread = threading.Thread(
            target=self._record_worker, args=(source, job_id, cfg), daemon=True
        )
        self.rec_thread.start()

    def _record_worker(self, source, job_id, cfg):
        try:
            self.rec_meta = recorder.record(source, job_id, mic_device=cfg.get("mic_device"))
        except Exception as e:
            # device gagal total (RecorderError, import, disk) — jangan biarkan
            # tombol wedged merah selamanya; route ke jalur buang yang sama
            self.rec_meta = {"duration_sec": 0, "wav_paths": [], "device": str(e), "device_lost": True}
        # _tick melihat thread selesai lalu memanggil _after_record_stopped.

    def _stop_recording(self):
        session.request_stop()

    def _on_recorder_event(self, msg: str) -> None:
        self._alert_text = msg
        self._alert_until = time.monotonic() + 8.0

    def _after_record_stopped(self):
        meta = self.rec_meta or {"duration_sec": 0, "wav_paths": [], "device": "?"}
        source, job_id = self.state.source, self.state.job_id
        self.state.stop()  # tombol selalu kembali siap, apa pun yang terjadi di bawah
        if not meta.get("wav_paths"):
            paths.session_file().unlink(missing_ok=True)
            session.clear_stop_flag()
            messagebox.showwarning("Rekaman gagal", f"Tidak ada audio terekam: {meta.get('device')}")
            return
        started = (session.active() or {}).get("started_at")
        try:
            submit.submit_recording(job_id, source, meta, started)
        except Exception as e:
            messagebox.showerror(
                "Gagal menyimpan ke antrean",
                f"{e}\n\nAudio tetap ada di {paths.tmp_dir()}.",
            )
            return
        self._flash_saved()
        if meta.get("device_lost"):
            messagebox.showwarning(
                "Rekaman mungkin tidak lengkap", str(meta.get("device")))

    # ---------- render ----------

    def _flash_saved(self):
        self._saved_until = time.monotonic() + 1.5

    def _tick(self):
        if (self.state.phase == "recording" and self.rec_thread is not None
                and not self.rec_thread.is_alive()):
            self._after_record_stopped()
        self._pulse_t += 0.12
        c = self.canvas
        c.delete("all")
        w, h = SIZE, SIZE
        if self.state.phase == "recording":
            r = 9 + 2.5 * (0.5 + 0.5 * ((self._pulse_t * 2) % 2 - 1))
            c.create_oval(w/2 - r, h/2 - r, w/2 + r, h/2 + r, outline="",
                          fill=WARN_COLOR if self._alert_until > time.monotonic() else REC_COLOR)
            c.create_text(w/2, h - 6, text=_fmt(self.state.elapsed_sec),
                          fill="white", font=("Segoe UI", 6))
        elif getattr(self, "_saved_until", 0) > time.monotonic():
            r = 10
            c.create_oval(w/2 - r, h/2 - r, w/2 + r, h/2 + r, fill=OK_COLOR, outline="")
            c.create_text(w/2, h/2, text="✓", fill="white", font=("Segoe UI", 9, "bold"))
        else:
            r = 8
            c.create_oval(w/2 - r, h/2 - r, w/2 + r, h/2 + r, fill=IDLE_COLOR, outline="")
        self.root.after(TICK_MS, self._tick)

    def run(self):
        self.root.mainloop()


def run() -> None:
    FloatingButton().run()
