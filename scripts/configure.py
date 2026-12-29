#!/usr/bin/env python3
"""Write the values of harbor.toml into the files that cannot read it: LaunchAgents, shell scripts,
the Git gateway, the backup and watchdog programs, the tool manifests and the Swift helper.

    configure.py --check                       validate the settings file, change nothing
    configure.py --out DIR                     copy this checkout to DIR (new) and fill in the copy
    configure.py --in-place DIR                fill in an unpacked tree (scripts/install-mini.sh)

Needs Python 3.12. The settings file is $HARBOR_CONFIG or ~/agent-harbor/config/harbor.toml. The repo
itself keeps the example values, so nothing personal can be committed by accident; --in-place refuses a
Git checkout for the same reason. The Python package needs no rewriting: it reads the file itself.
"""

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_harbor import personal  # noqa: E402

FOLDERS = ("launchd", "ops", "gateway", "backup", "scripts", "tools", "config", "skills")
SKIP = ("scripts/configure.py",)
IGNORE = shutil.ignore_patterns(".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "harbor.toml")


def pairs(mine: personal.Settings, example: personal.Settings) -> list[tuple[str, str]]:
    """Example value -> real value, longest first so that a name inside a longer one is safe."""
    work = mine.mail_work or mine.mail_personal
    out = [
        (str(example.telegram_user_id), str(mine.telegram_user_id)),
        (example.display_name, mine.display_name),
        (example.mail_personal, mine.mail_personal),
        (example.mail_icloud, mine.mail_icloud),
        (example.mail_work, work),
        (example.mini_user, mine.mini_user),
        (example.lan_host, mine.lan_host),
        (example.tailscale_ip, mine.tailscale_ip),
        (example.tailnet_host, mine.tailnet_host),
        (example.volume_uuid, mine.volume_uuid),
        (example.macbook_user, mine.macbook_user),
        (example.github_user, mine.github_user),
    ]
    return sorted(out, key=lambda p: -len(p[0]))


def fill(text: str, table: list[tuple[str, str]]) -> str:
    # two passes through placeholders: a real value that equals another example value is not replaced again
    for i, (old, _) in enumerate(table):
        text = text.replace(old, f"\x00{i}\x00")
    for i, (_, new) in enumerate(table):
        text = text.replace(f"\x00{i}\x00", new)
    return text


def render(tree: Path, table: list[tuple[str, str]]) -> int:
    changed = 0
    for folder in FOLDERS:
        for path in sorted((tree / folder).rglob("*")):
            if path.is_symlink() or not path.is_file() or str(path.relative_to(tree)) in SKIP:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            new = fill(text, table)
            if new != text:
                path.write_text(new, encoding="utf-8")  # keeps the mode bits
                changed += 1
    return changed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true")
    group.add_argument("--out", type=Path)
    group.add_argument("--in-place", type=Path)
    args = ap.parse_args()
    mine = personal.SETTINGS
    personal.require_ready(mine)
    table = pairs(mine, personal.parse(personal.example_text()))
    if args.check:
        print(f"OK  {mine.source}")
        return 0
    if args.out:
        if args.out.exists():
            raise personal.SettingsError(f"{args.out} already exists; choose a new folder")
        shutil.copytree(ROOT, args.out, ignore=IGNORE, symlinks=True)
        tree = args.out
    else:
        tree = args.in_place
        if (tree / ".git").exists():
            raise personal.SettingsError(f"{tree} is a Git checkout; use --out so nothing personal is committed")
        if not (tree / "launchd").is_dir():
            raise personal.SettingsError(f"{tree} is not an Agent Harbor tree")
    print(f"OK  settings from {mine.source} written into {render(tree, table)} files under {tree}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except personal.SettingsError as e:
        sys.exit(f"FAIL  {e}")
