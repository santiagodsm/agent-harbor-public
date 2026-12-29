"""The MLX child process: `python -m agent_harbor.transcribe.child` (started by engine.py only).

The only module that imports mlx / mlx_whisper. Protocol: one JSON object per line.
  child -> parent at start: {"ready": true, "mlx": "<version>"} or {"ready": false, "error": "..."}
  parent -> child:          {"op": "job", "audio_f32": path, "model_path": dir, "options": {...}}
  child -> parent:          {"ok": true, "result": {...}, "peak_mb": n, "run_s": s}
                            or {"ok": false, "error": "..."}
  parent -> child:          {"op": "exit"}  (or EOF)

Memory (target: peak under 4 GB on the 16 GB mini): an MLX memory limit and a small buffer cache
limit are set at start; the cache is cleared after every job (MediaApp lesson: freed Metal
buffers otherwise stay cached, ~18 GB observed). The parent kills this process on its wall-clock
timeout and after 10 idle minutes, which frees everything. HF_HUB_OFFLINE=1: it never downloads.
mlx-whisper prints progress to stdout; stdout is pointed at stderr so only protocol lines reach
the parent.
"""

from __future__ import annotations

import json
import os
import sys
import time


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _segments(raw: list) -> list[dict]:
    out = []
    for s in raw or []:
        seg = {
            "start": _num(s.get("start")),
            "end": _num(s.get("end")),
            "text": str(s.get("text", "")).strip(),
            "avg_logprob": _num(s.get("avg_logprob")),
            "no_speech_prob": _num(s.get("no_speech_prob")),
        }
        if s.get("words"):
            seg["words"] = [
                {
                    "word": str(w.get("word", "")),
                    "start": _num(w.get("start")),
                    "end": _num(w.get("end")),
                    "probability": _num(w.get("probability")),
                }
                for w in s["words"]
            ]
        out.append(seg)
    return out


def _mx_call(mx, name: str, *args):
    """mlx moved the memory functions from mx.metal to mx; support both."""
    fn = getattr(mx, name, None) or getattr(getattr(mx, "metal", None), name, None)
    return fn(*args) if fn else None


def main() -> int:
    proto = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)  # fd 1 now goes to stderr too: C-level writes cannot corrupt the protocol either
    sys.stdout = sys.stderr  # library prints go to the log, never into the protocol
    os.environ["HF_HUB_OFFLINE"] = "1"

    def send(obj: dict) -> None:
        proto.write(json.dumps(obj, default=str) + "\n")
        proto.flush()

    try:
        import mlx.core as mx
        import mlx_whisper
        import numpy as np
    except Exception as e:  # noqa: BLE001
        send({"ready": False, "error": f"mlx-whisper not importable: {type(e).__name__}: {e}"})
        return 3
    mem_mb = int(os.environ.get("TRANSCRIBE_MLX_MEMORY_MB", "3584"))
    cache_mb = int(os.environ.get("TRANSCRIBE_MLX_CACHE_MB", "256"))
    _mx_call(mx, "set_memory_limit", mem_mb * 1024 * 1024)
    _mx_call(mx, "set_cache_limit", cache_mb * 1024 * 1024)
    send({"ready": True, "mlx": getattr(mx, "__version__", "?")})

    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            send({"ok": False, "error": "bad request line"})
            continue
        if msg.get("op") == "exit":
            break
        if msg.get("op") != "job":
            send({"ok": False, "error": "unknown op"})
            continue
        t0 = time.monotonic()
        try:
            _mx_call(mx, "reset_peak_memory")
            audio = np.fromfile(msg["audio_f32"], dtype=np.float32)
            res = mlx_whisper.transcribe(
                audio, path_or_hf_repo=msg["model_path"], verbose=None, **msg["options"]
            )
            peak = _mx_call(mx, "get_peak_memory")
            send(
                {
                    "ok": True,
                    "result": {
                        "text": str(res.get("text", "")).strip(),
                        "language": res.get("language"),
                        "segments": _segments(res.get("segments")),
                    },
                    "peak_mb": round(peak / 1024**2) if isinstance(peak, (int, float)) else None,
                    "run_s": round(time.monotonic() - t0, 1),
                }
            )
        except Exception as e:  # noqa: BLE001 - one bad file must not kill the child
            send({"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"})
        finally:
            _mx_call(mx, "clear_cache")
    return 0


if __name__ == "__main__":
    sys.exit(main())
