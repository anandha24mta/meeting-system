# Meeting Transcriber

Rekam meeting di Windows dan transkripsi otomatis via Gemini — semua hasil lokal.

## Setup

    pip install -e .
    copy .env.example .env    # isi GEMINI_API_KEY (atau GOOGLE_GENAI_API_KEY)
    winget install ffmpeg     # direkomendasikan — default AAC/m4a & format eksotis

Default: WAV direkam lalu **langsung** di-encode sekali ke AAC-LC VBR di `.m4a`
(tanpa perantara FLAC). Tanpa ffmpeg, finalizer otomatis jatuh ke FLAC dan
rekaman tetap berhasil.

## Provider ASR (liteLLM / direct)

Transkripsi Gemini-only, bisa lewat dua jalur (`config.json`):

| Key | Default | Arti |
|---|---|---|
| `asr_provider` | `litellm` | `litellm` (default) atau `direct` (google-genai langsung) |
| `litellm_model` | `gemini/gemini-2.5-flash` | model liteLLM; hanya prefix `gemini/` yang diterima |
| `model` | `gemini-2.5-flash` | model untuk mode `direct` |

API key dibaca dari `.env`: `GEMINI_API_KEY` utama, `GOOGLE_GENAI_API_KEY`
fallback (dipakai hanya bila yang utama kosong). Untuk gateway liteLLM
opsional, environment variable `LLM_BASE_URL` diteruskan sebagai `api_base`
dan `LLM_API_KEY` dipakai hanya bila kedua key di atas kosong.

Fallback: bila provider `litellm` dipilih tetapi paket `litellm` belum
terpasang, transkripsi jatuh ke `direct` dengan catatan di stderr. Error API
lain tidak fallback (menghindari double-billing) — job gagal seperti biasa.
Jalur liteLLM memakai Files API (create saja, tanpa poll/delete; file expire
48 jam di sisi provider) dan, untuk chunk < 20 MB, fallback inline base64 bila
`create_file` gagal. `meta.json` mencatat `provider` (`litellm`|`direct`) dan
`litellm_model` (null pada mode direct).

## Format

Input didukung langsung: `mp4`, `mp3`, `m4a`, `flac`, `wav`, `webm`, `ogg`,
`mkv`. Format lain dikonversi via ffmpeg bila terpasang.

| Sumber | Default | Opt-in `audio_codec: flac` |
|---|---|---|
| `meeting record` (audio-only) | AAC-LC VBR di `.m4a`, langsung dari WAV | FLAC 16 kHz lossless |
| file `.m4a`/`.mp4`/`.mkv` | remux: video `-c:v copy`, audio AAC-LC VBR | file asli dipakai apa adanya |
| file audio lain | file asli dipakai apa adanya | FLAC/AAC sesuai opts |

`config.json`:

    "audio_codec": "aac" | "flac"     (default "aac")
    "container":   "auto" | "m4a" | "mp4" | "mkv"   (default "auto")

`auto` = `.m4a` untuk rekaman audio-only, container sumber untuk input mp4/mkv.
VBR memakai `-q:a` (native ffmpeg AAC) atau `-vbr` bila `libfdk_aac` tersedia;
target ~64 kbps mono / ~128 kbps stereo. Tidak ada video capture di tool ini —
video hanya berasal dari file sumber, dan VFR hanya dipertahankan pada jalur
passthrough (`-c:v copy`), bukan pada rekaman audio-only. Rekaman audio-only
tetap mono/stereo seperti sebelumnya.

## Pakai

    meeting record            # mode terakhir (default mic)
    meeting record --sys      # audio sistem (Zoom/Meet dari speaker)
    meeting record --both     # mic + sistem
    meeting transcribe file.mp4
    meeting status            # antrian + sesi aktif
    meeting list              # INDEX.md
    meeting retry             # failed → antrian
    meeting devices           # listing / --mic "Nama"

Hasil: `data/output/<id>/transcript.md` + `INDEX.md`. Audio final di `data/recordings/` — tidak pernah dihapus otomatis.

## Resource & tuning

Semua transkripsi tetap lewat Gemini — tidak ada model lokal, GPU tidak dipakai
untuk transkripsi. Worker hanya ada saat antrean tidak kosong.

`config.json` (opsional, semua punya default):

    max_workers           4       # worker paralel maksimum (dibatasi cpu//2 dan RAM)
    max_parallel_chunks   2       # potongan meeting panjang yang diproses bersamaan
    per_job_memory_mb     256     # anggaran RAM per worker untuk pembatasan
    thread_cap            2       # OMP/MKL/OPENBLAS_NUM_THREADS
    flush_interval_sec    5       # interval flush WAV saat merekam (detik)
    gpu_mode              auto    # auto|off — hanya deteksi kapabilitas, malas
    analysis_device       cpu     # cpu|gpu — GPU hanya untuk RMS audio (butuh CuPy)

Contoh: `meeting record --max-workers 2`. Benchmark lokal: `python tools/bench_resources.py --out data/bench/resources.json`.

Deteksi GPU hanya membaca kapabilitas (Intel QSV / NVIDIA NVENC / AMD VCN) dan
tidak mengimpor library GPU. `analysis_device=gpu` memakai CuPy bila tersedia
dan jatuh ke CPU bila tidak — ini tidak mengubah jalur Gemini.

## Kualitas audio (CPU-only)

Default: Opus VBR `balanced` (32 kbps mono / 64 kbps stereo, `voip`,
`compression_level 10`) — langsung dari WAV tanpa perantara FLAC, ≈4× lebih kecil
dari FLAC untuk ucapan 16 kHz. Kualitas maksimum: `quality: "best"` (64/128 kbps).
Lossless tetap tersedia lewat:

    "codec": "flac",
    "quality": "archive"

| quality  | bitrate mono/stereo | ≈ MB/jam mono/stereo |
| archive  | FLAC lossless       | ~55 / ~110           |
| best     | 64 / 128 kbps       | ~29 / ~58            |
| balanced | 32 / 64 kbps        | ~14 / ~29            |
| compact  | 24 / 48 kbps        | ~11 / ~22            |

Kunci tambahan lain: `sample_rate` (default 16000) dan `channels` (`auto`, atau
`1`/`2`). Gemini tetap satu-satunya backend transkripsi — tidak ada model lokal,
tidak ada inferensi GPU. Semua perintah ffmpeg memakai `-hwaccel none`,
`-threads 2`, dan `OMP/MKL/OPENBLAS_NUM_THREADS=1`.

ffmpeg opsional. Bila tidak ada, atau output Opus gagal verify (decode/durasi),
finalizer otomatis memakai FLAC dengan pesan jelas di stderr. WAV sumber dihapus
HANYA setelah output terverifikasi bisa dibaca — audio aman dulu, bersih belakangan.

## Floating record button

    meeting button

Auto-start saat login (opsional): buat shortcut `meeting button` di
`shell:startup` (Win+R → `shell:startup`).

## Troubleshooting

- `ffmpeg` dibutuhkan untuk default AAC/m4a, codec Opus, format eksotis, dan
  memecah meeting panjang (>20 menit): `winget install ffmpeg`. Tanpa ffmpeg,
  rekaman otomatis pakai FLAC dan file sumber yang didukung tetap diproses langsung
- Worker log: `data/worker.log`; error terakhir: `meeting status`
