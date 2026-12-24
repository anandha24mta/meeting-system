# Panduan lengkap: persiapan → install → config → pakai → E2E

Meeting Transcriber merekam audio meeting (mic / audio sistem Windows) atau
mentranskripsikan file rekaman dari aplikasi lain (Zoom, Teams, OBS, HP),
lalu menyimpan transkrip verbatim berbahasa Indonesia + timestamp di disk lokal.

Tiga jalur ASR (`config.json` → `asr_provider`):

| Provider | Default? | Mesin lokal? | Butuh |
|---|---|---|---|
| `litellm` | **Ya** | Tidak — cloud Gemini via LiteLLM | `GEMINI_API_KEY`, internet |
| `direct` | Tidak | Tidak — cloud Gemini via `google-genai` | `GEMINI_API_KEY`, internet |
| `whisperx` | Tidak | **Ya — offline penuh** | `pip install -e .[local]`, unduh model sekali |

Panduan ini langkah demi langkah untuk Windows native dan WSL2/Linux.

---

## 1. Persiapan

1. **Python 3.10+** — cek: `python --version` (Windows: `py --version`).
2. **Git** + akses GitHub HTTPS — repo ini publik, clone cukup pakai HTTPS.
3. **ffmpeg + ffprobe** — wajib untuk AAC/Opus, mp4/mkv, dan memecah meeting panjang:
   - Windows: `winget install ffmpeg` lalu tutup/buka terminal baru.
   - WSL/Linux: `sudo apt install ffmpeg` (atau `brew install ffmpeg` di macOS).
   - Verifikasi: `ffmpeg -version` dan `ffprobe -version`.
4. **Kunci API Gemini** (hanya untuk mode cloud) — buat di Google AI Studio,
   simpan untuk Langkah 3. Mode `whisperx` tidak butuh kunci/internet setelah
   model WhisperX terunduh sekali.
5. **Ruang disk** — WAV sementara ±115 MB/jam/stream; final AAC ≈14–29 MB/jam
   mono. Sediakan beberapa GB kosong untuk unduhan model WhisperX bila dipakai
   (`large-v3-turbo` ±1,5 GB, plus PyTorch dari extra `[local]`).

## 2. Install

### Windows (PowerShell)

```powershell
git clone https://github.com/anandha24mta/meeting-system.git
cd meeting-system
py -m venv .venv
.\.venv\Scripts\pip install -e .            # cloud (litellm+direct)
# .\.venv\Scripts\pip install -e .[local]   # + WhisperX offline (berat)
.\.venv\Scripts\meeting --help
```

Alternatif dengan uv (mengelola venv sendiri):

```powershell
uv run meeting --help        # uv membuat .venv + install project otomatis
```

### WSL2 / Linux

```bash
git clone https://github.com/anandha24mta/meeting-system.git
cd meeting-system
python3 -m venv .venv
. .venv/bin/activate
pip install -e .             # atau: pip install -e .[local]
meeting --help
```

> Jangan jalankan `src/meeting/cli.py` langsung — modul ini memakai relative
> import paket sehingga gagal (`attempted relative import with no known parent
> package`). Selalu pakai entry point `meeting <command>` atau
> `python -m meeting.cli <command>`.

## 3. Konfigurasi (`.env` + `config.json`)

### 3a. Rahasia — `.env` (di root data, default root repo)

```powershell
copy .env.example .env
notepad .env
```

```dotenv
GEMINI_API_KEY=isi-kunci-asli-di-sini
# Fallback (hanya bila GEMINI_API_KEY kosong):
# GOOGLE_GENAI_API_KEY=isi-kunci-asli-di-sini
# Tag spend-log LiteLLM (traceable per env + service):
# LLM_ENV_TAG=local
# LLM_SERVICE_NAME=meeting-transcriber
# Opsional — gateway LiteLLM sebagai env shell:
# LLM_BASE_URL=http://localhost:4000
# LLM_API_KEY=isi-kunci-gateway
```

Urutan kunci: `GEMINI_API_KEY` → `GOOGLE_GENAI_API_KEY` → env `LLM_API_KEY`
(terakhir hanya bila dua pertama kosong). Key tidak pernah masuk log/`config.json`.

### 3b. Preferensi — `config.json`

```powershell
copy config.example.json config.json
notepad config.json
```

| Key | Default | Arti |
|---|---|---|
| `model` | `gemini-3.5-flash-lite` | model mode `direct`. Jangan pakai `gemini-flash-latest` (sudah 404) |
| `asr_provider` | `litellm` | `litellm` \| `direct` \| `whisperx` |
| `litellm_model` | `gemini/gemini-3.5-flash-lite` | hanya prefix `gemini/` diterima |
| `service_name` / `llm_env_tag` | `meeting-transcriber` / `""` | tag `service:`/`env:`; kosong → env `LLM_*` → `local` |
| `whisperx_model` | `large-v3-turbo` | multilingual (Indonesia + English) |
| `whisperx_device` | `auto` | `auto`/`cuda`/`cpu`; tanpa NVIDIA → CPU int8 |
| `whisperx_language` | `"id"` | Indonesia utama; `null` = auto-detect per chunk |
| `whisperx_batch_size` | `8` | batch inference WhisperX |
| `audio_codec` / `container` | `aac` / `auto` | final `.m4a` langsung; `flac` = lossless |
| `codec` / `quality` | `opus` / `balanced` | jalur Opus (`best`/`balanced`/`compact`/`archive`) |
| `max_workers` / `max_parallel_chunks` | `4` / `2` | konkurensi (dibatasi CPU/RAM) |
| `per_job_memory_mb` / `thread_cap` | `256` / `2` | anggaran RAM + cap thread BLAS/ffmpeg |
| `flush_interval_sec` | `5` | flush WAV saat merekam (detik) |
| `segment_sec` | `60` | rotasi segmen WAV ala OBS (1–3600); audio ter-flush selamat dari kill, mati listrik bisa kehilangan segmen aktif |
| `gpu_mode` / `analysis_device` | `auto` / `cpu` | deteksi malas; `gpu` hanya RMS audio (CuPy) |
| `sample_rate` / `channels` | `16000` / `auto` | jalur Opus |

Semua punya default — file boleh diisi sebagian; file lama tanpa key baru tetap valid.

### 3c. Lokasi data (`MEETING_HOME`)

Default root = folder repo. Override (mis. drive lain / instalasi persisten):

```powershell
$env:MEETING_HOME = "D:\MTA\Project_n_Product\meeting-e2e-data"
meeting status
```

Struktur di bawahnya: `data/recordings/`, `data/queue/{pending,done,failed}/`,
`data/output/<id>/`, `data/tmp/`, `INDEX.md`, `config.json`, `.env`.

## 4. Pemeriksaan pertama

```bash
meeting --help
meeting status
meeting devices
```

`status` menampilkan antrean + sesi rekam aktif + error worker terakhir.
`devices` mendaftar mic/loopback (Windows). Di WSL tanpa device audio,
`record` tidak bisa dipakai — gunakan `transcribe` pada file (Langkah 6).

## 5. Merekam (Windows native)

```powershell
meeting record              # mode terakhir (default mic)
meeting record --sys        # audio sistem / loopback (Zoom/Meet dari speaker)
meeting record --both       # mic (kiri) + sistem (kanan), satu job stereo
meeting record --name standup
meeting record --max-workers 2
```

- Berhenti dengan **Ctrl+C**, atau `meeting stop` dari terminal lain. Terminal langsung bebas (biasanya <2 detik; worst-case ±16 detik bila
  device hang); finalisasi + transkripsi jalan di background oleh worker terpisah.
- Anti-dobel: mulai rekam kedua saat sesi aktif ditolak dengan pesan jelas.
- Crash di tengah sesi: WAV incremental selamat; perintah `record` berikutnya
  menawarkan pemulihan sesi yatim.
- Alternatif tanpa mengetik: `meeting button` (tombol melayang tkinter).
  Auto-start saat login: shortcut ke `shell:startup` (Win+R → `shell:startup`).

## 6. Transkrip file dari recorder lain

Format langsung: `mp4`, `mkv`, `m4a`, `mp3`, `wav`, `flac`, `webm`, `ogg`, `opus`.
Format lain dikonversi via ffmpeg bila terpasang.

```powershell
meeting transcribe "C:\path\ke\Zoom-meeting.mp4"
meeting transcribe "C:\path\ke\recording.m4a"
meeting status
meeting list
meeting retry               # job failed -> antrean lagi
```

Video besar bisa langsung diberikan: hanya audionya yang diambil, dan salinan
sementaranya dihapus setelah transkrip jadi.

Perilaku otomatis di dalam worker:

- Meeting >20 menit dipecah ±15 menit, dipotong `{ -c:a copy }` untuk format
  lossy (tanpa decode/encode ulang), ditranskrip paralel (default 2), digabung
  berurutan dengan penanda `--- Bagian N (mulai ≈ ...) ---`; timestamp dihitung dari awal rapat.
- Audio nyaris hening total ditolak sebelum upload (Gemini terbukti
  mengarang transkrip dari keheningan).
- 429, 5xx, timeout: backoff 60 dtk lalu 5 menit (maks 2 retry); bagian yang sudah
  jadi tidak diulang. Batas biaya bulanan langsung gagal tanpa retry.
- Hasil: `data/output/<id>/transcript.md` (+ `.txt`, `meta.json`), baris
  `INDEX.md` per transisi status. Audio final **tidak pernah** dihapus otomatis.

## 7. Provider secara detail

### 7a. LiteLLM (default, Gemini-only)

```json
{ "asr_provider": "litellm", "litellm_model": "gemini/gemini-3.5-flash-lite" }
```

- Upload lewat LiteLLM Files API (`create_file`), lalu `completion` dengan
  `file_id`. API ini Beta (create saja; tanpa poll/delete — file expire 48 jam).
- Chunk kecil (<20 MB) boleh inline base64 bila `create_file` gagal.
- Setiap `completion` membawa metadata tag:
  `{"tags": ["service:meeting-transcriber", "env:local"], ...}` —
  sesuaikan lewat `service_name`/`llm_env_tag` atau env `LLM_SERVICE_NAME`/
  `LLM_ENV_TAG` agar spend-log tertelusur per service+env (pola gateway cm-ocr).
- Gateway opsional: set env `LLM_BASE_URL` (+ `LLM_API_KEY`) — diteruskan
  sebagai `api_base`/key ke LiteLLM.
- Paket `litellm` belum terpasang → otomatis fallback ke `direct` (catatan di
  stderr). Error API lain tidak fallback (cegah double-billing).

### 7b. Direct google-genai

```json
{ "asr_provider": "direct", "model": "gemini-3.5-flash-lite" }
```

Jalur klasik: `files.upload` → poll `ACTIVE` → `generate_content` → `delete`.
Paling lengkap (poll/delete penuh); pakai bila LiteLLM bermasalah.

### 7c. WhisperX lokal offline

```powershell
pip install -e .[local]
```

```json
{
  "asr_provider": "whisperx",
  "whisperx_model": "large-v3-turbo",
  "whisperx_device": "auto",
  "whisperx_language": "id",
  "whisperx_batch_size": 8
}
```

| Mesin | Device terpilih | Catatan |
|---|---|---|
| NVIDIA + CUDA | `cuda` / float16 | tercepat; butuh driver CUDA cocok |
| Ryzen 5500U (Radeon iGPU), tanpa NVIDIA | `cpu` / int8 | **sensor ini yang dipakai** — tidak ada jalur ROCm; stabil, lebih lambat dari real-time |
| CPU-only lain | `cpu` / int8 | matikan GPU probing dengan `"whisperx_device": "cpu"` |

- Model `large-v3-turbo` **multilingual**: Indonesia + English (termasuk
  code-switching dalam satu meeting). Default bahasa `"id"` (Indonesia utama);
  set `null` untuk auto-detect per chunk di meeting dominan Inggris.
- Model dimuat sekali per proses worker dan dipakai ulang antar-chunk.
- Diarisasi speaker (label Pembicara 1/2…) **belum** disertakan di versi ini —
  output WhisperX berupa segmen `[mm:ss] teks` tanpa label speaker.
- Paket belum terpasang → fallback otomatis ke LiteLLM → direct (dengan catatan).

## 8. Tuning resource

- Worker hanya hidup saat antrean tidak kosong — tidak ada daemon menetap,
  CPU/RAM idle ≈ 0.
- Konkurensi dibatasi planner: `min(max_workers, cpu//2, RAM/per_job)`.
  Naikkan `max_parallel_chunks` hanya bila RAM + kuota API cukup.
- Benchmark: `python tools/bench_resources.py --out data/bench/resources.json`,
  `python tools/bench_codecs.py`.

## 9. E2E (verifikasi end-to-end)

### 9a. Sintetis, tanpa kunci (unit + pipeline lokal)

```bash
pytest -q
```

209+ test mencakup queue, finalizer streaming, chunking stream-copy,
provider dispatch (fake LiteLLM/WhisperX), lock konkurensi, dan config.

### 9b. Nyata dengan Gemini (butuh `.env` berisi kunci valid)

1. Buat sampel bicara (opsional, bila tidak punya file rekaman):
   `edge-tts --voice id-ID-GadisNeural --text "..." --write-media sample.mp3`
   (paket `edge-tts` bersifat dev-only; atau pakai file rekaman apa pun).
2. Konversi ke WAV 16 kHz mono bila perlu:
   `ffmpeg -i sample.mp3 -ac 1 -ar 16000 sample.wav`
3. Salin WAV ke `data/tmp/<id>_mic.wav`, enqueue job `needs_finalization`
   (shape sama seperti `meeting record`), lalu jalankan worker —
   helper persisten di mesin ini: `e2e-run` / `e2e-run.cmd` (Langkah 10).
4. Verifikasi: `data/queue/done/<id>.json` ada, `meta.json` berisi
   `provider`/`codec`/`container`, isi `transcript.md` cocok dengan ucapan,
   `INDEX.md` berstatus `done`.
5. Ulangi dengan `asr_provider` lain (`litellm` ↔ `direct`) untuk regresi;
   untuk `whisperx` cukup satu job pendek setelah `pip install -e .[local]`.

### 9c. Checklist manual (Windows, per rilis)

`--mic`, `--sys`, `--both`, crash-kill di tengah sesi, back-to-back record,
`transcribe` mp4/mkv/m4a, tombol floating, anti-dobel, worker tanpa kunci
(invalid → pesan jelas, audio tetap aman untuk di-retry).

## 10. Instalasi persisten di mesin ini (referensi)

| Komponen | Lokasi |
|---|---|
| Kode tergabung (main) | `D:\MTA\Project_n_Product\meeting-system` |
| Venv persisten | `D:\MTA\Project_n_Product\.venv-meeting-e2e` |
| Data + kunci | `D:\MTA\Project_n_Product\meeting-e2e-data` (`.env` di sini) |
| CLI (WSL) | `/mnt/d/MTA/Project_n_Product/meeting-e2e` |
| CLI (Windows) | `D:\MTA\Project_n_Product\meeting-e2e.cmd` |
| E2E | `D:\MTA\Project_n_Product\e2e-run.cmd` |

```powershell
& "D:\MTA\Project_n_Product\meeting-e2e.cmd" status
& "D:\MTA\Project_n_Product\meeting-e2e.cmd" transcribe "C:\Users\M Anandha Fritama\Videos\zoom.mp4"
& "D:\MTA\Project_n_Product\e2e-run.cmd"
```

Contoh nyata yang sudah diverifikasi: video 18m42s dan 47m44s
(`2026-11-26 10-12-45.mp4`, `2026-11-26 13-05-14.mp4`) ditranskrip penuh
(47m otomatis jadi 4 chunk) dengan hasil di `data/output/`.

### Native Windows tanpa WSL (`.cmd` di repo)

Bila ingin jalan murni di Windows (tanpa `wsl.exe`), pakai launcher di
`tools/windows/` — mereka membuat `.venv-win` sendiri dan tidak menyentuh venv WSL:

```powershell
tools\windows\setup.cmd      # sekali saja: venv + pip install -e . + pytest
tools\windows\meeting.cmd status
tools\windows\test.cmd       # pytest -q
tools\windows\e2e.cmd        # E2E Gemini nyata (butuh .env di MEETING_HOME)
```

Di mesin ini tersedia pintasan di `D:\MTA\Project_n_Product\`:
`setup-win.cmd`, `meeting-win.cmd`, `test-win.cmd`, `e2e-win.cmd`
(semua memanggil script repo yang sama). `MEETING_HOME` default launcher
adalah `D:\MTA\Project_n_Product\meeting-e2e-data` — kunci tinggal di sana.

## 11. Troubleshooting

| Gejala | Penyebab & perbaikan |
|---|---|
| `API key not valid` | `.env` masih placeholder/kosong — isi `GEMINI_API_KEY` valid |
| `RESOURCE_EXHAUSTED` / spend cap habis | Kuota proyek Gemini bulanan habis (bukan rate-limit sesaat) — naikkan cap di https://ai.studio/spend atau ganti key/proyek; job gagal cepat tanpa retry sia-sia |
| `API key Gemini tidak ditemukan` (fatal) | Semua sumber kunci kosong — isi `.env`: `GEMINI_API_KEY` (direct) **atau** `LLM_API_KEY`+`LLM_BASE_URL` (gateway; kini terbaca dari file `.env`, tanpa export shell) |
| `models/gemini-flash-latest is not found` | ganti `model` → `gemini-3.5-flash-lite` |
| `Network is unreachable` ke `generativelanguage.googleapis.com` | host API tidak terjangkau dari jaringan ini (keduanya, liteLLM+direct, sama) — coba lagi nanti / jaringan lain |
| `attempted relative import with no known parent package` | jangan jalankan `src/meeting/cli.py`; pakai `meeting ...` / `python -m meeting.cli ...` |
| `unrecognized arguments: --status` | `status` adalah subcommand: `meeting status` |
| `ffmpeg tidak ditemukan` | `winget install ffmpeg`; tanpa ffmpeg rekaman jatuh ke FLAC |
| `whisperx tidak terpasang` | `pip install -e .[local]`; provider otomatis fallback ke cloud |
| Transkrip kosong/hening | sumber nyaris senyap — tool menolak sebelum upload; periksa mic/sumber |
| Worker log / error terakhir | `data/worker.log`; ringkasan via `meeting status` |
