# Changelog

Semua perubahan penting pada proyek ini didokumentasikan di sini. Format
mengikuti [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), versi
mengikuti [Semantic Versioning](https://semver.org/).

## [0.6.0] - 2026-12-24

### Ditambahkan
- `meeting stop` — hentikan rekaman yang berjalan di terminal lain atau tombol
- Device yang macet atau dicabut dibuka ulang otomatis (dicoba sampai 10 menit);
  jeda diisi hening agar waktu tetap benar. Mic pilihan yang hilang diganti mic default
- Loopback mengikuti speaker default saat headset dicolok di tengah rapat
- Peringatan saat merekam: mic tanpa suara 20 detik pertama, stream terputus, disk
  hampir penuh (rekaman dihentikan selagi masih bisa disimpan). Tombol menjadi oranye;
  pesannya ada di menu klik-kanan
- Windows tidak tidur otomatis selama merekam
- Peringatan di `transcript.md`/`meta.json` bila transkrip berhenti >3 menit sebelum
  audio habis

### Diubah
- `--both`: satu stream mati tidak lagi menghentikan yang lain; kedua kanal memakai
  jam yang sama (sebelumnya selisih awal ±0,6 detik); durasi = kanal terpanjang
- Timestamp rapat panjang dihitung dari awal rapat, bukan dari awal tiap bagian
- `transcribe` video hanya mengambil audionya (disalin tanpa encode bila sudah AAC
  ringkas). Isi `container` dengan `mp4`/`mkv` untuk tetap menyalin video
- Salinan sementara di `data/tmp/` dihapus setelah transkrip jadi
- Retry hanya mengulang bagian yang gagal; error server (5xx, timeout) ikut di-retry
- Pemulihan sesi yatim tidak lagi menunggu encode; dikerjakan worker

### Diperbaiki
- Rekaman gagal permanen ("WAV hilang") bila API key salah atau worker mati setelah
  finalisasi, padahal audionya selamat
- Pemeriksaan hening tidak berlaku untuk `.m4a` (format default), sehingga mic mati
  bisa menghasilkan transkrip karangan; bagian hening di tengah rapat tidak lagi
  menggagalkan seluruh job
- Semua 429 Gemini dianggap batas biaya bulanan dan tidak pernah di-retry
- Satu file job rusak menahan seluruh antrean; dua worker berebut job membuat salah
  satunya crash; worker mati masih dihitung aktif selama 15 menit
- Jendela konsol ffmpeg muncul saat worker berjalan di Windows
- PID yang dipakai ulang Windows membuat sesi lama tampak masih merekam
- Error gateway tertutup oleh error fallback ("API key tidak ditemukan")

## [0.5.0] - 2026-12-24

### Ditambahkan
- Rekaman tersegmentasi gaya OBS: WAV berputar per `segment_sec` (default 60 dtk,
  1–3600). Audio yang sudah di-flush selamat dari kill/force-quit; sesi yatim
  dipulihkan dari segmennya. ID rekaman unik per detik + suffix acak.
- Verifikasi durasi sebelum menghapus sumber (AAC 2%, fail-closed bila probe
  gagal); segmen wajib berurutan dari `_000`.

### Diperbaiki
- AAC dari segmen: segmen satu sumber disambung sebagai satu kanal (sebelumnya
  menjadi kanal paralel = audio rusak lalu sumber dihapus)
- Ctrl+C kini membangun job dari segmen (sebelumnya "tidak ada audio" dan
  rekaman tidak bisa dipulihkan)
- Kegagalan rekam apa pun membersihkan session (tanpa prompt pemulihan palsu);
  error tulis di callback mic dan saat menutup segmen kini terlapor

## [0.4.0] - 2026-12-10

### Ditambahkan
- Tagging spend-log LiteLLM: setiap `completion` membawa
  `service:<service_name>` + `env:<llm_env_tag>` (env `LLM_SERVICE_NAME`/
  `LLM_ENV_TAG`, default `meeting-transcriber`/`local`) agar tertelusur seperti gateway cm-ocr
- Provider lokal WhisperX offline (`asr_provider: whisperx`, extra `.[local]`):
  model multilingual `large-v3-turbo` (Indonesia + English), default bahasa `id`,
  device `auto` → CUDA float16 bila ada, selain itu CPU int8 (Ryzen iGPU aman tanpa ROCm)
- `config.example.json` siap salin; `.env.example` diperluas (fallback key, tag, gateway)
- Panduan lengkap persiapan → install → config → pakai → E2E di
  `docs/LOCAL_SETUP_AND_E2E.md`

## [0.3.0] - 2026-11-25

### Ditambahkan
- Deteksi kapabilitas GPU/iGPU malas (cache 24 jam, tanpa dependency GPU)
- Opsi `analysis_device=gpu` untuk RMS audio — fallback otomatis ke CPU bila
  CuPy/OpenCL tidak tersedia; default `cpu`
- Opsi `--max-workers` pada `record`/`transcribe` dan config `max_workers`,
  `max_parallel_chunks`, `per_job_memory_mb`, `thread_cap`,
  `flush_interval_sec`, `gpu_mode`
- Heartbeat kepemilikan per job (`.owner`) agar beberapa worker bisa jalan
  bersamaan tanpa mengambil alih job yang masih aktif
- Profil kualitas audio lewat `config.json`: `codec` (`flac`/`opus`), `quality`
  (`archive`/`best`/`balanced`/`compact`), `sample_rate`, `channels`. Opus memakai
  `libopus` VBR, `-application voip`, `-compression_level 10` — CPU-only, input
  WAV dibaca langsung oleh ffmpeg (memory bounded)
- Fallback otomatis ke FLAC bila ffmpeg absen atau output Opus gagal verify;
  WAV sumber tidak pernah dihapus sebelum verify sukses
- Guard CPU-only di semua perintah ffmpeg: `-hwaccel none`, `-threads 2`,
  `OMP/MKL/OPENBLAS_NUM_THREADS=1`
- `tools/bench_codecs.py` — benchmark ukuran/durasi FLAC vs Opus, hasil JSON
  ditulis ke file (bukan stdout)
- Provider liteLLM untuk transkripsi Gemini (`src/meeting/providers.py`):
  config `asr_provider` (`litellm` default | `direct`) dan `litellm_model`
  (`gemini/gemini-2.5-flash`, hanya prefix `gemini/`), dependency
  `litellm>=1.80`. Files API liteLLM bersifat Beta (create saja, tanpa
  poll/delete — expire 48 jam); chunk < 20 MB fallback ke inline base64 bila
  `create_file` gagal, dan error rate-limit tetap terdeteksi sebagai 429 oleh
  worker
- Fallback env key `GOOGLE_GENAI_API_KEY` (setelah `GEMINI_API_KEY`) di
  `config.api_key()`; gateway opsional lewat `LLM_BASE_URL`/`LLM_API_KEY`

### Diubah
- Worker tidak lagi memakai lock global: jumlah worker dibatasi oleh CPU/RAM
  dan kedalaman antrean, lalu exit saat antrean habis
- Potongan audio panjang ditranskripsi paralel (default 2) dengan hasil tetap
  disusun sesuai urutan waktu
- Finalisasi, deteksi hening, dan pemecahan chunk diproses per blok — RAM tidak
  lagi sebanding dengan durasi meeting
- WAV di-flush tiap 5 detik (dulu tiap blok) — lebih ringan I/O/CPU
- `INDEX.md` dan `worker.last_error` ditulis lewat lock atomik
- Default finalisasi kini Opus VBR `balanced` (bukan FLAC): ≈14 MB/jam mono
  vs ≈55 MB/jam FLAC, kualitas ucapan terjaga lewat mode `voip` + VBR.
  FLAC lossless tetap tersedia via `codec: "flac", quality: "archive"`
- Output `.opus` dikirim ke Gemini dengan mime `audio/ogg`; Gemini tetap
  satu-satunya backend transkripsi (tanpa model lokal / GPU inference)
- Default model diganti `gemini-2.5-flash` — `gemini-flash-latest` sudah tidak
  dikenal API (`404 NOT_FOUND`), diverifikasi E2E dengan kunci nyata
- Opsi `audio_codec: aac|flac` + `container: auto|m4a|mp4|mkv` di `config.json`.
  Default `aac`/`auto` — rekaman audio-only langsung jadi `.m4a`
- Encoder AAC-LC via ffmpeg (`-q:a` native, `-vbr` bila `libfdk_aac` ada),
  target ~64 kbps mono / ~128 kbps stereo. WAV sumber di-encode **sekali**
  (tanpa FLAC perantara), diverifikasi decode penuh sebelum WAV dihapus
- Passthrough video untuk input mp4/mkv saat AAC di-opt-in: `-c:v copy`
  (video byte-identical, VFR tetap utuh), tanpa re-encode dan tanpa video capture
- Preflight ffmpeg di CLI dengan pesan `winget install ffmpeg`; fallback ke FLAC
  bila ffmpeg tidak ada
- Pemulihan sesi yatim juga menghasilkan `.m4a` langsung dari WAV (bukan FLAC)
- Field baru di `meta.json`: `codec`, `container`, `bitrate`, `vbr`, `vfr`,
  `video_passthrough` (additive, backward compatible)
- Dukungan input `.mkv`
- Default backend transkripsi kini liteLLM (`asr_provider: litellm`); jalur
  google-genai langsung tetap tersedia via `asr_provider: direct`. Bila paket
  `litellm` belum terpasang, provider jatuh ke `direct` dengan catatan di
  stderr — error API lain tidak fallback (tanpa double-billing)
- Field baru di `meta.json`: `provider` (`litellm`|`direct`) dan
  `litellm_model` (null pada mode direct) — additive, backward compatible

### Catatan
- VFR hanya berlaku untuk jalur passthrough source mp4/mkv, bukan rekaman
  audio-only (tidak ada video stream yang dihasilkan tool ini)

## [0.2.0] - 2026-09-02

Perbaikan dari QA manual di mesin Windows nyata (bukan cuma unit test).

### Ditambahkan
- Transkripsi meeting panjang (>20 menit) otomatis dipecah jadi beberapa
  bagian ~15 menit, ditranskrip terpisah, digabung dengan penanda bagian —
  generate_content Gemini terbukti berhenti acak sebelum audio benar-benar
  habis untuk verbatim panjang dalam satu panggilan
- Deteksi audio nyaris hening total sebelum upload — Gemini terbukti
  mengarang transkrip meyakinkan alih-alih melaporkan tidak ada suara
- Menu klik-kanan "Keluar" di tombol floating (sebelumnya cuma bisa lewat
  Task Manager)

### Diperbaiki
- Default model Gemini (`gemini-flash`) bukan model id valid — semua
  transkripsi gagal 404; diganti ke `gemini-flash-latest`
- `meeting record --sys` dan `--both` tidak pernah berhasil merekam audio
  sistem sama sekali sejak awal (`Recorder` dari `soundcard` bukan iterable)
- File audio-only berekstensi video (`.mp4`/`.webm` — mis. rekaman voice
  recorder Android) gagal diproses Gemini karena mime-type salah tebak dari
  ekstensi

### Diubah
- Ukuran tombol floating diperkecil 56px → 36px

## [0.1.0] - 2026-08-30

Rilis awal.

### Ditambahkan
- `meeting record` — rekam mic / audio sistem (loopback) / keduanya
- `meeting transcribe <file>` — transkripsi file yang sudah ada, konversi
  otomatis via ffmpeg untuk format eksotis
- `meeting status` / `list` / `retry` / `devices`
- Worker background: antrian FIFO, retry dengan backoff untuk rate limit,
  finalisasi WAV → FLAC sebelum transkripsi
- Pemulihan sesi rekaman yatim setelah crash/force-quit
- Tombol floating always-on-top dengan drag posisi
