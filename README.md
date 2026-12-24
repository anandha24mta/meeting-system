# Meeting Transcriber

Rekam meeting di Windows, transkripsi otomatis — semua hasil lokal. Tiga jalur ASR tersedia (`config.json` → `asr_provider`): **LiteLLM/Gemini** (default), **direct Gemini**, dan **WhisperX lokal offline** (CPU/GPU). Rekaman dari aplikasi lain (Zoom, Teams, OBS, HP) juga bisa ditranskrip langsung lewat `meeting transcribe <file>`.

Panduan lengkap langkah demi langkah (persiapan → install → config → rekam/transkrip → E2E): [`docs/LOCAL_SETUP_AND_E2E.md`](docs/LOCAL_SETUP_AND_E2E.md). Template config siap salin: [`config.example.json`](config.example.json), rahasia: [`.env.example`](.env.example).

## Setup (ringkas)

```powershell
pip install -e .                 # atau: pip install -e .[local]  untuk WhisperX
copy .env.example .env           # isi GEMINI_API_KEY (atau GOOGLE_GENAI_API_KEY)
copy config.example.json config.json
winget install ffmpeg            # direkomendasikan — AAC/Opus/mp4/mkv
meeting --help
```

Default finalisasi: WAV direkam lalu **langsung** di-encode sekali ke AAC-LC VBR di `.m4a` (tanpa perantara FLAC). Tanpa ffmpeg, finalizer otomatis jatuh ke FLAC dan rekaman tetap berhasil. WAV sumber hanya dihapus setelah output terverifikasi bisa dibaca.

## Provider ASR

| `asr_provider` | Default model | Kapan dipakai |
|---|---|---|
| `litellm` (default) | `gemini/gemini-3.5-flash-lite` | Gemini lewat LiteLLM; hanya prefix `gemini/` yang diterima |
| `direct` | `gemini-3.5-flash-lite` | `google-genai` langsung (Files API penuh: upload → poll → generate → delete) |
| `whisperx` | `large-v3-turbo`, bahasa `id` | Offline lokal; dirancang CPU int8 / CUDA auto, cocok Ryzen iGPU |

- **LiteLLM tagging:** setiap `completion` diberi metadata `tags=["service:<service_name>", "env:<llm_env_tag>"]` (+ field `service`/`env`) agar spend-log tertelusur seperti di gateway cm-ocr. Atur via `service_name`/`llm_env_tag` di `config.json` atau env `LLM_SERVICE_NAME`/`LLM_ENV_TAG` (bila kosong → `local`).
- **Kunci:** `.env` → `GEMINI_API_KEY` utama, `GOOGLE_GENAI_API_KEY` fallback. Gateway opsional: env `LLM_BASE_URL` diteruskan sebagai `api_base`; `LLM_API_KEY` hanya bila kedua key di `.env` kosong. Key tidak pernah masuk log.
- **Fallback:** paket provider terpilih belum terpasang (`litellm`/`whisperx`) → jatuh ke jalur berikutnya dengan catatan di stderr. Error API lain **tidak** fallback (menghindari double-billing) — job gagal dan bisa di-`retry`.
- **LiteLLM Files:** create saja (Beta: tanpa poll/delete; file expire 48 jam). Chunk < 20 MB boleh jatuh ke inline base64 bila `create_file` gagal.
- **WhisperX:** model multilingual `large-v3-turbo` mendukung **Indonesia + English** (campur/code-switch tetap terbaca). Default `whisperx_language: "id"` (Indonesia utama); set `null` untuk auto-detect per chunk pada meeting dominan Inggris. Install terpisah: `pip install -e .[local]` (menarik PyTorch, besar). Diarisasi speaker **belum** disertakan.

`meta.json` mencatat `provider` aktual (`litellm`|`direct`|`whisperx`) dan `litellm_model` (null selain mode litellm).

## Pakai

```powershell
meeting record            # mode terakhir (default mic)
meeting record --sys      # audio sistem (Zoom/Meet dari speaker)
meeting record --both     # mic + sistem (stereo: mic=kiri, sistem=kanan)
meeting record --name standup
meeting transcribe "C:\path\ke\file.mp4"
meeting stop               # hentikan rekaman di terminal lain / tombol
meeting status             # antrian + sesi rekam aktif + error terakhir
meeting list               # INDEX.md
meeting retry              # failed -> antrean
meeting devices            # listing / --mic "Nama" / --mic none
meeting button             # tombol rekam melayang (tkinter)
```

Hasil: `data/output/<id>/transcript.md` + `transcript.txt` + `meta.json`, `INDEX.md` di akar data, audio final di `data/recordings/` — tidak pernah dihapus otomatis. Transkripsi berjalan di background; terminal langsung bebas setelah rekam berhenti. Dari video hanya audionya yang diambil, jadi file besar bisa langsung diberikan.

### Keandalan rekam (gaya OBS)

Rekaman ditulis sebagai **segmen WAV berputar** (`<id>_mic_000.wav`, `_001.wav`, …) alih-alih satu file raksasa: setiap segmen yang selesai ditutup utuh di disk, dan manifest `<id>_mic_segments.json` diperbarui tiap rotasi. Flush berkala (`flush_interval_sec`) membuat audio yang sudah ditulis bisa dibaca meski proses dibunuh mendadak (kill/force-quit): data tersimpan, hanya frame yang belum di-flush (≤ beberapa detik) yang hilang. **Catatan:** flush bukan `fsync` — pada mati listrik/BSOD, segmen terakhir yang belum ditutup mungkin hilang. Sesi yatim terdeteksi saat `meeting record`/`button` berikutnya dan ditawarkan pemulihan dari segmennya; segmen tidak pernah dihapus diam-diam — yang tersapu saat ID bertabrakan dipindahkan ke `tmp/discarded/`, dan finalisasi memverifikasi durasi output sebelum menghapus sumber. ID rekaman kini unik per detik + suffix acak sehingga rekaman berturut-turut tidak saling menimpa.

Saat hardware bermasalah:

- **Device macet/dicabut** — dibuka ulang otomatis sampai 10 menit; jedanya diisi hening. Mic di `mic_device` yang hilang diganti mic default Windows.
- **Speaker default berpindah** (headset dicolok) — loopback ikut pindah. Mic tidak ikut pindah selama mic lama masih hidup.
- **`--both`, satu stream mati** — stream lain tetap direkam, dengan peringatan.
- **Disk < 200 MB** — rekaman dihentikan rapi selagi masih bisa disimpan.
- **Laptop** tidak tidur otomatis selama merekam. Menutup lid tetap menidurkannya; waktu tidur tidak masuk rekaman.

Peringatan tampil di terminal (`[rekam] …`), tersimpan di field `events` job, dan membuat tombol melayang berwarna oranye.

## Format & kualitas audio

Input didukung langsung: `mp4`, `mkv`, `m4a`, `mp3`, `wav`, `flac`, `webm`, `ogg`, `opus`. Format lain dikonversi via ffmpeg bila terpasang.

| Sumber | Default | `audio_codec: flac` |
|---|---|---|
| `meeting record` | AAC-LC VBR di `.m4a`, langsung dari WAV | FLAC 16 kHz lossless |
| file `.mp4`/`.mkv` | audio saja: disalin bila sudah AAC ≤128 kbps, selain itu AAC-LC VBR | file asli apa adanya |
| file audio lain | file asli apa adanya | — |

- `container`: `auto` (default) | `m4a` | `mp4` | `mkv`. `auto` = `.m4a` (audio saja). `mp4`/`mkv` = video sumber ikut disalin.
- VBR AAC: `-q:a` (native ffmpeg) atau `-vbr` bila `libfdk_aac` ada; target ~64 kbps mono / ~128 kbps stereo, 16 kHz.
- VFR hanya dipertahankan pada jalur passthrough video sumber (`-c:v copy`); tool tidak merekam video.
- Meeting >20 menit dipecah ~15 menit dan **disalin sekejap** (`-c:a copy`, tanpa decode/encode ulang), ditranskrip paralel (default 2), digabung sesuai urutan waktu dengan penanda `Bagian`.
- Opus VBR (`codec=opus`, default fallback) untuk jalur lossless alternatif: `best` 64/128, `balanced` 32/64, `compact` 24/48 kbps (`voip`, `compression_level 10`); `archive` = FLAC.

## Config lengkap

Salin [`config.example.json`](config.example.json) → `config.json`, sesuaikan:

| Key | Default | Fungsi |
|---|---|---|
| `model` | `gemini-3.5-flash-lite` | model mode `direct` (jangan pakai `gemini-flash-latest`, sudah 404) |
| `asr_provider` | `litellm` | `litellm` \| `direct` \| `whisperx` |
| `litellm_model` | `gemini/gemini-3.5-flash-lite` | wajib prefix `gemini/` |
| `service_name` / `llm_env_tag` | `meeting-transcriber` / `""` | tag spend-log LiteLLM (`env:`, `service:`) |
| `whisperx_model` / `_device` / `_language` / `_batch_size` | `large-v3-turbo` / `auto` / `id` / `8` | model lokal multilingual; `auto` = CUDA bila ada else CPU int8 |
| `audio_codec` / `container` | `aac` / `auto` | format final rekaman |
| `codec` / `quality` | `opus` / `balanced` | jalur Opus/FLAC |
| `max_workers` / `max_parallel_chunks` / `per_job_memory_mb` / `thread_cap` | `4` / `2` / `256` / `2` | konkurensi dibatasi CPU/RAM, cegah oversubscription |
| `flush_interval_sec` | `5` | interval flush WAV saat merekam |
| `segment_sec` | `60` | rotasi segmen WAV (gaya OBS); crash hanya kehilangan segmen aktif |
| `gpu_mode` / `analysis_device` | `auto` / `cpu` | deteksi kapabilitas malas; `gpu` hanya untuk RMS audio (butuh CuPy), default CPU |
| `sample_rate` / `channels` | `16000` / `auto` | jalur Opus |

Semua punya default — `config.json` boleh kosong sebagian; file lama tetap valid.

## Resource & tuning

Worker hanya ada saat antrean tidak kosong (tidak ada daemon menetap). Jumlah worker dibatasi `min(max_workers, cpu//2, RAM/per_job)`; finalisasi/deteksi hening/pemecahan chunk diproses per blok sehingga RAM tidak sebanding durasi meeting. Benchmark lokal: `python tools/bench_resources.py --out data/bench/resources.json` dan `python tools/bench_codecs.py`.

Deteksi GPU hanya membaca kapabilitas (Intel QSV / NVIDIA NVENC / AMD VCN) tanpa mengimpor library GPU. Untuk WhisperX di laptop tanpa NVIDIA (mis. Ryzen 5 5500U + Radeon iGPU): `whisperx_device: "auto"` otomatis memakai CPU int8 — stabil, tanpa ROCm; expect lebih lambat dari real-time, naikkan `max_parallel_chunks` hanya bila RAM cukup.

## Floating record button

    meeting button

Auto-start saat login (opsional): buat shortcut `meeting button` di `shell:startup` (Win+R → `shell:startup`).

## Troubleshooting

- `ffmpeg` dibutuhkan untuk AAC/Opus/mp4/mkv dan memecah meeting panjang: `winget install ffmpeg`. Tanpa ffmpeg, rekaman jatuh ke FLAC dan file terdukung tetap diproses.
- `API key not valid` → isi `.env` dengan benar; `models/... is not found` → pakai `gemini-3.5-flash-lite`.
- Jangan jalankan `src/meeting/cli.py` langsung (`attempted relative import`) — pakai `meeting <command>` atau `python -m meeting.cli <command>`; `status` adalah subcommand, bukan `--status`.
- `whisperx tidak terpasang` → `pip install -e .[local]`; pastikan `whisperx_language` sesuai (`"id"` default, `null` = auto).
- Worker log: `data/worker.log`; error terakhir: `meeting status`.
