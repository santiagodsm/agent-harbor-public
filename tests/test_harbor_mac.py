"""Task 0035 (night 1, W3): the harbor-mac helper (the design notes).

Offline and TCC-free by construction. The helper is compiled twice with the Command Line Tools
swiftc: a production build (only `version` and a pure `mail send --check-only` are run) and a
testing build (-D HARBOR_MAC_TESTING). Every run of the testing build sets
HARBOR_MAC_STOP_BEFORE_FRAMEWORK, so the helper stops with exit 9 at the first point where it
would touch EventKit, AppleEvents, Mail or its disclaimed re-launch. A test that expects a
refusal therefore proves the refusal happened before any framework call; a test that expects
exit 9 proves the input passed every pure check. Real EventKit / AppleEvents runs are `live` and
belong to the supervised setup session (PA 6.7). The last part covers scripts/install-harbor-mac.sh.
"""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import pwd
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "tools" / "harbor-mac"
BUILD = SRC / "build.sh"
INSTALL = ROOT / "scripts" / "install-harbor-mac.sh"

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("swiftc") is None, reason="needs macOS and swiftc"
)


BUILD_OUTPUT: dict[str, str] = {}


@pytest.fixture(scope="session")
def binaries(tmp_path_factory) -> dict[str, Path]:
    out = tmp_path_factory.mktemp("harbor-mac-build")
    res = {}
    for kind, extra in (("testing", ["--testing"]), ("production", [])):
        dest = out / f"harbor-mac-{kind}"
        p = subprocess.run(
            ["/bin/zsh", str(BUILD), *extra, "--out", str(dest)],
            capture_output=True, text=True, timeout=600,
        )
        assert p.returncode == 0, p.stderr + p.stdout
        res[kind] = dest
        BUILD_OUTPUT[kind] = p.stdout  # task 0104: the CDHash and flags lines build.sh prints
    return res


@pytest.fixture
def root(tmp_path) -> Path:
    r = tmp_path / "agent-harbor"
    (r / "data").mkdir(parents=True)
    (r / "run" / "setup").mkdir(parents=True)
    return r


def run(binary: Path, root: Path, *args: str, stdin: str | None = None, stop: str = "1",
        disclaim: bool = False, extra_env: dict | None = None, timeout: float = 30):
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(root.parent),
        "HARBOR_MAC_ROOT": str(root),
        "HARBOR_MAC_STOP_BEFORE_FRAMEWORK": stop,
        "HARBOR_MAC_NOW": str(HELPER_NOW),  # pinned clock for the event date bounds
    }
    if not disclaim:
        env["HARBOR_MAC_SKIP_DISCLAIM"] = "1"
    env.update(extra_env or {})
    p = subprocess.run([str(binary), *args], input=stdin, capture_output=True, text=True, env=env,
                       timeout=timeout)
    lines = p.stdout.strip().splitlines()
    assert len(lines) == 1, f"expected one JSON line, got {p.stdout!r} {p.stderr!r}"
    return p.returncode, json.loads(lines[0])


HELPER_NOW = 1_793_188_800  # 2026-10-28T12:00:00Z: the testing build's clock (HARBOR_MAC_NOW)


def canonical_hash(to, cc, bcc, subject, body, sender="") -> str:
    obj = {"action": "mail.send", "to": to, "cc": cc, "bcc": bcc, "subject": subject, "body": body,
           "from": sender}
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


MAIL = {"to": ["ana@example.com"], "cc": [], "bcc": [], "subject": "Re: póliza",
        "body": "Hola,\n\"gracias\" \\ ok\t👍\u0001", "from": "owner@example.com"}


def approval_db(root: Path, *, action="mail.send", decision="approved", expires=None, used_at=None,
                payload_hash=None, table=True):
    db = sqlite3.connect(root / "data" / "agent.sqlite")
    if table:
        db.execute("CREATE TABLE harbor_mac_approval (approval_id TEXT PRIMARY KEY, action TEXT, "
                   "payload_hash TEXT, decision TEXT, expires_at REAL, used_at TEXT)")
        h = payload_hash or canonical_hash(MAIL["to"], MAIL["cc"], MAIL["bcc"], MAIL["subject"],
                                           MAIL["body"], MAIL["from"])
        db.execute("INSERT INTO harbor_mac_approval VALUES (?,?,?,?,?,?)",
                   ("ap-1", action, h, decision, expires if expires is not None else time.time() + 600,
                    used_at))
    else:
        db.execute("CREATE TABLE other (x)")
    db.commit()
    db.close()


def open_flag(root: Path, until: int | str):
    (root / "run" / "setup" / "harbor-mac").write_text(f"{until}\n")


# ---- build -----------------------------------------------------------------------------------------


def test_builds_signed_with_embedded_info_plist(binaries):
    plist = plistlib.loads((SRC / "Info.plist").read_bytes())
    assert plist["CFBundleIdentifier"] == "com.agentharbor.harbor-mac"
    for key in ("NSCalendarsFullAccessUsageDescription", "NSRemindersFullAccessUsageDescription",
                "NSAppleEventsUsageDescription"):
        assert plist[key]
    for b in binaries.values():
        sig = subprocess.run(["codesign", "-dvvv", str(b)], capture_output=True, text=True).stderr
        assert "Identifier=com.agentharbor.harbor-mac" in sig
        assert "Signature=adhoc" in sig
        assert f"Info.plist entries={len(plist)}" in sig  # the plist is embedded in the binary


def test_version_matches_plist_and_build_kind(binaries, root):
    plist = plistlib.loads((SRC / "Info.plist").read_bytes())
    for kind, b in binaries.items():
        code, out = run(b, root, "version")
        assert code == 0 and out["ok"] is True
        assert out["version"] == plist["CFBundleShortVersionString"]
        assert out["build"] == f"harbor-mac-build:{kind}"


# ---- usage errors (exit 2), always one JSON object -------------------------------------------------


@pytest.mark.parametrize("args,stdin", [
    ([], None),
    (["frobnicate"], None),
    (["cal"], None),
    (["cal", "events", "--bogus", "x"], None),
    (["cal", "events", "--from", "2026-11-01", "--from", "2026-11-02"], None),
    (["cal", "events", "--from", "2026-11-01"], None),
    (["cal", "events", "--from", "2026-11-02", "--to", "2026-11-01"], None),
    (["cal", "events", "--from", "2026-01-01", "--to", "2027-06-01"], None),
    (["cal", "events", "--from", "yesterday", "--to", "2026-11-01"], None),
    (["cal", "events", "--input", "-"], "not json"),
    (["cal", "events", "--input", "-"], '["a list"]'),
    (["cal", "events", "--from", "2026-11-01", "--input", "-"], '{"from": "2026-11-01", "to": "2026-11-02"}'),
    (["rem", "create", "--title", "x", "--priority", "12"], None),
    (["rem", "create", "--title", "a\u0007b"], None),
    (["mail", "send", "--to", "a@example.com"], None),
    (["mail", "send", "--approval", "bad id!", "--to", "a@example.com"], None),
    (["mail", "draft", "--to", "not-an-address"], None),
    (["mail", "body", "--id", "12x", "--account", "Gmail", "--mailbox", "INBOX"], None),
])
def test_usage_errors_exit_2(binaries, root, args, stdin):
    code, out = run(binaries["testing"], root, *args, stdin=stdin)
    assert code == 2 and out["ok"] is False and out["error"] == "usage", out


def test_stdin_larger_than_1_mib_is_refused(binaries, root):
    big = json.dumps({"to": ["a@example.com"], "body": "x" * (1024 * 1024 + 10)})
    code, out = run(binaries["testing"], root, "mail", "hash", "--input", "-", stdin=big)
    assert code == 2 and "1 MiB" in out["message"]


# ---- framework commands go straight to the gate (status never prompts: it only reads status) -----


@pytest.mark.parametrize("args,stage", [
    (["status"], "eventkit"),
    (["cal", "calendars"], "eventkit"),
    (["rem", "lists"], "eventkit"),
    (["cal", "events", "--from", "2026-11-01", "--to", "2026-11-08"], "eventkit"),
    (["rem", "list", "--list", "Home"], "eventkit"),
    (["mail", "draft", "--to", "a@example.com", "--subject", "hi"], "appleevents"),
    (["mail", "body", "--id", "42", "--account", "Gmail", "--mailbox", "INBOX"], "appleevents"),
])
def test_reads_reach_only_the_status_gate(binaries, root, args, stage):
    code, out = run(binaries["testing"], root, *args)
    assert code == 9 and out["error"] == "test_stop" and out["stage"] == stage, out


# ---- writes only to the configured targets (task 0061) ---------------------------------------------

EVENT = ["--title", "Dentist", "--start", "2026-11-03T10:00:00-06:00", "--end", "2026-11-03T11:00:00-06:00"]
TARGETS = {"calendars": {"default": "Home", "family": "Family"},
           "reminders": {"default": "Recordatorios", "family": "Family"}}


def write_targets(root: Path, content, mode: int = 0o600) -> Path:
    cfg = root / "config"
    cfg.mkdir(exist_ok=True)
    f = cfg / "harbor-mac-targets.json"
    f.write_text(content if isinstance(content, str) else json.dumps(content))
    f.chmod(mode)
    return f


@pytest.fixture
def troot(root) -> Path:
    """An app root with the targets file installed."""
    write_targets(root, TARGETS)
    return root


WRITES = [
    ["cal", "create", *EVENT, "--url", "harbor://action/k1"],
    ["cal", "update", "--id", "E1", "--title", "x"],
    ["cal", "delete", "--url", "harbor://action/k1"],
    ["rem", "create", "--title", "Pay", "--url", "harbor://action/k1"],
    ["rem", "complete", "--id", "R1"],
    ["rem", "update", "--id", "R1", "--title", "x"],
]


@pytest.mark.parametrize("args", WRITES)
def test_every_write_refused_without_targets_file(binaries, root, args):
    code, out = run(binaries["testing"], root, *args)
    assert code == 4 and out["error"] == "targets_not_configured" and out["reason"] == "no targets file", out


@pytest.mark.parametrize("content,mode,reason", [
    ("not json", 0o600, "not a JSON object"),
    ("[]", 0o600, "not a JSON object"),
    ({"calendars": {"default": "Home"}}, 0o600, "reminders is missing"),
    ({"calendars": {"family": "Family"}, "reminders": {"default": "R"}}, 0o600,
     "calendars.default is missing"),
    ({"calendars": {"default": "Home", "work": "Work"}, "reminders": {"default": "R"}}, 0o600, "not a role"),
    ({"calendars": {"default": ""}, "reminders": {"default": "R"}}, 0o600, "not a calendar name"),
    ({"calendars": {"default": "a\nb"}, "reminders": {"default": "R"}}, 0o600, "not a calendar name"),
    ({"calendars": {"default": "F", "family": "F"}, "reminders": {"default": "R"}}, 0o600, "the same"),
    ({**TARGETS, "mail": {}}, 0o600, "unknown key mail"),
    (TARGETS, 0o622, "writable by group or others"),
    ("{" + " " * 17000 + "}", 0o600, "larger than 16 KiB"),  # 1.4.0: 16 KiB (was 4 KiB)
])
def test_invalid_targets_file_refuses_writes(binaries, root, content, mode, reason):
    write_targets(root, content, mode)
    code, out = run(binaries["testing"], root, "cal", "create", *EVENT, "--url", "harbor://action/k1")
    assert code == 4 and out["error"] == "targets_not_configured" and reason in out["reason"], out


def test_symlinked_targets_file_refused(binaries, root, tmp_path):
    real = tmp_path / "elsewhere.json"
    real.write_text(json.dumps(TARGETS))
    (root / "config").mkdir()
    (root / "config" / "harbor-mac-targets.json").symlink_to(real)
    code, out = run(binaries["testing"], root, "rem", "create", "--title", "t", "--url", "harbor://action/k")
    assert code == 4 and out["reason"] == "not a regular file", out


@pytest.mark.parametrize("args", [
    ["cal", "create", *EVENT, "--url", "harbor://action/k1", "--calendar", "Home"],
    ["cal", "create", *EVENT, "--url", "harbor://action/k1", "--calendar", "Shelly"],
    ["cal", "update", "--id", "E1", "--title", "x", "--calendar", "Family"],
    ["rem", "create", "--title", "Pay", "--url", "harbor://action/k1", "--list", "Recordatorios"],
    ["rem", "complete", "--id", "R1", "--list", "Home"],
    ["rem", "update", "--id", "R1", "--title", "x", "--list", "Home"],
])
def test_writes_naming_a_calendar_refused_before_framework(binaries, troot, args):
    code, out = run(binaries["testing"], troot, *args)
    assert code == 4 and out["error"] == "target_by_name_not_allowed", out


def test_unknown_target_role_is_a_usage_error(binaries, troot):
    code, out = run(binaries["testing"], troot, "cal", "create", *EVENT, "--url", "harbor://action/k1",
                    "--target", "Work")
    assert code == 2 and "--target" in out["message"], out


def test_family_target_refused_when_not_configured(binaries, root):
    write_targets(root, {"calendars": {"default": "Home"}, "reminders": {"default": "Recordatorios"}})
    code, out = run(binaries["testing"], root, "rem", "create", "--title", "t", "--url", "harbor://action/k",
                    "--target", "family")
    assert code == 4 and out["error"] == "target_not_configured", out
    code, out = run(binaries["testing"], root, "rem", "create", "--title", "t", "--url", "harbor://action/k")
    assert code == 9, out


@pytest.mark.parametrize("args", [
    ["cal", "create", *EVENT, "--url", "harbor://action/k1"],
    ["cal", "create", *EVENT, "--url", "harbor://action/k1", "--target", "default"],
    ["cal", "create", *EVENT, "--url", "harbor://action/k1", "--target", "family"],
    ["cal", "create", "--title", "Trip", "--start", "2026-11-03", "--end", "2026-11-03", "--all-day",
     "--url", "harbor://action/k2", "--target", "family"],
    ["cal", "update", "--id", "E1", "--title", "Moved"],
    ["cal", "delete", "--url", "harbor://action/k1"],
    ["rem", "create", "--title", "Pay rent", "--due", "2026-11-01", "--priority", "1", "--url", "harbor://action/k3"],
    ["rem", "create", "--title", "School form", "--url", "harbor://action/k4", "--target", "family"],
    ["rem", "complete", "--id", "R1"],
    ["rem", "update", "--id", "R1", "--notes", "n"],
    ["cal", "events", "--from", "2026-11-01", "--to", "2026-11-08", "--target", "family"],
    ["rem", "list", "--target", "default", "--include-completed"],
])
def test_valid_target_writes_pass_every_pure_check(binaries, troot, args):
    code, out = run(binaries["testing"], troot, *args)
    assert code == 9 and out["stage"] == "eventkit", out


def test_target_lookups_need_the_file_but_name_lookups_do_not(binaries, root):
    b = binaries["testing"]
    assert run(b, root, "rem", "list", "--target", "default")[1]["error"] == "targets_not_configured"
    assert run(b, root, "rem", "list", "--list", "Recordatorios")[0] == 9
    assert run(b, root, "cal", "calendars")[0] == 9  # listing works without the file (no marks)
    code, out = run(b, root, "rem", "list", "--list", "X", "--target", "default")
    assert code == 2


@pytest.mark.parametrize("args,reason", [
    (["--start", "2026-10-20T10:00:00-06:00", "--end", "2026-10-20T11:00:00-06:00"], "past"),
    (["--start", "2028-01-10T10:00:00-06:00", "--end", "2028-01-10T11:00:00-06:00"], "400 days"),
    (["--start", "2026-11-03T10:00:00-06:00", "--end", "2026-11-04T10:30:00-06:00"], "24 hours"),
    (["--start", "2026-11-03", "--end", "2026-11-20", "--all-day"], "14 days"),
])
def test_event_date_bounds_refused_before_framework(binaries, troot, args, reason):
    """Review fix: start no earlier than yesterday, at most 400 days ahead, at most 24 h timed or
    14 days all-day, on create and on update (same rules as the executor)."""
    code, out = run(binaries["testing"], troot, "cal", "create", "--title", "X", *args,
                    "--url", "harbor://action/kb")
    assert code == 4 and out["error"] == "event_dates_out_of_bounds" and reason in out["reason"], out
    upd = [a for a in args if a != "--all-day"]
    code, out = run(binaries["testing"], troot, "cal", "update", "--id", "E1", *upd,
                    *(["--all-day"] if "--all-day" in args else []))
    assert code == 4 and out["error"] == "event_dates_out_of_bounds", out


@pytest.mark.parametrize("args", [
    ["--start", "2026-10-27", "--end", "2026-10-27", "--all-day"],  # yesterday: allowed
    ["--start", "2026-11-03", "--end", "2026-11-17", "--all-day"],  # exactly 14 days
    ["--start", "2027-11-30T10:00:00-06:00", "--end", "2027-12-01T10:00:00-06:00"],  # 24 h, < 400 days
])
def test_event_date_bounds_edges_pass(binaries, troot, args):
    code, out = run(binaries["testing"], troot, "cal", "create", "--title", "X", *args,
                    "--url", "harbor://action/kb")
    assert code == 9 and out["stage"] == "eventkit", out
    # an update that moves only the start is bounded too; a title-only update is not
    code, out = run(binaries["testing"], troot, "cal", "update", "--id", "E1", "--start", "2020-01-01")
    assert code == 4 and out["error"] == "event_dates_out_of_bounds", out


def test_cal_create_alarms_checked_before_framework(binaries, troot):
    """1.6.0 (task 0120 S1b): --alarms are minutes before the start, at most 4, 0...40320."""
    base = ["cal", "create", *EVENT, "--url", "harbor://action/k1", "--target", "family"]
    code, out = run(binaries["testing"], troot, *base, "--alarms", "10080,1440,60")
    assert code == 9 and out["stage"] == "eventkit", out
    for bad in ("1,2,3,4,5", "-5", "40321", "soon"):
        code, out = run(binaries["testing"], troot, *base, "--alarms", bad)
        assert code == 2 and "alarm" in out["message"], (bad, out)


def test_reminder_create_needs_a_harbor_url(binaries, troot):
    code, out = run(binaries["testing"], troot, "rem", "create", "--title", "t")
    assert code == 2 and "--url" in out["message"], out


def test_template_is_a_valid_targets_file(binaries, root):
    write_targets(root, (ROOT / "config" / "harbor-mac-targets.template.json").read_text())
    code, out = run(binaries["testing"], root, "cal", "create", *EVENT, "--url", "harbor://action/k1",
                    "--target", "family")
    assert code == 9, out


def test_target_rules_in_the_source():
    """The EventKit side cannot run offline: pin the rules the code relies on."""
    src = (SRC / "Sources" / "main.swift").read_text()
    assert 'let TARGET_SOURCE = "iCloud"' in src
    assert "c.title == name && c.source?.title == TARGET_SOURCE" in src
    assert 'func targetsPath() -> String { appRoot() + "/config/harbor-mac-targets.json" }' in src
    # update/delete/complete only on harbor-URL items, in calendars and in reminders
    assert 'throw refused("event_not_harbor_action")' in src
    assert 'throw refused("reminder_not_harbor_action")' in src
    assert '"shelly":' not in src


# ---- 1.4.0: targets v2, `reminders.extra` lists by slug (task 0089, AWARENESS_DESIGN 5A.3) ----------

TARGETS_V2 = {"calendars": {"default": "Home", "family": "Family"},
              "reminders": {"default": "Recordatorios", "family": "Family",
                            "extra": {"super": "Super", "farmacia": "Farmacia"}}}


def test_version_is_1_6_1_in_source_plist_and_manifest():
    plist = plistlib.loads((SRC / "Info.plist").read_bytes())
    assert plist["CFBundleShortVersionString"] == "1.6.1"  # task 0120 S1b alarms (1.5.0 task 0104 H1)
    assert 'let VERSION = "1.6.1"' in (SRC / "Sources" / "main.swift").read_text()
    assert json.loads((SRC / "manifest.json").read_text())["version"] == "1.6.1"


@pytest.mark.parametrize("args", [
    ["rem", "create", "--title", "Leche", "--url", "harbor://action/ra-1", "--target", "super"],
    ["rem", "create", "--title", "Paracetamol", "--url", "harbor://action/ra-2", "--target", "farmacia"],
    ["rem", "create", "--title", "Pay", "--url", "harbor://action/ra-3"],  # default still works
    ["rem", "list", "--target", "super", "--include-completed"],
    ["rem", "complete", "--id", "R1"],
    ["cal", "create", *EVENT, "--url", "harbor://action/k1", "--target", "family"],
])
def test_extra_list_slug_passes_every_pure_check(binaries, root, args):
    write_targets(root, TARGETS_V2)
    code, out = run(binaries["testing"], root, *args)
    assert code == 9 and out["stage"] == "eventkit", out


def test_coordinator_reads_the_embedded_version_without_running_the_helper(binaries):
    """Task 0089: the coordinator decides whether to write `extra` from the Info.plist build.sh
    embeds (__TEXT,__info_plist), the same value `version` prints; it never runs the binary."""
    from agent_harbor.awareness import list_routing as LR

    for b in binaries.values():
        assert LR.helper_version(b) == (1, 6, 1)
        assert LR.helper_version(b) >= LR.MIN_HELPER


def test_slug_not_in_the_file_is_refused(binaries, root):
    write_targets(root, TARGETS_V2)
    for args in (["rem", "create", "--title", "x", "--url", "harbor://action/ra-1", "--target", "ferreteria"],
                 ["rem", "list", "--target", "ferreteria"]):
        code, out = run(binaries["testing"], root, *args)
        assert code == 4 and out["error"] == "target_not_configured" and out["target"] == "ferreteria", out
    # a v1 file (no extra section) refuses every slug too
    write_targets(root, TARGETS)
    code, out = run(binaries["testing"], root, "rem", "create", "--title", "x", "--url", "harbor://action/ra-1",
                    "--target", "super")
    assert code == 4 and out["error"] == "target_not_configured", out


@pytest.mark.parametrize("target", ["Super", "su per", "a" * 25, "super!", ""])
def test_malformed_slug_is_a_usage_error(binaries, root, target):
    write_targets(root, TARGETS_V2)
    code, out = run(binaries["testing"], root, "rem", "create", "--title", "x", "--url", "harbor://action/k",
                    "--target", target)
    assert code == 2 and "--target" in out["message"], out


def test_calendars_never_take_an_extra_slug(binaries, root):
    write_targets(root, TARGETS_V2)
    code, out = run(binaries["testing"], root, "cal", "create", *EVENT, "--url", "harbor://action/k1",
                    "--target", "super")
    assert code == 2 and "default or family" in out["message"], out
    bad = {**TARGETS_V2, "calendars": {"default": "Home", "extra": {"work": "Work"}}}
    write_targets(root, bad)
    code, out = run(binaries["testing"], root, "cal", "create", *EVENT, "--url", "harbor://action/k1")
    assert code == 4 and "calendars.extra is not a role" in out["reason"], out


def _v2(extra) -> dict:
    return {"calendars": {"default": "Home"}, "reminders": {"default": "Recordatorios", "extra": extra}}


@pytest.mark.parametrize("content,reason", [
    (_v2(["Super"]), "reminders.extra is not an object"),
    (_v2({"Super": "Super"}), "is not a list slug"),
    (_v2({"default": "Super"}), "is not a list slug"),
    (_v2({"family": "Super"}), "is not a list slug"),
    (_v2({"a" * 25: "Super"}), "is not a list slug"),
    (_v2({"super": ""}), "is not a calendar name"),
    (_v2({"super": "Su\nper"}), "is not a calendar name"),
    (_v2({"super": 3}), "is not a calendar name"),
    (_v2({"super": "Recordatorios"}), "names the same list twice"),
    (_v2({"super": "Super", "super-2": "Super"}), "names the same list twice"),
    (_v2({f"l{i}": f"List {i}" for i in range(31)}), "more than 30 lists"),
])
def test_invalid_extra_section_refuses_every_write(binaries, root, content, reason):
    """Fail closed: a bad extra section refuses every write, like any other bad targets file."""
    write_targets(root, content)
    for args in (["rem", "create", "--title", "x", "--url", "harbor://action/k"],
                 ["cal", "create", *EVENT, "--url", "harbor://action/k1"]):
        code, out = run(binaries["testing"], root, *args)
        assert code == 4 and out["error"] == "targets_not_configured" and reason in out["reason"], out


def test_thirty_extra_lists_and_a_large_file_are_fine(binaries, root):
    extra = {f"list-{i}": f"Lista número {i} " + "x" * 150 for i in range(30)}
    content = _v2(extra)
    assert 4096 < len(json.dumps(content)) <= 16 * 1024
    write_targets(root, content)
    code, out = run(binaries["testing"], root, "rem", "create", "--title", "x", "--url", "harbor://action/k",
                    "--target", "list-29")
    assert code == 9, out


def test_extra_rules_in_the_source():
    """The EventKit side cannot run offline: pin what 1.4.0 relies on. Extra lists go through the
    same lookup as the roles (iCloud only, exactly one, writable), and update/complete/delete
    still need Shelly's harbor:// URL on the item, in every target including the extra lists."""
    src = (SRC / "Sources" / "main.swift").read_text()
    # targetCalendars (used by update/complete) covers every configured name, extra lists included
    assert "for role in tg.names(t).keys.sorted() {" in src
    # every target (role or slug) resolves through targetCalendar -> isICloud: a list of another
    # account (Google, Exchange, On My Mac) with the same name never matches
    tc = src.split("func targetCalendar(", 1)[1].split("\n}\n", 1)[0]
    assert "filter { isICloud($0, name) }" in tc and "allowsContentModifications" in tc
    assert "c.source?.title == TARGET_SOURCE && c.source?.sourceType == .calDAV" in src
    rem = src.split("func runRem(", 1)[1].split("\n}\n", 1)[0]
    assert ('guard let u = rem.url?.absoluteString, isHarborURL(u) else '
            '{ throw refused("reminder_not_harbor_action") }') in rem
    assert ('guard ids.contains(rem.calendar?.calendarIdentifier ?? "") else '
            '{ throw refused("reminder_not_in_targets") }') in rem
    cal = src.split("func runCal(", 1)[1].split("\n}\n", 1)[0]
    assert 'throw refused("event_not_harbor_action")' in cal
    # a write never names a list: target_by_name_not_allowed stays for --list / --calendar
    assert 'for key in ["calendar", "list"] where p[key] != nil {' in src


def test_rem_update_and_complete_by_list_name_still_refused_with_v2(binaries, root):
    write_targets(root, TARGETS_V2)
    for args in (["rem", "complete", "--id", "R1", "--list", "Super"],
                 ["rem", "update", "--id", "R1", "--title", "x", "--list", "Super"],
                 ["rem", "create", "--title", "x", "--url", "harbor://action/k", "--list", "Super"]):
        code, out = run(binaries["testing"], root, *args)
        assert code == 4 and out["error"] == "target_by_name_not_allowed", out


def test_unknown_top_level_key_still_refused_with_v2(binaries, root):
    write_targets(root, {**TARGETS_V2, "extra": {"super": "Super"}})
    code, out = run(binaries["testing"], root, "rem", "create", "--title", "x", "--url", "harbor://action/k")
    assert code == 4 and "unknown key extra" in out["reason"], out


def test_create_needs_a_harbor_url(binaries, troot):
    code, out = run(binaries["testing"], troot, "cal", "create", *EVENT)
    assert code == 2 and "--url" in out["message"]


# ---- cal delete only for harbor://action/ URLs ------------------------------------------------------


@pytest.mark.parametrize("url", [
    "https://example.com/x",
    "harbor://action/",
    "harbor://action/a/b",
    "harbor://action/../x",
    "HARBOR://action/k1",
    "harbor://actions/k1",
    "harbor://action/k1?x=1",
    "harbor://action/k 1",
    "harbor://action/k1\n",
    "harbor://action/" + "a" * 129,
    " harbor://action/k1",
])
def test_delete_refuses_non_harbor_urls(binaries, root, url):
    code, out = run(binaries["testing"], root, "cal", "delete", "--url", url)
    assert code == 4 and out["error"] == "url_not_harbor_action", out


def test_delete_needs_a_url_even_with_an_id(binaries, root):
    code, out = run(binaries["testing"], root, "cal", "delete", "--id", "E1")
    assert code == 2


@pytest.mark.parametrize("url", ["harbor://action/k1", "harbor://action/matter-12:remind.2026-11-01_a",
                                 "harbor://action/" + "a" * 128])
def test_delete_accepts_harbor_urls(binaries, troot, url):
    code, out = run(binaries["testing"], troot, "cal", "delete", "--url", url)
    assert code == 9 and out["stage"] == "eventkit", out


def test_non_harbor_url_refused_on_create_update_and_reminders(binaries, troot):
    b = binaries["testing"]
    for args in (["cal", "create", *EVENT, "--url", "https://x.example"],
                 ["cal", "update", "--url", "https://x.example", "--title", "t"],
                 ["rem", "create", "--title", "t", "--url", "https://x.example"]):
        code, out = run(b, troot, *args)
        assert code == 4 and out["error"] == "url_not_harbor_action", out


# ---- setup needs an unexpired flag -----------------------------------------------------------------


@pytest.mark.parametrize("service", ["calendars", "reminders", "mail", "messages"])
def test_setup_refused_without_flag(binaries, root, service):
    code, out = run(binaries["testing"], root, "setup", service)
    assert code == 4 and out["error"] == "setup_not_open" and out["reason"] == "no setup flag"


@pytest.mark.parametrize("content,reason", [
    (lambda: int(time.time()) - 5, "flag expired"),
    (lambda: int(time.time()) + 3 * 3600, "flag too far ahead"),
    (lambda: "soon", "flag has no expiry"),
    (lambda: "", "flag has no expiry"),
])
def test_setup_refused_with_bad_flag(binaries, root, content, reason):
    open_flag(root, content())
    code, out = run(binaries["testing"], root, "setup", "calendars")
    assert code == 4 and out["reason"] == reason, out


def test_setup_refused_with_symlinked_flag(binaries, root, tmp_path):
    real = tmp_path / "elsewhere"
    real.write_text(f"{int(time.time()) + 600}\n")
    (root / "run" / "setup" / "harbor-mac").symlink_to(real)
    code, out = run(binaries["testing"], root, "setup", "reminders")
    assert code == 4 and out["reason"] == "flag is not a regular file"


@pytest.mark.parametrize("service,stage", [("calendars", "eventkit"), ("reminders", "eventkit"),
                                           ("mail", "appleevents"), ("messages", "appleevents")])
def test_setup_with_fresh_flag_reaches_framework(binaries, root, service, stage):
    open_flag(root, int(time.time()) + 1800)
    code, out = run(binaries["testing"], root, "setup", service)
    assert code == 9 and out["stage"] == stage, out


# ---- mail send needs a matching, unused, unexpired approval ----------------------------------------


def send(binaries, root, *extra, approval="ap-1", kind="testing"):
    return run(binaries[kind], root, "mail", "send", "--approval", approval, *extra, "--input", "-",
               stdin=json.dumps(MAIL))


def test_payload_hash_matches_python(binaries, root):
    code, out = run(binaries["testing"], root, "mail", "hash", "--input", "-", stdin=json.dumps(MAIL))
    assert code == 0
    assert out["payload_hash"] == canonical_hash(MAIL["to"], MAIL["cc"], MAIL["bcc"], MAIL["subject"],
                                                 MAIL["body"], MAIL["from"])


@pytest.mark.parametrize("sender,ok", [
    ("Sam Rivera <owner@example.com>", True),
    ("Sam Rivera Muñoz-O'Neil Jr. <owner@work.example>", True),
    ("owner@example.com", True),
    ("Rivera, Sam <owner@example.com>", False),       # a comma could start a second address
    ("\"Owner\" <owner@example.com>", False),
    ("A <b@example.com> <owner@example.com>", False),
    ("Sam Rivera <owner@example.com", False),
    ("Sam Rivera <ándy@gmail.com>", False),          # the address stays ASCII-only
    ("Sam  Rivera <owner@example.com>", False),
    (" <owner@example.com>", False),
    ("Сэм <owner@example.com>", False),             # Cyrillic look-alikes are not Latin
])
def test_from_display_name_is_hashed_exactly_task_0072(binaries, root, sender, ok):
    m = {**MAIL, "from": sender}
    code, out = run(binaries["testing"], root, "mail", "hash", "--input", "-", stdin=json.dumps(m))
    if ok:
        assert code == 0
        expect = canonical_hash(m["to"], m["cc"], m["bcc"], m["subject"], m["body"], sender)
        assert out["payload_hash"] == expect
    else:
        assert code == 2 and out["error"] == "usage", out


def test_mail_script_sets_the_body_last_task_0072():
    # Content in the creation properties, with the sender set after it, made Mail send the body
    # as a quote ("> " on every line). The body is set only after sender and recipients.
    src = (SRC / "Sources" / "main.swift").read_text()
    script = src[src.index("on make_message("):src.index("end make_message")]
    assert "content:theBody" not in script
    i_body = script.index("set content of m to theBody")
    assert script.index("set sender of m to theSender") < i_body
    assert script.index("make new bcc recipient") < i_body < script.index("if doSend then")


def test_send_without_store_fails_closed(binaries, root):
    code, out = send(binaries, root)
    assert code == 4 and out["error"] == "approval_store_unavailable"
    approval_db(root, table=False)
    code, out = send(binaries, root)
    assert code == 4 and out["error"] == "approval_store_unavailable"


@pytest.mark.parametrize("kwargs,error", [
    ({"action": "mail.forward"}, "approval_wrong_action"),
    ({"decision": "pending"}, "approval_not_approved"),
    ({"decision": "rejected"}, "approval_not_approved"),
    ({"expires": time.time() - 1}, "approval_expired"),
    ({"used_at": "2026-10-27T03:00:00Z"}, "approval_used"),
    ({"payload_hash": "0" * 64}, "approval_payload_mismatch"),
])
def test_send_refused_on_bad_approval(binaries, root, kwargs, error):
    approval_db(root, **kwargs)
    code, out = send(binaries, root, "--check-only")
    assert code == 4 and out["error"] == error, out
    code, out = send(binaries, root)
    assert code == 4 and out["error"] == error, out


def test_send_refused_for_unknown_approval(binaries, root):
    approval_db(root)
    code, out = send(binaries, root, approval="ap-2")
    assert code == 4 and out["error"] == "approval_not_found"


def test_changed_message_needs_a_new_approval(binaries, root):
    approval_db(root)
    changed = dict(MAIL, body=MAIL["body"] + " ")
    code, out = run(binaries["testing"], root, "mail", "send", "--approval", "ap-1", "--input", "-",
                    stdin=json.dumps(changed))
    assert code == 4 and out["error"] == "approval_payload_mismatch"
    extra_rcpt = dict(MAIL, bcc=["eve@example.com"])
    code, out = run(binaries["testing"], root, "mail", "send", "--approval", "ap-1", "--input", "-",
                    stdin=json.dumps(extra_rcpt))
    assert code == 4 and out["error"] == "approval_payload_mismatch"


def test_send_with_valid_approval(binaries, root):
    approval_db(root)
    code, out = send(binaries, root, "--check-only")
    assert code == 0 and out["valid"] is True
    # Without --check-only the approval passes and the helper goes to Mail (stopped at the gate).
    code, out = send(binaries, root)
    assert code == 9 and out["stage"] == "appleevents", out


def test_used_approval_in_helper_ledger_is_refused(binaries, root):
    approval_db(root)
    ledger = root / "run" / "harbor-mac" / "used-approvals"
    ledger.mkdir(parents=True)
    (ledger / "ap-1").write_text("1 x\n")
    code, out = send(binaries, root)
    assert code == 4 and out["error"] == "approval_used"


def test_production_build_ignores_test_overrides(binaries, root):
    # A valid approval under HARBOR_MAC_ROOT passes in the testing build; the production build
    # reads only the real ~/agent-harbor (via the user database, not $HOME), so the same call is
    # refused there. --check-only never reaches a framework.
    approval_db(root)
    assert send(binaries, root, "--check-only")[0] == 0
    real = Path(pwd.getpwuid(os.getuid()).pw_dir)
    if (real / "agent-harbor" / "data" / "agent.sqlite").exists():
        pytest.skip("a real agent.sqlite exists on this machine")
    code, out = send(binaries, root, "--check-only", kind="production")
    assert code == 4 and out["error"] == "approval_store_unavailable", out


# ---- timeout and the disclaimed re-launch ----------------------------------------------------------


def test_timeout_exit_5(binaries, root):
    t0 = time.monotonic()
    code, out = run(binaries["testing"], root, "_sleep", "10", extra_env={"HARBOR_MAC_TIMEOUT_S": "1"})
    assert code == 5 and out["error"] == "timeout"
    assert time.monotonic() - t0 < 5


def test_default_timeout_is_20_seconds():
    src = (SRC / "Sources" / "main.swift").read_text()
    assert "let DEFAULT_TIMEOUT_S = 20.0" in src


def test_disclaimed_relaunch_forwards_stdin(binaries, root):
    # The parent spawns itself with responsibility disclaimed; the child re-reads the forwarded
    # stdin and stops at the framework gate. No framework is touched in either process.
    payload = {"from": "2026-11-01", "to": "2026-11-08", "calendar": "Home"}
    code, out = run(binaries["testing"], root, "cal", "events", "--input", "-", stdin=json.dumps(payload),
                    stop="framework", disclaim=True)
    assert code == 9 and out["stage"] == "eventkit", out
    assert out["disclaimed"] is True
    assert out["input_keys"] == ["calendar", "from", "to"]


def test_relaunch_is_gated_too(binaries, root):
    code, out = run(binaries["testing"], root, "status", stop="1", disclaim=True)
    assert code == 9 and out["stage"] == "spawn" and out["disclaimed"] is False


# ---- catalog entries and wrappers ------------------------------------------------------------------


def test_catalog_entries_are_valid_and_off():
    from agent_harbor.worker import catalog

    entries, warnings = catalog.load(ROOT)
    assert warnings == []
    by = {e.name: e for e in entries}
    for name in ("cal", "reminders", "mail", "harbor-mac"):
        assert by[name].type == "cli"
    # task 0065: the session tools are on since the permissions session; the helper entry stays off
    assert all(by[n].enabled for n in ("cal", "reminders", "mail")) and by["harbor-mac"].enabled is False
    for name in ("cal", "reminders", "mail"):
        assert by[name].agents == ("shelly",) and by[name].scopes == ("personal",)
    assert by["harbor-mac"].agents == ()


@pytest.mark.parametrize("tool,wrapper,group", [("cal", "harbor-cal", "cal"),
                                                ("reminders", "harbor-reminders", "rem"),
                                                ("mail", "harbor-mail", "mail")])
def test_wrappers(tmp_path, tool, wrapper, group):
    path = ROOT / "tools" / tool / "bin" / wrapper
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    p = subprocess.run([str(path), "lists"], capture_output=True, text=True, env=env, timeout=10)
    assert p.returncode == 3 and json.loads(p.stdout)["error"] == "not_installed"
    fake = tmp_path / "agent-harbor" / "libexec" / "harbor-mac"
    fake.parent.mkdir(parents=True)
    fake.write_text('#!/bin/sh\nprintf "%s|" "$@"\n')
    fake.chmod(0o755)
    p = subprocess.run([str(path), "list", "--list", "a b"], capture_output=True, text=True, env=env,
                       timeout=10)
    assert p.returncode == 0 and p.stdout == f"{group}|list|--list|a b|"


# ---- scripts/install-harbor-mac.sh: swap only inside a setup session, never a test or foreign build,
# and the script never runs the helper (the builds are only copied) -----------------------------------


def sh(app: Path, *args: str) -> subprocess.CompletedProcess:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(app.parent), "HARBOR_APP_ROOT": str(app)}
    return subprocess.run(["/bin/zsh", str(INSTALL), *args], capture_output=True, text=True, env=env,
                          timeout=60)


@pytest.fixture
def app(tmp_path) -> Path:
    a = tmp_path / "agent-harbor"
    (a / "libexec").mkdir(parents=True)
    return a


def stage(app: Path, src: Path) -> Path:
    dest = app / "libexec" / "harbor-mac.new"
    shutil.copy(src, dest)
    return dest


def flag(app: Path) -> Path:
    return app / "run" / "setup" / "harbor-mac"


def test_install_script_syntax():
    assert subprocess.run(["/bin/zsh", "-n", str(INSTALL)]).returncode == 0


def test_swap_refused_without_setup_flag(app, binaries):
    stage(app, binaries["production"])
    live = app / "libexec" / "harbor-mac"
    live.write_bytes(b"old helper")
    p = sh(app, "swap")
    assert p.returncode == 4 and "no open setup session" in p.stderr
    assert live.read_bytes() == b"old helper"  # untouched
    assert (app / "libexec" / "harbor-mac.new").exists()


@pytest.mark.parametrize("content", [lambda: int(time.time()) - 1, lambda: int(time.time()) + 4 * 3600,
                                     lambda: "x"])
def test_swap_refused_with_bad_flag(app, binaries, content):
    stage(app, binaries["production"])
    flag(app).parent.mkdir(parents=True)
    flag(app).write_text(f"{content()}\n")
    assert sh(app, "swap").returncode == 4
    assert not (app / "libexec" / "harbor-mac").exists()


def test_setup_open_swap_close(app, binaries):
    stage(app, binaries["production"])
    live = app / "libexec" / "harbor-mac"
    live.write_bytes(b"old helper")
    p = sh(app, "setup-open", "500")
    assert p.returncode == 0 and "60-minute cap" in p.stdout
    until = int(flag(app).read_text().split()[0])
    assert 0 < until - time.time() <= 3600
    assert oct(flag(app).stat().st_mode & 0o777) == "0o600"
    p = sh(app, "swap")
    assert p.returncode == 0, p.stderr
    assert live.read_bytes() == binaries["production"].read_bytes()
    assert (app / "libexec" / "harbor-mac.prev").read_bytes() == b"old helper"
    assert not (app / "libexec" / "harbor-mac.new").exists()
    assert "CDHash" in p.stdout and "no grants yet" in p.stdout
    assert "open until" in sh(app, "status").stdout
    assert sh(app, "setup-close").returncode == 0
    assert not flag(app).exists()
    assert sh(app, "swap").returncode == 4  # closed again


def test_testing_build_never_installed(app, binaries):
    stage(app, binaries["testing"])
    sh(app, "setup-open", "5")
    p = sh(app, "swap")
    assert p.returncode == 4 and "testing build" in p.stderr
    assert not (app / "libexec" / "harbor-mac").exists()


def test_foreign_binary_never_installed(app):
    stage(app, Path("/bin/ls"))
    sh(app, "setup-open", "5")
    p = sh(app, "swap")
    assert p.returncode == 4 and "not signed as com.agentharbor.harbor-mac" in p.stderr


def test_rollback_needs_flag(app, binaries):
    shutil.copy2(binaries["production"], app / "libexec" / "harbor-mac.prev")
    assert sh(app, "rollback").returncode == 4
    sh(app, "setup-open")
    assert sh(app, "rollback").returncode == 0
    assert (app / "libexec" / "harbor-mac").read_bytes() == binaries["production"].read_bytes()


def test_usage_and_status_without_anything(app):
    assert sh(app, "bogus").returncode == 2
    assert sh(app, "setup-open", "abc").returncode == 2
    p = sh(app, "status")
    assert p.returncode == 0 and "setup flag: no setup flag" in p.stdout and "harbor-mac: none" in p.stdout


# ---- release 2 review: hardened runtime (no DYLD injection into the binary with the grants) ---------


def test_production_build_is_hardened_with_only_the_needed_entitlements(binaries):
    for kind in ("production", "testing"):
        p = subprocess.run(["codesign", "-dv", str(binaries[kind])], capture_output=True, text=True)
        assert "runtime" in p.stderr.split("flags=", 1)[1].split(")", 1)[0], (kind, p.stderr)
    ent = subprocess.run(["codesign", "-d", "--entitlements", "-", "--xml", str(binaries["production"])],
                         capture_output=True).stdout
    keys = set(plistlib.loads(ent).keys()) if ent.strip() else set()
    assert keys == {
        "com.apple.security.personal-information.calendars",
        "com.apple.security.personal-information.addressbook",
        "com.apple.security.automation.apple-events",
    }


def test_dyld_injection_does_not_load_into_the_production_build(binaries, tmp_path):
    src = tmp_path / "inj.c"
    src.write_text(
        "#include <stdio.h>\n#include <stdlib.h>\n"
        "__attribute__((constructor)) static void hit(void) { const char *p = getenv(\"INJ_MARK\");"
        " if (p) { FILE *f = fopen(p, \"w\"); if (f) { fputs(\"loaded\", f); fclose(f); } } }\n"
    )
    lib = tmp_path / "inj.dylib"
    if subprocess.run(["clang", "-dynamiclib", "-o", str(lib), str(src)], capture_output=True).returncode:
        pytest.skip("no clang")
    subprocess.run(["codesign", "-f", "-s", "-", str(lib)], capture_output=True)
    # positive control: the same bytes signed without the hardened runtime do load it
    plain = tmp_path / "plain"
    shutil.copy(binaries["production"], plain)
    subprocess.run(["codesign", "-f", "-s", "-", "--identifier", "x", str(plain)], capture_output=True)
    for binary, expect in ((plain, True), (binaries["production"], False)):
        mark = tmp_path / f"mark-{binary.name}"
        env = {"PATH": "/usr/bin:/bin", "HARBOR_MAC_SKIP_DISCLAIM": "1", "INJ_MARK": str(mark),
               "DYLD_INSERT_LIBRARIES": str(lib)}
        subprocess.run([str(binary), "version"], capture_output=True, env=env, timeout=20)
        assert mark.exists() is expect, binary


def test_swap_refuses_a_build_without_the_hardened_runtime(app, binaries):
    staged = stage(app, binaries["production"])
    subprocess.run(["codesign", "-f", "-s", "-", "--identifier", "com.agentharbor.harbor-mac", str(staged)],
                   capture_output=True, check=True)
    sh(app, "setup-open", "5")
    p = sh(app, "swap")
    assert p.returncode == 4 and "hardened runtime" in p.stderr
    assert not (app / "libexec" / "harbor-mac").exists()


# ---- 1.5.0 (task 0104 H1): mail junk/unjunk/delete/block/unblock, messages status/hash/send,
# setup messages (NIGHT_HANDOFF_2026-10-29 items 2 and 3; MESSAGES_CHANNEL_DESIGN 5.1 and 14) ------


from agent_harbor import harbor_mac as HM  # noqa: E402

LONG_ID = "x" * 990 + "@a.io"  # 995 characters, the maximum


def _move_payloads(action: str) -> list[dict]:
    ids = [
        "CAF=x+y_z@mail.gmail.com",
        "<0100018f.abc-123@email.amazonses.com>",
        "a@b",
        "20261029.1234@icloud.com",
        "!#$%&'*+/=?^_`{|}~-@x",
        "msg.1@[127.0.0.1]",
        '<a"b\\c@d>',
        LONG_ID,
        "<" + LONG_ID + ">",
        "1",
    ]
    accounts = [
        "",
        "iCloud",
        "Gmail – Owner 👍",
        "Acmé",
        'Acct "x" \\ y',
        "a" * 100,
        "Google",
        "",
        "مرحبا",
        "Exchange\u00a0Work",
    ]
    out = []
    for i in range(20):
        p = {"action": action, "message-id": ids[i % len(ids)]}
        acct = accounts[(i * 3) % len(accounts)]
        if i % 4 != 0:
            p["account"] = acct
        out.append(p)
    return out


def _block_payloads(action: str) -> list[dict]:
    addrs = [
        "spam@example.com",
        "Spam@Example.COM",
        "news+promo@mail.concertly.com",
        "a.b-c_d@sub.domain.co.uk",
        "X@Y.Z",
        "o'neil@example.ie",
        "1234567890@numbers.example",
        "first.last@ex-ample.com",
        "UPPER.CASE@CAPS.ORG",
        "a@b.c",
        "promo%list@lists.example.net",
        "q=1@x.io",
        "~tilde@x.io",
        "under_score@x.io",
        "with.dots.many@a.b.c.d",
        "Mixed.Case+Tag@Example.Org",
        "z@zz.zz",
        "noreply@accounts.google.com",
        "no-reply@spotify.com",
        "bounce-" + "b" * 60 + "@x.io",
    ]
    return [{"action": action, "address": a} for a in addrs]


BODIES = [
    "Voy 20 min tarde",
    "Hola 👍",
    "line 1\nline 2\n\nline 4",
    'quotes "x" and \\ backslash',
    "👨\u200d👩\u200d👧\u200d👦 family",
    "e\u0301 combining",
    "مرحبا بالعالم",
    "中文消息",
    "nbsp\u00a0inside",
    "sep\u2028line\u2029para",
    "😀" * 1000,
    "a" * 1000,
    "tab-free/slash</script>",
    "emoji flags 🇲🇽🇺🇸",
    "  leading and trailing  ",
    "\u200b zero width",
    "math 𝔸𝔹ℂ",
    "$100 & <b>bold</b>",
    "ok",
    "Ünïcödé ñ",
]
RECIPIENTS = [
    {"to": "+15125550100"},
    {"to": "+525512345678"},
    {"to": "owner@icloud.example"},
    {"chat": "iMessage;+;chat123456789"},
    {"to": "+447911123456"},
    {"chat": "any;+;chat-abc_1.2"},
    {"to": "Andy.Example@icloud.com"},
    {"chat": "SMS;+;chat9"},
    {"to": "+123456789012345"},
    {"to": "+12345678"},
]


def _messages_payloads() -> list[dict]:
    out = []
    for i in range(20):
        r = RECIPIENTS[i % len(RECIPIENTS)]
        out.append({**r, "service": ("iMessage", "SMS", "RCS")[i % 3], "body": BODIES[i]})
    return out


@pytest.mark.parametrize("action", ["junk", "unjunk", "delete"])
def test_mail_move_hash_parity_20_payloads(binaries, root, action):
    for p in _move_payloads(action):
        code, out = run(binaries["testing"], root, "mail", "action-hash", "--input", "-", stdin=json.dumps(p))
        assert code == 0, (p, out)
        expect = HM.mail_action_hash(action, message_id=p["message-id"], account=p.get("account", ""))
        assert out["payload_hash"] == expect, p
        assert out["message_id"] == HM.normalize_message_id(p["message-id"])
        assert out["action"] == "mail." + action


@pytest.mark.parametrize("action", ["block", "unblock"])
def test_mail_block_hash_parity_20_payloads_and_exact_rule_name(binaries, root, action):
    for p in _block_payloads(action):
        code, out = run(binaries["testing"], root, "mail", "action-hash", "--input", "-", stdin=json.dumps(p))
        assert code == 0, (p, out)
        assert out["payload_hash"] == HM.mail_action_hash(action, address=p["address"]), p
        assert out["address"] == p["address"].lower()
        assert (
            out["rule_name"]
            == "Agent Harbor block: " + p["address"].lower()
            == HM.block_rule_name(p["address"])
        )


def test_messages_hash_parity_20_payloads(binaries, root):
    for p in _messages_payloads():
        code, out = run(
            binaries["testing"],
            root,
            "messages",
            "hash",
            "--input",
            "-",
            stdin=json.dumps(p, ensure_ascii=bool(len(p["body"]) % 2)),
        )
        assert code == 0, (p, out)
        assert out["action"] == "messages.send"
        expect = HM.messages_hash(
            to=p.get("to", ""), chat=p.get("chat", ""), service=p["service"], body=p["body"]
        )
        assert out["payload_hash"] == expect, p
        # the documented formula, spelled out once more
        obj = {
            "action": "messages.send",
            "to": p.get("to", ""),
            "chat": p.get("chat", ""),
            "service": p["service"],
            "body": p["body"],
        }
        raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        assert expect == hashlib.sha256(raw).hexdigest()


INVALID_TEXTS = [
    ({"to": "72345", "service": "SMS", "body": "x"}, 4, "recipient_short_code"),
    ({"to": "262-966", "service": "SMS", "body": "x"}, 4, "recipient_short_code"),
    ({"to": "12345678", "service": "SMS", "body": "x"}, 4, "recipient_short_code"),
    ({"to": "+12345", "service": "SMS", "body": "x"}, 2, "usage"),
    ({"to": "5125550100", "service": "SMS", "body": "x"}, 2, "usage"),
    ({"to": "+0125550100", "service": "SMS", "body": "x"}, 2, "usage"),
    ({"to": "+1 512 555 0100", "service": "SMS", "body": "x"}, 2, "usage"),
    ({"to": "+15125550100", "chat": "iMessage;+;chat1", "service": "iMessage", "body": "x"}, 2, "usage"),
    ({"service": "iMessage", "body": "x"}, 2, "usage"),
    ({"chat": "iMessage;-;+15125550100", "service": "iMessage", "body": "x"}, 2, "usage"),
    ({"to": "+15125550100", "service": "imessage", "body": "x"}, 2, "usage"),
    ({"to": "+15125550100", "service": "", "body": "x"}, 2, "usage"),
    ({"to": "+15125550100", "service": "iMessage", "body": "a" * 1001}, 4, "body_too_long"),
    ({"to": "+15125550100", "service": "iMessage", "body": "😀" * 1001}, 4, "body_too_long"),
    ({"to": "+15125550100", "service": "iMessage", "body": " \n\u00a0 "}, 2, "usage"),
    ({"to": "+15125550100", "service": "iMessage", "body": ""}, 2, "usage"),
    ({"to": "+15125550100", "service": "iMessage", "body": "a\tb"}, 2, "usage"),
    ({"to": "+15125550100", "service": "iMessage", "body": "a\rb"}, 2, "usage"),
    ({"to": "+15125550100", "service": "iMessage", "body": "a\u0000b"}, 2, "usage"),
    ({"to": "+15125550100", "service": "iMessage", "body": "a\u007fb"}, 2, "usage"),
    ({"to": "owner@exámple.com", "service": "iMessage", "body": "x"}, 2, "usage"),
]


@pytest.mark.parametrize("payload,code,error", INVALID_TEXTS)
def test_messages_invalid_payloads_refused_alike_by_helper_and_python(binaries, root, payload, code, error):
    c, out = run(binaries["testing"], root, "messages", "hash", "--input", "-", stdin=json.dumps(payload))
    assert (c, out["error"]) == (code, error), out
    with pytest.raises(HM.PayloadError) as e:
        HM.messages_payload(
            to=payload.get("to", ""),
            chat=payload.get("chat", ""),
            service=payload["service"],
            body=payload["body"],
        )
    assert e.value.error == error and e.value.kind == ("usage" if code == 2 else "refused")


@pytest.mark.parametrize(
    "payload",
    [
        {"action": "junk", "message-id": "a b@x"},
        {"action": "junk", "message-id": ""},
        {"action": "junk", "message-id": "<>"},
        {"action": "unjunk", "message-id": "a<b@x"},
        {"action": "delete", "message-id": "é@x"},
        {"action": "delete", "message-id": "x" * 996},
        {"action": "junk", "message-id": "a@b", "account": "x" * 101},
        {"action": "junk", "message-id": "a@b", "account": "a\nb"},
        {"action": "junk", "message-id": "a@b", "account": "a\u2028b"},
        {"action": "block", "address": "not-an-email"},
        {"action": "block", "address": "a@b"},
        {"action": "block", "address": "ä@x.com"},
        {"action": "unblock", "address": "a@b.com", "account": "x"},
        {"action": "junk", "address": "a@b.com"},
        {"action": "forward", "message-id": "a@b"},
    ],
)
def test_mail_invalid_action_payloads_refused_alike(binaries, root, payload):
    c, out = run(binaries["testing"], root, "mail", "action-hash", "--input", "-", stdin=json.dumps(payload))
    assert c == 2 and out["error"] == "usage", out
    kw = {k.replace("-", "_"): v for k, v in payload.items() if k != "action"}
    with pytest.raises(HM.PayloadError):
        HM.mail_action_payload(payload["action"], **kw)


@pytest.mark.parametrize(
    "args",
    [
        ["mail", "junk", "--message-id", "<CAF=1@mail.gmail.com>"],
        ["mail", "unjunk", "--message-id", "CAF=1@mail.gmail.com", "--account", "Google"],
        ["mail", "block", "--address", "Spam@Example.com"],
        ["mail", "block", "--address", "spam@example.com", "--account", "iCloud"],
        ["mail", "unblock", "--address", "spam@example.com"],
        ["messages", "status"],
    ],
)
def test_reversible_actions_pass_every_pure_check(binaries, root, args):
    code, out = run(binaries["testing"], root, *args)
    assert code == 9 and out["stage"] == "appleevents", out


@pytest.mark.parametrize(
    "args",
    [
        ["mail", "junk"],
        ["mail", "junk", "--message-id", "a b"],
        ["mail", "block"],
        ["mail", "block", "--address", "nope"],
        ["mail", "unblock", "--address", "x@y.z", "--account", "A"],
        ["mail", "junk", "--message-id", "a@b", "--approval", "ap-1"],
        ["messages", "status", "--to", "x"],
    ],
)
def test_reversible_actions_usage_errors_before_framework(binaries, root, args):
    code, out = run(binaries["testing"], root, *args)
    assert code == 2 and out["error"] == "usage", out


# -- approvals for mail.delete and messages.send ------------------------------------------------------

DELETE = {"message-id": "<CAF=del-1@mail.gmail.com>", "account": "Google"}
TEXT = {"to": "+15125550100", "service": "iMessage", "body": "Voy 20 min tarde 👍\nOwner"}


def _hash_for(kind: str) -> str:
    if kind == "delete":
        return HM.mail_action_hash("delete", message_id=DELETE["message-id"], account=DELETE["account"])
    return HM.messages_hash(to=TEXT["to"], service=TEXT["service"], body=TEXT["body"])


def action_db(root: Path, kind: str, **over):
    row = {
        "approval_id": "ap-1",
        "action": "mail.delete" if kind == "delete" else "messages.send",
        "payload_hash": _hash_for(kind),
        "decision": "approved",
        "expires_at": time.time() + 600,
        "used_at": None,
    }
    row.update(over)
    db = sqlite3.connect(root / "data" / "agent.sqlite")
    db.execute(
        "CREATE TABLE harbor_mac_approval (approval_id TEXT PRIMARY KEY, action TEXT, "
        "payload_hash TEXT, decision TEXT, expires_at REAL, used_at TEXT)"
    )
    db.execute(
        "INSERT INTO harbor_mac_approval VALUES "
        "(:approval_id, :action, :payload_hash, :decision, :expires_at, :used_at)",
        row,
    )
    db.commit()
    db.close()


def act(binaries, root, kind, *extra, payload=None, approval="ap-1"):
    if kind == "delete":
        return run(
            binaries["testing"],
            root,
            "mail",
            "delete",
            "--approval",
            approval,
            *extra,
            "--input",
            "-",
            stdin=json.dumps(payload or DELETE),
        )
    return run(
        binaries["testing"],
        root,
        "messages",
        "send",
        "--approval",
        approval,
        *extra,
        "--input",
        "-",
        stdin=json.dumps(payload or TEXT),
    )


LEDGER = ("run", "harbor-mac", "used-approvals", "ap-1")


@pytest.mark.parametrize("kind", ["delete", "text"])
def test_valid_approval_passes_and_nothing_is_burned_before_the_framework(binaries, root, kind):
    action_db(root, kind)
    code, out = act(binaries, root, kind, "--check-only")
    assert code == 0 and out["valid"] is True and out["payload_hash"] == _hash_for(kind), out
    code, out = act(binaries, root, kind)
    assert code == 9 and out["stage"] == "appleevents", out
    # the ledger entry is written only after the permission check, right before the AppleEvent
    assert not root.joinpath(*LEDGER).exists()


@pytest.mark.parametrize("kind", ["delete", "text"])
@pytest.mark.parametrize(
    "over,error",
    [
        ({"expires_at": time.time() - 1}, "approval_expired"),
        ({"used_at": "2026-10-29T03:00:00Z"}, "approval_used"),
        ({"decision": "pending"}, "approval_not_approved"),
        ({"decision": "rejected"}, "approval_not_approved"),
        ({"payload_hash": "0" * 64}, "approval_payload_mismatch"),
        ({"action": "mail.send"}, "approval_wrong_action"),
    ],
)
def test_bad_approvals_refused_before_framework(binaries, root, kind, over, error):
    action_db(root, kind, **over)
    for extra in ((), ("--check-only",)):
        code, out = act(binaries, root, kind, *extra)
        assert code == 4 and out["error"] == error, (extra, out)


@pytest.mark.parametrize("kind", ["delete", "text"])
def test_missing_approval_refused_before_framework(binaries, root, kind):
    code, out = act(binaries, root, kind)
    assert code == 4 and out["error"] == "approval_store_unavailable", out  # no agent.sqlite at all
    action_db(root, kind)
    code, out = act(binaries, root, kind, approval="ap-2")
    assert code == 4 and out["error"] == "approval_not_found", out
    args = ["mail", "delete", "--input", "-"] if kind == "delete" else ["messages", "send", "--input", "-"]
    code, out = run(binaries["testing"], root, *args, stdin=json.dumps(DELETE if kind == "delete" else TEXT))
    assert code == 2 and out["error"] == "usage", out  # no --approval


def test_cross_action_approvals_refused(binaries, root):
    """A delete approval cannot send a text, and the other way round (the hash differs too, but
    the action is checked first)."""
    action_db(root, "delete", action="messages.send")
    code, out = act(binaries, root, "delete")
    assert code == 4 and out["error"] == "approval_wrong_action"


@pytest.mark.parametrize("kind", ["delete", "text"])
def test_used_in_helper_ledger_refused(binaries, root, kind):
    action_db(root, kind)
    led = root.joinpath(*LEDGER)
    led.parent.mkdir(parents=True)
    led.write_text("1 x\n")
    code, out = act(binaries, root, kind)
    assert code == 4 and out["error"] == "approval_used"


def test_changed_payload_needs_a_new_approval(binaries, root):
    action_db(root, "text")
    for change in ({"body": TEXT["body"] + " "}, {"to": "+15125550101"}, {"service": "SMS"}):
        code, out = act(binaries, root, "text", payload={**TEXT, **change})
        assert code == 4 and out["error"] == "approval_payload_mismatch", (change, out)
    root.joinpath("data", "agent.sqlite").unlink()
    action_db(root, "delete")
    for change in ({"message-id": "CAF=del-2@mail.gmail.com"}, {"account": "iCloud"}):
        code, out = act(binaries, root, "delete", payload={**DELETE, **change})
        assert code == 4 and out["error"] == "approval_payload_mismatch", (change, out)
    # the same Message-ID with or without angle brackets is the same approved payload
    code, out = act(
        binaries,
        root,
        "delete",
        "--check-only",
        payload={**DELETE, "message-id": DELETE["message-id"].strip("<>")},
    )
    assert code == 0, out


@pytest.mark.parametrize(
    "payload,error",
    [
        ({**TEXT, "to": "72345"}, "recipient_short_code"),
        ({**TEXT, "body": "x" * 1001}, "body_too_long"),
    ],
)
def test_short_code_and_long_body_refused_even_with_a_matching_approval(binaries, root, payload, error):
    # an approval row exists with the hash of exactly this payload: the input rules still win
    obj = {
        "action": "messages.send",
        "to": payload["to"],
        "chat": "",
        "service": payload["service"],
        "body": payload["body"],
    }
    action_db(root, "text", payload_hash=HM.payload_hash(obj))
    code, out = act(binaries, root, "text", payload=payload)
    assert code == 4 and out["error"] == error, out
    assert not root.joinpath(*LEDGER).exists()


def test_production_build_refuses_without_real_store(binaries, root):
    action_db(root, "text")
    real = Path(pwd.getpwuid(os.getuid()).pw_dir)
    if (real / "agent-harbor" / "data" / "agent.sqlite").exists():
        pytest.skip("a real agent.sqlite exists on this machine")
    code, out = run(
        binaries["production"],
        root,
        "messages",
        "send",
        "--approval",
        "ap-1",
        "--check-only",
        "--input",
        "-",
        stdin=json.dumps(TEXT),
    )
    assert code == 4 and out["error"] == "approval_store_unavailable", out


# -- the source: fixed handlers, prompt rules, order of checks ---------------------------------------


def _actions_src() -> str:
    return (SRC / "Sources" / "actions.swift").read_text()


def _block(src: str, start: str, end: str) -> str:
    return src[src.index(start) : src.index(end, src.index(start))]


def test_scripts_are_fixed_text_with_parameters_only():
    src = _actions_src()
    for name in ("MAIL_ACTIONS_SCRIPT", "MESSAGES_SCRIPT"):
        script = _block(src, f'let {name} = """', '\n"""')
        assert "\\(" not in script, name  # no Swift interpolation: caller data never becomes source
    assert 'let BLOCK_RULE_PREFIX = "Agent Harbor block: "' in src
    block = _block(src, "on block_sender(", "end block_sender")
    assert "name:ruleName" in block and "considering case" in block
    assert "mark read of r to true" in block and "move message of r to dest" in block
    assert "rule type:from header" in block
    unblock = _block(src, "on unblock_sender(", "end unblock_sender")
    assert "delete (every rule whose name is ruleName)" in unblock and "considering case" in unblock
    assert unblock.count("delete") == 1


def test_messages_script_never_fetches_messages_objects():
    # Task 13852: on Darwin 27.2 `every account` (and any `set x to <account/chat/participant>`)
    # failed with -10000 "AppleEvent handler failed", so status and send both failed. Accounts are
    # addressed by index, every property is read in one event, and send names its target inline.
    src = _actions_src()
    script = _block(src, 'let MESSAGES_SCRIPT = """', '\n"""')
    code = "\n".join(line.split("--")[0] for line in script.splitlines())  # without comments
    assert "every account" not in code and "repeat with a in" not in code
    assert "set c to chat id" not in code and "set b to participant" not in code
    assert "contents of a" not in code
    status = _block(script, "on account_list()", "end account_list")
    assert "set n to count of accounts" in status and "repeat with k from 1 to n" in status
    for prop in ("service type", "enabled", "connection status", "description", "id"):
        assert f"({prop} of account k)" in status, prop
    assert status.count("end try") == 5  # one try ... end try per property
    assert "set end of out to {acctSvc, acctOn, acctConn, acctDesc, acctId, acctErrs}" in status
    send = _block(script, "on send_text(", "end send_text")
    assert send.count("send theBody to") == 2
    assert "send theBody to chat id theChat" in send
    assert "send theBody to participant theHandle of account foundIdx" in send
    assert "set chatSvc to (service type of account of chat id theChat) as text" in send
    assert 'if chatSvc is not theService then return "service_mismatch"' in send
    # task 0143: every read before a send answers "not_sent <n>"; the chosen account is re-checked
    assert send.count('return "not_sent " & num') == 3 and 'return "not_sent " & lastErr' in send
    assert send.index("set acctSvc to (service type of account foundIdx)") < send.index(
        "send theBody to participant"
    )
    assert 'if foundIdx is 0 then' in send and 'return "service_unavailable"' in send
    # each send is reached only after its service check, and nothing is retried after a send
    assert send.index("service_mismatch") < send.index("send theBody to chat id")
    assert send.index("service_unavailable") < send.index("send theBody to participant")
    run = _block(src, "func runMessages(", "\n}\n")
    assert 'a.atIndex(6)?.stringValue' in run and '["unreadable"] = errs' in run


def _embedded_applescripts() -> dict[str, str]:
    """Every `let <NAME>_SCRIPT = \"\"\" ... \"\"\"` block in the helper's Swift sources, as the
    AppleScript text the binary hands to NSAppleScript (Swift escapes undone)."""
    import re

    esc = {'"': '"', "\\": "\\", "n": "\n", "t": "\t", "'": "'"}
    out: dict[str, str] = {}
    for f in sorted((ROOT / "tools" / "harbor-mac" / "Sources").glob("*.swift")):
        for m in re.finditer(r'let (\w+_SCRIPT) = """\n(.*?)\n"""', f.read_text(), re.S):
            bad = {e for e in re.findall(r"\\(.)", m.group(2)) if e not in esc}
            # interpolation \( or any escape this test does not model fails here, never passes quietly
            assert not bad, f"{m.group(1)}: unsupported Swift escapes {sorted(bad)}"
            body = re.sub(r"\\(.)", lambda e: esc[e.group(1)], m.group(2))  # one pass, like Swift
            out[f"{f.name}:{m.group(1)}"] = body
    return out


def test_every_embedded_applescript_compiles(tmp_path):
    # Task 0143 (review 13882): `st` is an AppleScript reserved word, so MESSAGES_SCRIPT did not
    # compile (-2741) while every string test passed. osacompile is the real AppleScript compiler;
    # compiling never runs the script and never sends an Apple event.
    scripts = _embedded_applescripts()
    expected = {
        "actions.swift:MESSAGES_SCRIPT",
        "actions.swift:MAIL_ACTIONS_SCRIPT",
        "main.swift:MAIL_SCRIPT",
    }
    assert expected <= set(scripts)
    osacompile = shutil.which("osacompile") or (
        "/usr/bin/osacompile" if Path("/usr/bin/osacompile").exists() else None
    )
    if osacompile is None:
        pytest.skip("osacompile not available (not macOS)")
    for i, (name, text) in enumerate(sorted(scripts.items())):
        src = tmp_path / f"s{i}.applescript"
        src.write_text(text)
        out = tmp_path / f"s{i}.scpt"
        r = subprocess.run([osacompile, "-o", str(out), str(src)], capture_output=True, text=True)
        assert r.returncode == 0, f"{name} does not compile: {r.stderr.strip()}"


def test_messages_permission_prompts_only_in_setup():
    src = _actions_src()
    assert 'let MESSAGES_BUNDLE = "com.apple.MobileSMS"' in src
    assert "AEDeterminePermissionToAutomateTarget(target.aeDesc, CORE_CLASS, GET_DATA, ask)" in src
    assert src.count("messagesPermissionLaunching(ask: true)") == 1
    setup = _block(src, "func runSetupMessages()", "\n}\n")
    assert "messagesPermissionLaunching(ask: true)" in setup
    assert "messagesPermissionLaunching(ask: false)" in _block(src, "func requireMessages()", "\n}\n")
    main = (SRC / "Sources" / "main.swift").read_text()
    assert "messagesPermission(ask: false)" in _block(main, "func runStatus()", "\n}\n")
    assert '"messages": messages' in main


@pytest.mark.parametrize(
    "fn,action", [("func runMailAction(", "MAIL_DELETE"), ('case "messages send":', "MESSAGES_SEND")]
)
def test_approval_checked_then_permission_then_burned_then_acted(fn, action):
    src = _actions_src()
    body = src[src.rindex(fn) if fn.startswith("case") else src.index(fn) :]
    i_check = body.index("try checkApproval(id, hash: ")
    i_perm = body.index("try require", i_check)
    i_burn = body.index("try consumeApproval(", i_perm)
    i_call = body.index("callHandler(", i_burn)
    assert i_check < i_perm < i_burn < i_call
    assert action in body[i_check:i_perm]


def test_action_timeout_fits_the_python_caller():
    src = _actions_src()
    assert "let ACTION_TIMEOUT_S = 25.0" in src
    from agent_harbor.engine import executor as X

    assert 25.0 + 3 < X.HELPER_TIMEOUT_S  # the parent waits 3 s longer than the disclaimed child


def test_build_prints_cdhash_and_hardened_flags(binaries):
    for kind in ("production", "testing"):
        out = BUILD_OUTPUT[kind]
        assert "Identifier=com.agentharbor.harbor-mac" in out, out
        assert "flags=0x10002(adhoc,runtime)" in out, out
        line = next(x for x in out.splitlines() if x.startswith("CDHash="))
        assert len(line.split("=", 1)[1]) == 40


# -- the Python side: version read from the binary, helper_too_old for 1.5 commands -----------------


def test_python_reads_1_6_1_from_the_built_binaries(binaries):
    for b in binaries.values():
        assert HM.helper_version(b) == (1, 6, 1)
        assert HM.too_old(b, "messages", "send") is None
        assert HM.too_old(b, "mail", "junk") is None
        assert HM.supports_alarms(b)  # task 0120 S1b


def _fake_helper(path: Path, version: str | None, marker: Path) -> Path:
    plist = (
        "" if version is None else f"# <key>CFBundleShortVersionString</key>\t<string>{version}</string>\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'#!/bin/sh\n{plist}echo ran > \'{marker}\'\nprintf \'{{"ok": true, "args": "%s"}}\\n\' "$*"\n'
    )
    path.chmod(0o755)
    return path


@pytest.mark.parametrize(
    "version,ok",
    [
        ("1.4.0", False),
        ("1.3.1", False),
        ("0.9.99", False),
        (None, False),
        ("1.5.0", True),
        ("1.10.0", True),
        ("2.0.0", True),
    ],
)
def test_invoker_answers_helper_too_old_without_running_the_binary(tmp_path, version, ok):
    from agent_harbor.worker.engine_email import HarborMac

    marker = tmp_path / "ran"
    h = _fake_helper(tmp_path / "libexec" / "harbor-mac", version, marker)
    for group, cmd, params in (
        ("mail", "junk", {"message-id": "a@b"}),
        ("mail", "block", {"address": "a@b.co"}),
        ("mail", "delete", {"message-id": "a@b"}),
        ("messages", "send", TEXT),
        ("messages", "status", {}),
        ("setup", "messages", {}),
    ):
        res = HarborMac(h).call(group, cmd, params)
        if ok:
            assert res.code == 0 and res.data["args"].startswith(f"{group} {cmd}"), res
        else:
            assert res.code == 3 and res.data["error"] == "helper_too_old", res
            assert res.data["needs"] == "1.5.0" and res.data["installed"] == (version or "unknown")
            assert not marker.exists()  # never run
    # older commands are not gated by the 1.5 check (their own wrappers decide)
    marker.unlink(missing_ok=True)
    res = HarborMac(h).call("cal", "calendars", {})
    assert res.code == 0 and marker.exists()


def test_invoker_not_installed_first(tmp_path):
    from agent_harbor.worker.engine_email import HarborMac

    res = HarborMac(tmp_path / "nope").call("mail", "junk", {"message-id": "a@b"})
    assert res.code == 3 and res.data["error"] == "not_installed"


def test_version_cache_sees_a_swap(tmp_path):
    h = _fake_helper(tmp_path / "harbor-mac", "1.4.0", tmp_path / "m")
    assert HM.helper_version(h) == (1, 4, 0)
    new = _fake_helper(tmp_path / "harbor-mac.new", "1.5.0", tmp_path / "m")
    os.replace(new, h)
    assert HM.helper_version(h) == (1, 5, 0)
    assert HM.helper_version(tmp_path / "missing") is None
    (tmp_path / "dir").mkdir()
    assert HM.helper_version(tmp_path / "dir") is None


def test_install_status_shows_embedded_version_without_running(app, binaries):
    stage(app, binaries["production"])
    p = sh(app, "status")
    assert p.returncode == 0
    line = next(x for x in p.stdout.splitlines() if x.startswith("harbor-mac.new:"))
    assert line.endswith("version 1.6.1") and "CDHash " in line, p.stdout


# ---- task 0143: stable signing identity (grants survive a rebuild) --------------------------------


def test_build_refuses_a_malformed_signing_identity(tmp_path):
    kc = tmp_path / "k.keychain-db"
    kc.write_bytes(b"")
    p = subprocess.run(
        ["/bin/zsh", str(BUILD), "--out", str(tmp_path / "hm"), "--identity", "abc", "--keychain", str(kc)],
        capture_output=True, text=True, timeout=60,
    )
    assert p.returncode == 2 and "40-hex SHA-1" in p.stderr
    assert not (tmp_path / "hm").exists()


def test_build_never_signs_without_a_terminal_for_the_keychain_password(tmp_path):
    kc = tmp_path / "k.keychain-db"
    kc.write_bytes(b"")
    p = subprocess.run(
        [
            "/bin/zsh",
            str(BUILD),
            "--out",
            str(tmp_path / "hm"),
            "--identity",
            "A" * 40,
            "--keychain",
            f"{kc}",
        ],
        capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp_path)},
    )
    assert p.returncode == 1 and "no terminal" in p.stderr
    assert not (tmp_path / "hm").exists()


def test_signing_script_status_and_create_needs_a_terminal(tmp_path):
    script = ROOT / "scripts" / "harbor-mac-signing.sh"
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "HARBOR_APP_ROOT": str(tmp_path / "app"),
        "HARBOR_SIGNING_KEYCHAIN": str(tmp_path / "s.keychain-db"),
    }
    assert subprocess.run(["/bin/zsh", "-n", str(script)]).returncode == 0
    st = subprocess.run(["/bin/zsh", str(script), "status"], capture_output=True, text=True, env=env)
    assert st.returncode == 0 and "config: none" in st.stdout and "keychain: none" in st.stdout
    cr = subprocess.run(
        ["/bin/zsh", str(script), "create"], capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL
    )
    assert cr.returncode == 2 and "needs a terminal" in cr.stderr
    assert not (tmp_path / "s.keychain-db").exists()


def test_swap_without_flag_only_for_the_same_certificate_signer():
    src = INSTALL.read_text()
    assert "if same_signer $STAGED $BIN; then keep=1; else require_flag; fi" in src
    same = src[src.index("same_signer(){") : src.index("}", src.index("same_signer(){"))]
    # an ad-hoc requirement is `cdhash H"..."`: never "the same signer"
    assert '*"certificate leaf"*' in same and "identifier" in same
