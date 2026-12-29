"""Working directory and context for a task in a project-bound topic (WP4 /projects).

The lease carries `workdir` = {machine, name, path} when the task's topic is bound to a project.
The worker accepts it only if the path is a direct subdirectory of one of its configured project
roots (after resolving symlinks) and, for a root on HomeData, only if the HomeData volume UUID
matches (fail closed: never an internal substitute). A refused workdir fails the task with a
clear message; it never silently runs elsewhere.

Every filesystem touch (volume check, resolve, reading CLAUDE.md/README) runs through
homedata_io.run_sync with a 5 s limit, so a hung drive (TCC incident 2026-10-26) fails the task
with "drive not responding" instead of freezing the worker thread.
"""

from __future__ import annotations

from pathlib import Path

from agent_harbor import homedata_io
from agent_harbor.config import HOMEDATA_MOUNT, HOMEDATA_UUID
from agent_harbor.volume_guard import VolumeUnavailable, require_volume

CONTEXT_FILES = (("CLAUDE.md", 8_000), ("README.md", 3_000), ("README", 3_000))
MAX_READ = 1_000_000
IO_TIMEOUT_S = 5.0


class WorkdirRefused(RuntimeError):
    pass


def resolve_workdir(cfg, task: dict, volume_check=require_volume) -> Path | None:
    """The accepted project folder, None when the task has none, or WorkdirRefused."""
    if not task.get("workdir"):
        return None
    try:
        return homedata_io.run_sync(_resolve_workdir, cfg, task, volume_check, timeout=IO_TIMEOUT_S)
    except homedata_io.DriveNotResponding:
        raise WorkdirRefused("drive not responding") from None


def _resolve_workdir(cfg, task: dict, volume_check) -> Path | None:
    wd = task.get("workdir")
    if not wd:
        return None
    raw = Path(str(wd.get("path") or ""))
    if not raw.is_absolute():
        raise WorkdirRefused("project folder path is not absolute")
    for root in cfg.projects_roots:
        root_p = Path(root)
        if raw.parent != root_p:
            continue
        on_homedata = root_p == HOMEDATA_MOUNT or HOMEDATA_MOUNT in root_p.parents
        if on_homedata:
            try:
                volume_check(HOMEDATA_MOUNT, HOMEDATA_UUID)
            except VolumeUnavailable as e:
                raise WorkdirRefused(
                    f"the HomeData drive is unavailable ({e}); not running elsewhere"
                ) from None
        try:
            real = raw.resolve(strict=True)
            real_root = root_p.resolve(strict=True)
        except (OSError, RuntimeError):
            raise WorkdirRefused(f"project folder {raw} does not exist on this machine") from None
        if real.parent != real_root or not real.is_dir():
            raise WorkdirRefused(f"project folder {raw} is not a directory directly under {root}")
        return real
    raise WorkdirRefused(f"project folder {raw} is not under this worker's project roots")


def project_context(path: Path, name: str) -> tuple[str, list[dict]]:
    """A brief section with the project's CLAUDE.md and README (truncated), plus provenance.
    Raises WorkdirRefused("drive not responding") when the reads do not finish in time."""
    try:
        return homedata_io.run_sync(_project_context, path, name, timeout=IO_TIMEOUT_S)
    except homedata_io.DriveNotResponding:
        raise WorkdirRefused("drive not responding") from None


def _project_context(path: Path, name: str) -> tuple[str, list[dict]]:
    import hashlib

    parts = [
        f"## Project {name}\nYou are working in the project folder {path} (your working directory). "
        "This topic is bound to this project."
    ]
    prov: list[dict] = []
    seen_readme = False
    for fname, cap in CONTEXT_FILES:
        if fname.startswith("README") and seen_readme:
            continue
        f = path / fname
        try:
            if f.is_symlink() or not f.is_file() or f.stat().st_size > MAX_READ:
                continue
            text = f.read_text(errors="replace")
        except OSError:
            continue
        seen_readme = seen_readme or fname.startswith("README")
        used = text[:cap]
        truncated = len(used) < len(text)
        if truncated:
            used = used.rstrip() + f"\n[truncated: {cap} of {len(text)} characters]"
        parts.append(f"## {fname} ({name})\n{used}")
        prov.append(
            {
                "source_kind": "context_file",
                "source_ref": f"{path}/{fname}"[:500],
                "project": name[:100],
                "revision": None,
                "content_sha256": hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest(),
                "bytes_used": len(used.encode("utf-8", errors="replace")),
                "truncated": truncated,
            }
        )
    return "\n\n".join(parts), prov
