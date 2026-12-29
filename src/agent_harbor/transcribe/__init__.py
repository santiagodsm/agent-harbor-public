"""`transcribe-svc`: the shared, caller-neutral speech-to-text service (W12, FP phase 1a).

Design: the design notes ("Transcriber service proposal"),
the design notes. Decision Q8 (2026-10-27): it lives inside this repo as the
`harbor_transcribe` service (LaunchAgent com.agentharbor.transcribe), reversing transcriber
decision 4 ("own repo"), so installs and maintenance windows are uniform with the other harbor_*
services.

    caller --CLI or POST /v1/jobs--> queue (transcribe.sqlite, internal disk)
        -> guards (memory pressure, swap, disk, MediaApp busy, large Ollama model): wait
        -> staging copy of the audio on the internal disk (HomeData through homedata_io)
        -> ffmpeg decode to 16 kHz mono float32 (timeout)
        -> MLX child process (mlx-whisper large-v3-turbo, memory limit, cache cleared per job,
           killed on its wall-clock timeout, stopped after 10 idle minutes)
        -> <stem>.transcript.json + <stem>.txt + <stem>.done   (or <stem>.error.json)

Modules:
  settings  paths, port, limits, model table (TranscribeConfig)
  guards    read-only resource and neighbour checks (MediaApp /api/status, Ollama /api/ps: GET only)
  audio     ffprobe / ffmpeg with timeouts, on staging copies only
  fileio    path policy, HomeData-aware staging copy and atomic output writes, markers
  engine    the MLX child process (parent side): start, job, timeout kill, idle unload
  child     the MLX child process (child side; the only module that imports mlx)
  store     the small job table (transcribe.sqlite)
  service   the single job worker thread + health
  api       localhost HTTP API (127.0.0.1, bearer token from config/transcribe.token)

The service never calls into MediaApp or Ollama except the two read-only status GETs, never
invokes Claude Code or any other model, and never downloads a model by itself (the cache is
filled once at deploy with `python -m agent_harbor.transcribe fetch-model`).
"""
