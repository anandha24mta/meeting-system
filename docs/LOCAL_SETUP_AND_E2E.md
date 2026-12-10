# Local setup, CLI usage & E2E (Windows + WSL)

This repo's optimized code currently lives on three open PR branches. Until they
are merged into `main`, use the merged local stack described below.

## 1. Quick start — use the persistent install on this machine

Already installed and verified. Paths:

| Thing | Path |
|---|---|
| Merged code (PR A + B + C) | `/mnt/d/MTA/Project_n_Product/meeting-system-e2e` (branch `e2e/local-stack`) |
| Virtualenv | `/mnt/d/MTA/Project_n_Product/.venv-meeting-e2e` |
| Data home | `/mnt/d/MTA/Project_n_Product/meeting-e2e-data` |
| CLI wrapper (WSL) | `/mnt/d/MTA/Project_n_Product/meeting-e2e` |
| CLI launcher (Windows) | `D:\MTA\Project_n_Product\meeting-e2e.cmd` |
| E2E runner (WSL) | `/mnt/d/MTA/Project_n_Product/e2e-run` |
| E2E launcher (Windows) | `D:\MTA\Project_n_Product\e2e-run.cmd` |
| API key | `/mnt/d/MTA/Project_n_Product/meeting-e2e-data/.env` (`GEMINI_API_KEY=...`) |

Common commands:

```bash
/mnt/d/MTA/Project_n_Product/meeting-e2e --help
/mnt/d/MTA/Project_n_Product/meeting-e2e status
/mnt/d/MTA/Project_n_Product/meeting-e2e list
/mnt/d/MTA/Project_n_Product/meeting-e2e transcribe "audio-or-video.mp4"
/mnt/d/MTA/Project_n_Product/e2e-run          # full synthetic E2E with real Gemini
```

From Windows PowerShell, use the `.cmd` launchers (they call WSL):

```powershell
D:\MTA\Project_n_Product\meeting-e2e.cmd status
D:\MTA\Project_n_Product\meeting-e2e.cmd transcribe "C:\Users\M Anandha Fritama\Videos\zoom.mp4"
D:\MTA\Project_n_Product\e2e-run.cmd
```

## 2. Fresh setup from scratch (native Windows PowerShell)

```powershell
git clone https://github.com/anandha24mta/meeting-system.git
cd meeting-system
py -m venv .venv
.\.venv\Scripts\pip install -e .
copy .env.example .env
notepad .env                         # set GEMINI_API_KEY=your-real-key
winget install ffmpeg                 # required for AAC/Opus/mp4/mkv
.\.venv\Scripts\meeting --help
uv run meeting status      # alternative: uv installs/syncs the project first
```

Never run `src\meeting\cli.py` directly — it is a package module, so relative
imports fail. Use `meeting <command>` or `python -m meeting.cli <command>`.

Set the model once in `config.json` (the old `gemini-flash-latest` returns 404):

```powershell
notepad config.json
# {
#   "model": "gemini-2.5-flash",
#   "audio_codec": "aac",
#   "container": "auto",
#   "codec": "opus",
#   "quality": "balanced"
# }
```

Record and transcribe:

```powershell
.\.venv\Scripts\meeting record              # mic, last used source
.\.venv\Scripts\meeting record --sys        # speaker loopback (Zoom/Meet)
.\.venv\Scripts\meeting record --both       # mic + system
.\.venv\Scripts\meeting status
.\.venv\Scripts\meeting transcribe "C:\path\to\meeting.mp4"
.\.venv\Scripts\meeting retry               # failed jobs back to queue
```

Outputs: `data/output/<job-id>/transcript.md`, `transcript.txt`, `meta.json`,
`INDEX.md`, final audio in `data/recordings/` (never auto-deleted).

## 3. Fresh setup from scratch (WSL2 / Linux, like this machine)

```bash
gh auth setup-git
git clone https://github.com/anandha24mta/meeting-system.git
cd meeting-system
uv venv --python python3 .venv
uv pip install --python .venv/bin/python -e .
cp .env.example .env       # edit: GEMINI_API_KEY=real-key
export MEETING_HOME="$PWD"  # optional: keep data in repo root
.venv/bin/meeting --help
```

`record` needs a real audio device; WSL normally has none. Use `transcribe` on
files, or pass a WAV into the worker via `tools/e2e_run` style driver.

## 4. Use the merged PR stack before `main` is updated

```bash
cd /mnt/d/MTA/Project_n_Product
git -C meeting-system worktree add -b e2e/local-stack meeting-system-e2e main
git -C meeting-system-e2e merge perf/lightweight-resources --no-edit
git -C meeting-system-e2e merge perf/cpu-compression --no-edit
git -C meeting-system-e2e merge feat/media-codecs-containers --no-edit
uv venv --python python3 .venv-meeting-e2e
uv pip install --python .venv-meeting-e2e/bin/python -e meeting-system-e2e pytest
```

## 5. Transcribe the specific Windows video

Windows path:

```
C:\Users\M Anandha Fritama\Videos\2026-11-26 10-12-45.mp4
```

WSL path:

```
/mnt/c/Users/M Anandha Fritama/Videos/2026-11-26 10-12-45.mp4
```

Direct (uploads entire 624 MB MP4, works but heavy):

```bash
/mnt/d/MTA/Project_n_Product/meeting-e2e transcribe \
  "/mnt/c/Users/M Anandha Fritama/Videos/2026-11-26 10-12-45.mp4"
```

Recommended — stream-copy audio only, no encode/decode, 624 MB → 22 MB:

```bash
ffmpeg -y -i "/mnt/c/Users/M Anandha Fritama/Videos/2026-11-26 10-12-45.mp4" \
  -map 0:a:0 -vn -c:a copy -movflags +faststart \
  "/mnt/d/MTA/Project_n_Product/meeting-e2e-data/2026-11-26_10-12-45.m4a"

/mnt/d/MTA/Project_n_Product/meeting-e2e transcribe \
  "/mnt/d/MTA/Project_n_Product/meeting-e2e-data/2026-11-26_10-12-45.m4a"

/mnt/d/MTA/Project_n_Product/meeting-e2e status
```

Result of the run already performed:

```
data/output/2026-11-26_1040-2026-11-26_10-12-45/transcript.md
```

## 6. Configuration reference (`config.json`)

| Key | Default | Meaning |
|---|---|---|
| `model` | `gemini-2.5-flash` | Gemini model for `direct` mode |
| `asr_provider` | `litellm` | `litellm` (default) \| `direct` (google-genai) |
| `litellm_model` | `gemini/gemini-2.5-flash` | liteLLM model; only `gemini/` prefix allowed |
| `audio_codec` | `aac` | direct WAV→AAC/m4a; `flac` keeps lossless |
| `container` | `auto` | `auto\|m4a\|mp4\|mkv` |
| `codec` | `opus` | CPU-only lossy fallback (archive = FLAC) |
| `quality` | `balanced` | `best\|balanced\|compact\|archive` |
| `max_workers` | `4` | bounded by `cpu//2` and RAM budget |
| `max_parallel_chunks` | `2` | long-meeting chunks in parallel |
| `per_job_memory_mb` | `256` | RAM budget per worker |
| `thread_cap` | `2` | BLAS/OMP/ffmpeg thread cap |
| `flush_interval_sec` | `5` | WAV flush interval while recording |
| `gpu_mode` | `auto` | lazy capability probe only |
| `analysis_device` | `cpu` | `gpu` enables optional CuPy RMS, CPU fallback |

### liteLLM provider

Default transcription now goes through liteLLM (`asr_provider: litellm`,
`litellm_model: gemini/gemini-2.5-flash`); the direct google-genai path remains
available with `asr_provider: direct` (using `model`). Only `gemini/`-prefixed
liteLLM models are accepted — anything else fails with a clear error before any
upload. The liteLLM Files API is Beta (create only): no poll/retrieve/delete,
files expire server-side after 48h. For chunks under 20 MB, a failed
`create_file` falls back to inline base64; rate-limit errors surface as 429 so
the worker's backoff still applies.

API keys (never logged): `GEMINI_API_KEY` in `.env` is primary and
`GOOGLE_GENAI_API_KEY` is the fallback. Optional gateway settings come from the
environment: `LLM_BASE_URL` is passed as `api_base`, and `LLM_API_KEY` is used
only when both `.env` keys are empty.

Fallback rule: if `asr_provider` is `litellm` but the `litellm` package is not
installed, transcription falls back to `direct` with a note on stderr. Other
API errors do **not** fall back (no silent double-billing) — the job fails and
can be retried. `meta.json` records `provider` (`litellm`\|`direct`) and
`litellm_model` (null in direct mode).

## 7. What changed vs upstream

- Gemini stays the only transcription backend. No local model, no GPU dependency.
- WAV is encoded **once** to AAC/Opus; no FLAC intermediate unless fallback.
- Long-meeting chunks use `-c:a copy` — no decode/re-encode.
- Streaming finalization/RMS/chunking — RAM does not scale with duration.
- Bounded on-demand workers with per-job ownership heartbeat; idle = zero workers.
- Atomic `INDEX.md` and error-state writes.

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| `API key not valid` | replace placeholder in `MEETING_HOME/.env` |
| `liteLLM tidak terpasang; fallback...` on stderr | `litellm` package missing — direct google-genai used; install the project deps to use the default provider |
| `model liteLLM harus berawalan 'gemini/'` | set `litellm_model` to a `gemini/...` model (only Gemini is allowed) |
| `models/gemini-flash-latest is not found` | set `model: gemini-2.5-flash` |
| `ffmpeg not found` | `winget install ffmpeg` (or apt in WSL) |
| `pending: 1` forever | check `data/worker.log` and `meeting status` error line |
| `ImportError: attempted relative import with no known parent package` | never run `src/meeting/cli.py` directly; use `meeting status`, `uv run meeting status`, or `python -m meeting.cli status` |
| `unrecognized arguments: --status` | `status` is a subcommand: `meeting status`, not `--status` |
| silent/hallucinated transcript | source was near-silent; tool rejects total silence |
| no mic in WSL | use `transcribe` on files; `record` needs Windows native |

## 9. Verification

```bash
set -o pipefail
PYTHONPATH=src .venv-meeting-e2e/bin/python -m pytest -q
/mnt/d/MTA/Project_n_Product/e2e-run
```
