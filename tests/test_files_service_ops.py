"""W11 (2026-10-27): operating harbor-files (and the transcribe label) on the mini.

- ops/selfheal/apply-files-service.sh on the selfheal fixture (after the maintenance-window patch):
  applies, idempotent, dry run, exit 3 on an unexpected version, exit 4 while selfheal runs, exit 5
  while the service does not answer, atomic; the patched selfheal run for real in a sandbox.
- ops/harbor-maintenance knows harbor_files and harbor_transcribe.
- scripts/install-mini.sh: files/transcribe only when requested, missing plist = clean FAIL, caller
  token (secrets.env + Keychain via stdin, never argv), prep_files order, /v1/health check,
  end-to-end --launchd-only runs with fake launchctl/curl/security/python.
- files.sqlite (real schema, FTS5) goes through the nightly backup and restore.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import BACKUP, PY
from test_maintenance_window import FAKES, copy_fixture, fake_launchctl
from test_maintenance_window import apply as apply_maint

ROOT = Path(__file__).resolve().parents[1]
APPLY = ROOT / "ops" / "selfheal" / "apply-files-service.sh"
HELPER = ROOT / "ops" / "harbor-maintenance"
INSTALL = ROOT / "scripts" / "install-mini.sh"
SHA = "b" * 40


# ---- selfheal apply script ---------------------------------------------------------------------


def apply(d: Path, *extra: str, env=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "/bin/zsh",
            str(APPLY),
            "--selfheal",
            str(d / "selfheal.sh"),
            "--readme",
            str(d / "README.md"),
            *extra,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


@pytest.fixture
def maint_patched(tmp_path) -> Path:
    """The fixture as it is on the mini now: notify patch + maintenance-window patch."""
    d = copy_fixture(tmp_path)
    assert apply_maint(d).returncode == 0
    for p in d.glob("*.bak-*"):
        p.unlink()
    return d


@pytest.fixture
def sandbox(maint_patched, tmp_path):
    """The fully patched selfheal run for real with fake commands; curl answers harbor-files'
    health according to <tmp>/files-health (missing = down)."""
    assert apply(maint_patched, "--no-health-check").returncode == 0
    home = tmp_path / "home"
    (home / "selfheal").mkdir(parents=True)
    fake = tmp_path / "bin"
    fake.mkdir()
    health = tmp_path / "files-health"
    fakes = dict(FAKES)
    fakes["curl"] = (
        'echo "curl $*" >> $CALLS; case "$*" in *pushover*) exit 0;; '
        f"*8745/v1/health*) [ -f {health} ] || exit 7; "
        f'case "$*" in *-o\\ /dev/null*) exit 0;; esac; cat {health}; exit 0;; '
        "esac; exit 7"
    )
    for name, body in fakes.items():
        (fake / name).write_text(f"#!/bin/zsh\n{body}\n")
        (fake / name).chmod(0o755)
    src = (maint_patched / "selfheal.sh").read_text()
    path_line = next(ln for ln in src.splitlines() if ln.startswith("export PATH="))
    (home / "selfheal" / "selfheal.sh").write_text(
        src.replace(path_line, f"export PATH={fake}:/usr/bin:/bin:/usr/sbin:/sbin", 1)
    )
    vig = home / "monitoring" / "scripts" / "watchdog"
    vig.mkdir(parents=True)
    (vig / "watchdog.sh").write_text(":\n")
    (home / "monitoring" / ".pushover").write_text("PUSHOVER_APP_TOKEN=t\nPUSHOVER_USER_KEY=u\n")
    maint = home / "agent-harbor" / "run" / "maintenance"
    maint.mkdir(parents=True)
    calls = tmp_path / "calls"
    calls.write_text("")

    def run(services: str = "harbor_files") -> str:
        env = {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "CALLS": str(calls),
            "SELFHEAL_ONLY": services,
            "SELFHEAL_CLAUDE_TIMEOUT": "777",
        }
        r = subprocess.run(
            ["/bin/zsh", str(home / "selfheal" / "selfheal.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert r.returncode == 0, r.stderr
        logs = list((home / "selfheal" / "logs").glob("*.log"))
        return logs[0].read_text() if logs else ""

    return {"run": run, "calls": calls, "health": health, "maint": maint, "home": home}


# ---- harbor-maintenance ------------------------------------------------------------------------


def test_helper_knows_files_and_transcribe(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "HARBOR_MAINT_DIR": str(tmp_path / "m")}
    r = subprocess.run(
        ["/bin/zsh", str(HELPER), "start", "harbor_files,harbor_transcribe", "10", "w11"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 0, r.stderr
    assert sorted(p.name for p in (tmp_path / "m").iterdir()) == [
        "harbor_files.until",
        "harbor_transcribe.until",
    ]
    st = subprocess.run(["/bin/zsh", str(HELPER), "status"], capture_output=True, text=True, env=env).stdout
    assert "harbor_files: in maintenance" in st and "harbor_transcribe: in maintenance" in st


# ---- installer -----------------------------------------------------------------------------------


def lib(code: str, env: dict) -> subprocess.CompletedProcess:
    e = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": os.environ["HOME"], **env}
    return subprocess.run(
        ["/bin/zsh", "-c", f'AH_INSTALL_LIB_ONLY=1 source "$0"; {code}', str(INSTALL)],
        capture_output=True,
        text=True,
        env=e,
        timeout=120,
    )


def test_core_default_and_maint_names(tmp_path):
    ld = fake_launchctl(tmp_path)
    r = lib(
        "print CORE=${(j:,:)CORE_LABELS}; print -l -- $(maint_names files transcribe);"
        " print W1=${(j:,:)$(window_labels coordinator)}; print W2=${(j:,:)$(window_labels files)}",
        {"AH_LAUNCHCTL": ld["bin"]},
    )
    assert "CORE=coordinator,worker,tcc-watch,backup" in r.stdout
    assert "harbor_files\nharbor_transcribe" in r.stdout
    assert "W1=coordinator worker tcc-watch backup" in r.stdout.replace(",", " ")
    assert "W2=coordinator worker tcc-watch backup files" in r.stdout.replace(",", " ")
    (ld["state"] / "com.agentharbor.transcribe").write_text("")  # already loaded: gets a window too
    r = lib("print W=${(j:,:)$(window_labels)}", {"AH_LAUNCHCTL": ld["bin"]})
    assert "W=coordinator worker tcc-watch backup transcribe" in r.stdout.replace(",", " ")
    text = INSTALL.read_text()
    assert "AGENTS=${(j:,:)CORE_LABELS}" in text  # files/transcribe never loaded by default


def test_require_plists(tmp_path):
    (tmp_path / "launchd" / "mini").mkdir(parents=True)
    (tmp_path / "launchd/mini/com.agentharbor.files.plist").write_text("x")
    assert lib(f"require_plists {tmp_path} files", {}).returncode == 0
    assert lib(f"require_plists {tmp_path}", {}).returncode == 0  # nothing requested
    r = lib(f"require_plists {tmp_path} files transcribe", {})
    assert r.returncode == 1 and "agent 'transcribe' was requested" in r.stdout
    assert "com.agentharbor.transcribe.plist is not in the installed tree" in r.stdout


def fake_security(tmp_path: Path, broken: bool = False) -> tuple[Path, Path, Path]:
    """A login Keychain stand-in: one file per item (-s) in <tmp>/kc/. Logs every argv to
    <tmp>/sec.log. `-i` reads one add-generic-password command from stdin. broken = writes never
    land. Returns (program, the file of item harbor-files-token-pilot, log)."""
    kc, log = tmp_path / "kc", tmp_path / "sec.log"
    kc.mkdir(exist_ok=True)
    sec = tmp_path / "security"
    sec.write_text(f"""#!/bin/zsh
print -r -- "argv: $*" >> {log}
item=""; w=""
if [[ $1 == -i ]]; then
  read -r line; set -- ${{=line}}
  {"exit 0" if broken else ""}
  while (( $# )); do [[ $1 == -s ]] && item=$2; [[ $1 == -w ]] && w=$2; shift; done
  [[ -n $item && -n $w ]] && {{ print -rn -- $w > {kc}/$item; exit 0; }}; exit 1
fi
if [[ $1 == find-generic-password ]]; then
  while (( $# )); do [[ $1 == -s ]] && item=$2; shift; done
  [[ -f {kc}/$item ]] && {{ cat {kc}/$item; print; exit 0; }}
fi
exit 44
""")
    sec.chmod(0o755)
    return sec, kc / "harbor-files-token-pilot", log


def test_files_token_generated_once_copied_by_stdin_and_kept(tmp_path):
    sec, store, log = fake_security(tmp_path)
    secrets = tmp_path / "secrets.env"
    secrets.write_text("TELEGRAM_BOT_TOKEN=x\n")
    secrets.chmod(0o600)
    env = {"AH_SECURITY": str(sec)}
    r = lib(f"ensure_files_token {secrets} HARBOR_FILES_TOKEN harbor-files-token-pilot pilot", env)
    assert r.returncode == 0, r.stdout + r.stderr
    tok = next(
        ln.split("=", 1)[1] for ln in secrets.read_text().splitlines() if ln.startswith("HARBOR_FILES")
    )
    assert len(tok) == 64 and store.read_text() == tok and "generated" in r.stdout and "written" in r.stdout
    assert tok not in r.stdout + r.stderr and tok not in log.read_text()  # never printed, never in argv
    assert "TELEGRAM_BOT_TOKEN=x" in secrets.read_text() and secrets.stat().st_mode & 0o777 == 0o600
    r = lib(f"ensure_files_token {secrets} HARBOR_FILES_TOKEN harbor-files-token-pilot pilot", env)
    assert r.returncode == 0 and "(kept)" in r.stdout and "matches" in r.stdout
    assert secrets.read_text().count("HARBOR_FILES_TOKEN=") == 1
    # the Keychain copy differs (e.g. after a restore): rewritten from secrets.env, not rotated
    store.write_text("stale")
    r = lib(f"ensure_files_token {secrets} HARBOR_FILES_TOKEN harbor-files-token-pilot pilot", env)
    assert r.returncode == 0 and store.read_text() == tok and "written" in r.stdout


def test_files_token_keychain_failure_is_a_warning(tmp_path):
    sec, store, _ = fake_security(tmp_path, broken=True)
    secrets = tmp_path / "secrets.env"
    secrets.write_text("")
    secrets.chmod(0o600)
    r = lib(
        f"ensure_files_token {secrets} HARBOR_FILES_TOKEN harbor-files-token-pilot pilot",
        {"AH_SECURITY": str(sec)},
    )
    # fix h: secrets.env holds the token and harbor-files falls back to it, so this is a NOTE
    assert r.returncode == 2 and r.stdout.startswith("NOTE") and "WARNING" not in r.stdout
    assert "reads the pilot token from secrets.env instead" in r.stdout and "--launchd-only" in r.stdout
    assert "HARBOR_FILES_TOKEN=" in secrets.read_text() and not store.exists()
    r = lib(f"ensure_files_token {tmp_path / 'none'} K harbor-files-token-pilot", {"AH_SECURITY": str(sec)})
    assert r.returncode == 1


def test_files_tokens_both_callers_and_warning(tmp_path):
    """Review fix wave A (finding 1): both tokens in one call, used by step g before any load."""
    sec, _, log = fake_security(tmp_path)
    secrets = tmp_path / "secrets.env"
    secrets.write_text("TELEGRAM_BOT_TOKEN=x\n")
    secrets.chmod(0o600)
    r = lib(f"ensure_files_tokens {secrets}", {"AH_SECURITY": str(sec)})
    assert r.returncode == 0, r.stdout + r.stderr
    env_lines = dict(ln.split("=", 1) for ln in secrets.read_text().splitlines() if ln)
    for key, item in (
        ("HARBOR_FILES_TOKEN", "harbor-files-token-pilot"),
        ("HARBOR_FILES_TOKEN_AGENTS", "harbor-files-token-agents"),
    ):
        assert len(env_lines[key]) == 64 and (tmp_path / "kc" / item).read_text() == env_lines[key]
        assert env_lines[key] not in r.stdout + log.read_text()  # never printed, never in argv
    b = tmp_path / "broken"
    b.mkdir()
    bsec, _, _ = fake_security(b, broken=True)
    r = lib(f"ensure_files_tokens {secrets}", {"AH_SECURITY": str(bsec)})
    # Keychain copy missing: rc 2 (not a FAIL), printed as a NOTE (fix h: secrets.env fallback)
    assert r.returncode == 2 and r.stdout.count("NOTE ") == 2 and "WARNING" not in r.stdout
    assert lib(f"ensure_files_tokens {tmp_path / 'none'}", {"AH_SECURITY": str(sec)}).returncode == 1


def test_files_tokens_come_before_any_job_loads():
    """Step g (full install) and the --launchd-only preamble make the tokens; both run before the
    step k loop, which loads the coordinator before files."""
    text = INSTALL.read_text()
    k_loop = text.index("# ---- k + l. LaunchAgents")
    g = text.index("STEP=g-files-tokens")
    lo = text.index("STEP=a-files-tokens")
    assert text.index("STEP=g-secrets") < g < k_loop and lo < text.index(
        "maint_begin $TREE/ops/harbor-maintenance"
    )
    for at in (g, lo):
        block = text[at - 200 : at + 400]
        assert "(( ${SEL[(Ie)files]} ))" in block and "ensure_files_tokens $SEC" in block


def fake_python(tmp_path: Path, fail: str = "") -> tuple[Path, Path]:
    log = tmp_path / "py.log"
    py = tmp_path / "python"
    py.write_text(f"""#!/bin/zsh
print -r -- "HARBOR_HOME=$HARBOR_HOME $*" >> {log}
[[ "$*" == *" {fail or "NEVER"}"* ]] && {{ print "FAIL  HomeData: not responding"; exit 1; }}
print "ok $3"
""")
    py.chmod(0o755)
    return py, log


def test_prep_files_order_and_failure(tmp_path):
    app = tmp_path / "app"
    (app / "config").mkdir(parents=True)
    (app / "config" / "secrets.env").write_text("")
    (app / "config" / "secrets.env").chmod(0o600)
    sec, _, _ = fake_security(tmp_path)
    py, log = fake_python(tmp_path)
    r = lib(f"prep_files {app} {py}", {"AH_SECURITY": str(sec)})
    assert r.returncode == 0, r.stdout
    calls = log.read_text().splitlines()
    assert [c.split()[3] for c in calls] == ["migrate", "register-caller", "register-caller", "check"]
    assert all(c.startswith(f"HARBOR_HOME={app} -m agent_harbor.files") for c in calls)
    # task 0050: W10's two callers, pilot (coordinator) and agents (the files catalog tool)
    for i, who in ((1, "pilot"), (2, "agents")):
        assert (
            f"--name {who} --token-keychain harbor-files-token-{who} --scopes personal,project:*"
            " --default-scope personal"
        ) in calls[i]
    env_lines = dict(
        ln.split("=", 1) for ln in (app / "config" / "secrets.env").read_text().splitlines() if ln
    )
    assert set(env_lines) == {"HARBOR_FILES_TOKEN", "HARBOR_FILES_TOKEN_AGENTS"}
    assert env_lines["HARBOR_FILES_TOKEN"] != env_lines["HARBOR_FILES_TOKEN_AGENTS"]
    kc = tmp_path / "kc"
    assert (kc / "harbor-files-token-pilot").read_text() == env_lines["HARBOR_FILES_TOKEN"]
    assert (kc / "harbor-files-token-agents").read_text() == env_lines["HARBOR_FILES_TOKEN_AGENTS"]
    assert not any(v in r.stdout for v in env_lines.values())  # never printed
    log.unlink()
    py, log = fake_python(tmp_path, fail="check")
    r = lib(f"prep_files {app} {py}", {"AH_SECURITY": str(sec)})
    assert r.returncode == 1 and "files check failed" in r.stdout


def fake_curl(tmp_path: Path, answer: bool = True) -> Path:
    c = tmp_path / "curl"
    c.write_text(
        '#!/bin/zsh\nprint -r -- "$*" >> '
        + str(tmp_path / "curl.log")
        + "\n"
        + ('print -rn -- \'{"ok":true,"service":"x","busy":false}\'; exit 0\n' if answer else "exit 7\n")
    )
    c.chmod(0o755)
    return c


def test_svc_health(tmp_path):
    r = lib("svc_health 8745", {"AH_CURL": str(fake_curl(tmp_path))})
    assert r.returncode == 0 and '"ok":true' in r.stdout
    assert "-sf -m 10 http://127.0.0.1:8745/v1/health" in (tmp_path / "curl.log").read_text()
    d = tmp_path / "down"
    d.mkdir()
    r = lib("svc_health 8746 1", {"AH_CURL": str(fake_curl(d, answer=False))})
    assert r.returncode == 1 and "no answer on 127.0.0.1:8746/v1/health within 1 s" in r.stdout


def files_world(tmp_path: Path, with_transcribe_plist: bool = False) -> tuple[dict, dict]:
    app = tmp_path / "app"
    (app / "app" / "launchd" / "mini").mkdir(parents=True)
    (app / "app" / "ops").mkdir()
    (app / "app" / ".installed-commit").write_text(SHA + "\n")
    shutil.copy(ROOT / "launchd/mini/com.agentharbor.files.plist", app / "app/launchd/mini/")
    if with_transcribe_plist:
        shutil.copy(
            ROOT / "launchd/mini/com.agentharbor.files.plist",
            app / "app/launchd/mini/com.agentharbor.transcribe.plist",
        )
    shutil.copy(HELPER, app / "app" / "ops" / "harbor-maintenance")
    (app / "config").mkdir()
    (app / "config" / "secrets.env").write_text("TELEGRAM_BOT_TOKEN=x\n")
    (app / "config" / "secrets.env").chmod(0o600)
    (app / "venv" / "bin").mkdir(parents=True)
    py, pylog = fake_python(tmp_path)
    shutil.copy(py, app / "venv" / "bin" / "python")
    exe = tmp_path / "exe"
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    ld = fake_launchctl(tmp_path)
    sec, store, _ = fake_security(tmp_path)
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp_path),
        "AH_HOME": str(tmp_path),
        "AH_APP": str(app),
        "AH_PY": str(exe),
        "AH_CLAUDE": str(exe),
        "AH_UV": str(exe),
        "AH_LAUNCHCTL": ld["bin"],
        "AH_LAUNCH_AGENTS": str(tmp_path / "LA"),
        "AH_EXPECT_USER": subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip(),
        "AH_SELFHEAL_DIR": str(tmp_path / "selfheal"),
        "AH_CURL": str(fake_curl(tmp_path)),
        "AH_SECURITY": str(sec),
        "AH_SVC_WAIT": "2",
    }
    return env, {"ld": ld, "app": app, "store": store, "pylog": pylog}


@pytest.mark.skipif(not Path("/usr/bin/plutil").exists(), reason="macOS plutil")
def test_install_files_launchd_only_end_to_end(tmp_path):
    env, w = files_world(tmp_path)
    r = subprocess.run(
        ["/bin/zsh", str(INSTALL), SHA, "--agents", "files", "--launchd-only"],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout
    assert "selfheal maintenance window started for harbor_files" in out
    assert "PASS  [k-files] files.sqlite migrated, callers pilot, agents registered, check passed" in out
    # review fix wave A (finding 1): the tokens exist before anything is loaded
    assert out.index("PASS  [a-files-tokens]") < out.index("PASS  [k-files]")
    assert "PASS  [l-files] com.agentharbor.files answers on 127.0.0.1:8745/v1/health" in out
    assert "PASS  [l-maint] selfheal maintenance window ended" in out
    assert "bootstrap com.agentharbor.files maint=harbor_files.until" in w["ld"]["log"].read_text()
    assert not list(w["ld"]["maint"].iterdir())
    assert len(w["store"].read_text()) == 64
    assert "transcribe" not in w["ld"]["log"].read_text()


@pytest.mark.skipif(not Path("/usr/bin/plutil").exists(), reason="macOS plutil")
def test_install_transcribe_without_plist_fails_before_anything(tmp_path):
    env, w = files_world(tmp_path)
    r = subprocess.run(
        ["/bin/zsh", str(INSTALL), SHA, "--agents", "files,transcribe", "--launchd-only"],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert r.returncode == 1 and "agent 'transcribe' was requested" in r.stdout
    assert not w["ld"]["log"].exists() or "bootstrap" not in w["ld"]["log"].read_text()
    assert not w["ld"]["maint"].exists() or not list(w["ld"]["maint"].iterdir())
    assert not w["pylog"].exists()


@pytest.mark.skipif(not Path("/usr/bin/plutil").exists(), reason="macOS plutil")
def test_install_transcribe_with_plist_and_failing_health(tmp_path):
    env, w = files_world(tmp_path, with_transcribe_plist=True)
    tpy, tlog = fake_transcribe_python(tmp_path, w["app"])
    d = tmp_path / "down"
    d.mkdir()
    env["AH_CURL"] = str(fake_curl(d, answer=False))
    r = subprocess.run(
        ["/bin/zsh", str(INSTALL), SHA, "--agents", "transcribe", "--launchd-only"],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert r.returncode == 1 and "FAIL  [l-transcribe]" in r.stdout and "127.0.0.1:8746" in r.stdout
    assert [p.name for p in w["ld"]["maint"].iterdir()] == ["harbor_transcribe.until"]  # left to expire
    assert not w["pylog"].exists()  # files prep never runs for transcribe
    # task 0050: its own venv was checked before the load; the model is never fetched implicitly
    assert "PASS  [k-transcribe] transcribe venv checked" in r.stdout
    assert [ln.split()[3] for ln in tlog.read_text().splitlines()] == ["check"]


# ---- transcribe venv and model (wave A integration, task 0050) -------------------------------------


def fake_transcribe_python(tmp_path: Path, app: Path, model: bool = True, mlx: bool = True):
    """<app>/venv-transcribe/bin/python: logs argv, answers `check` like the real one."""
    mlx_line = (
        'print "PASS  mlx-whisper importable (ok)"'
        if mlx
        else 'print "FAIL  mlx-whisper importable (no module)"; bad=1'
    )
    model_line = (
        'print "PASS  model large-v3-turbo: x"'
        if model
        else 'print "FAIL  model large-v3-turbo: not in y (run fetch-model)"; bad=1'
    )
    log = tmp_path / "tpy.log"
    vb = app / "venv-transcribe" / "bin"
    vb.mkdir(parents=True, exist_ok=True)
    py = vb / "python"
    py.write_text(f"""#!/bin/zsh
print -r -- "HARBOR_HOME=$HARBOR_HOME $*" >> {log}
[[ $3 == fetch-model ]] && {{ print "model large-v3-turbo in x"; exit 0; }}
bad=0
{mlx_line}
{model_line}
exit $bad
""")
    py.chmod(0o755)
    return py, log


def test_prep_transcribe_check_model_warning_and_failures(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    r = lib(f"prep_transcribe {app} 0", {})
    assert r.returncode == 1 and "run a full install with transcribe" in r.stdout
    _, log = fake_transcribe_python(tmp_path, app)
    r = lib(f"prep_transcribe {app} 0", {})
    assert r.returncode == 0 and "PASS  model" in r.stdout
    assert [ln.split()[3] for ln in log.read_text().splitlines()] == ["check"]  # no download
    log.unlink()
    fake_transcribe_python(tmp_path, app, model=False)
    r = lib(f"prep_transcribe {app} 0", {})
    assert r.returncode == 2 and "WARNING the transcription model is not downloaded" in r.stdout
    assert "--fetch-transcribe-model" in r.stdout
    fake_transcribe_python(tmp_path, app, model=False, mlx=False)
    r = lib(f"prep_transcribe {app} 0", {})
    assert r.returncode == 1 and "transcribe check failed" in r.stdout


def test_prep_transcribe_fetches_only_when_asked_and_with_room(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    _, log = fake_transcribe_python(tmp_path, app)
    r = lib(f"prep_transcribe {app} 1", {"AH_TRANSCRIBE_MIN_FREE_GB": "999999"})
    assert r.returncode == 1 and "fetch-model needs 999999 GB" in r.stdout and not log.exists()
    r = lib(f"prep_transcribe {app} 1", {"AH_TRANSCRIBE_MIN_FREE_GB": "0"})
    assert r.returncode == 0, r.stdout
    calls = log.read_text().splitlines()
    assert [ln.split()[3] for ln in calls] == ["fetch-model", "check"]
    assert all(ln.startswith(f"HARBOR_HOME={app} -m agent_harbor.transcribe") for ln in calls)


def fake_uv(tmp_path: Path) -> tuple[Path, Path]:
    """uv stand-in: `venv` makes the directory, `export` writes the file, `pip` logs."""
    log = tmp_path / "uv.log"
    uv = tmp_path / "uv"
    uv.write_text(f"""#!/bin/zsh
print -r -- "$*" >> {log}
case $1 in
  venv) d=${{@[-1]}}; mkdir -p $d/bin && print "home = /x" > $d/pyvenv.cfg ;;
  export) while (( $# )); do [[ $1 == -o ]] && print "x==1 --hash=sha256:00" > $2; shift; done ;;
esac
exit 0
""")
    uv.chmod(0o755)
    return uv, log


def granted_python(tmp_path: Path) -> Path:
    py = tmp_path / "granted" / "python3.12"
    py.parent.mkdir()
    py.write_text("#!/bin/zsh\nprint -r -- ${0:A}\n")  # answers the realpath check with itself
    py.chmod(0o755)
    return py


def test_build_transcribe_venv_locked_hashes_no_deps_on_the_granted_python(tmp_path):
    app = tmp_path / "app"
    (app / "app").mkdir(parents=True)
    (app / "run").mkdir()
    uv, log = fake_uv(tmp_path)
    py = granted_python(tmp_path)
    env = {"AH_UV": str(uv)}
    r = lib(f"build_transcribe_venv {app} {py}", env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"the interpreter is exactly {py}" in r.stdout
    vpy = app / "venv-transcribe" / "bin" / "python"
    assert vpy.resolve() == py.resolve()
    calls = log.read_text().splitlines()
    assert calls[0].startswith("venv --quiet --python") and calls[0].endswith("venv-transcribe")
    assert "export --frozen --no-dev --no-emit-project --extra transcribe" in calls[1]
    assert "requirements-transcribe.txt" in calls[1]
    assert "--require-hashes -r" in calls[2] and str(vpy) in calls[2]
    assert "--no-deps --reinstall" in calls[3] and calls[3].endswith(str(app / "app"))
    # a refresh keeps the venv (already on the granted binary): no second `uv venv`
    log.unlink()
    assert lib(f"build_transcribe_venv {app} {py}", env).returncode == 0
    assert not any(c.startswith("venv ") for c in log.read_text().splitlines())


def test_build_transcribe_venv_refuses_another_interpreter(tmp_path):
    app = tmp_path / "app"
    (app / "app").mkdir(parents=True)
    (app / "run").mkdir()
    uv, _ = fake_uv(tmp_path)
    py = granted_python(tmp_path)
    other = tmp_path / "other"
    other.write_text("#!/bin/zsh\nprint -r -- /opt/elsewhere/python3.12\n")
    other.chmod(0o755)
    # the venv's python resolves to `py`, but `py` reports another binary at run time
    py.write_text(f"#!/bin/zsh\nexec {other}\n")
    r = lib(f"build_transcribe_venv {app} {py}", {"AH_UV": str(uv)})
    assert r.returncode == 1 and "runs /opt/elsewhere/python3.12, not the granted" in r.stdout


def test_fetch_flag_needs_transcribe_and_installer_wires_it():
    r = subprocess.run(
        ["/bin/zsh", str(INSTALL), "a" * 40, "--agents", "files", "--fetch-transcribe-model"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 1 and "--fetch-transcribe-model only goes with transcribe" in r.stdout
    text = INSTALL.read_text()
    assert "build_transcribe_venv $APP $PY" in text and "prep_transcribe $APP $FETCH_MODEL" in text
    assert text.count("agent_harbor.transcribe fetch-model") == 1  # one call, inside prep_transcribe


# ---- files.sqlite in the nightly backup ----------------------------------------------------------


def test_files_sqlite_with_fts5_is_backed_up_and_restored(tmp_path):
    from agent_harbor.files.store import FilesDB

    data, config, staging = tmp_path / "data", tmp_path / "config", tmp_path / "staging"
    for d in (data, config, staging):
        d.mkdir()
    db = FilesDB(data / "files.sqlite")
    db.migrate()  # real schema: WAL, FTS5 file_fts
    pw = tmp_path / "pass"
    pw.write_bytes(b"unit-test-passphrase-42")
    pw.chmod(0o600)
    try:
        r = subprocess.run(
            [
                PY,
                str(BACKUP / "harbor-backup"),
                "--data-dir",
                str(data),
                "--config-dir",
                str(config),
                "--staging",
                str(staging),
                "--passphrase-file",
                str(pw),
                "--now",
                "20261028-0315",
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
    finally:
        db.close()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "files.sqlite (integrity ok)" in r.stdout + r.stderr
    out = tmp_path / "restored"
    rr = subprocess.run(
        [
            PY,
            str(BACKUP / "harbor-restore"),
            str(staging / "agent-harbor-20261028-0315.tgz.enc"),
            "--passphrase-file",
            str(pw),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert rr.returncode == 0 and "RESULT: PASS" in rr.stdout, rr.stdout + rr.stderr
    assert "file_fts" in rr.stdout and next(out.rglob("files.sqlite")).exists()


def test_running_backup_refuses_before_files_is_stopped(tmp_path):
    log = tmp_path / "lc.log"
    busy = tmp_path / "busy"
    busy.write_text(
        f'#!/bin/zsh\nprint -r -- "$*" >> {log}\n'
        '[[ $1 == print ]] && { print "\\tstate = running"; exit 0; }\nexit 0\n'
    )
    busy.chmod(0o755)
    r = lib("stop_for_swap", {"AH_LAUNCHCTL": str(busy)})
    assert r.returncode == 1 and "a backup is running now" in r.stdout
    assert "bootout" not in log.read_text()  # nothing (files, transcribe) stopped first


# ---- fix h (2026-10-27): caller tokens fall back to secrets.env ----------------------------------
# (fake token values only: hex-looking strings built at runtime, never real secrets)

P_TOK, A_TOK, K_TOK = "a1" * 32, "b2" * 32, "c3" * 32


def _secrets(path: Path, text: str, mode: int = 0o600) -> Path:
    path.write_text(text)
    path.chmod(mode)
    return path


def test_files_token_fallback_to_secrets_env(tmp_path):
    """Keychain item missing (or timed out: keychain_token returns None) -> the secrets.env key."""
    from agent_harbor.files import callers

    sec = _secrets(
        tmp_path / "secrets.env",
        f"# comment\nTELEGRAM_BOT_TOKEN=x\nHARBOR_FILES_TOKEN={P_TOK}\n"
        f"export HARBOR_FILES_TOKEN_AGENTS='{A_TOK}'\n",
    )
    asked: list[str] = []

    def no_keychain(item):  # what keychain_token answers on a missing item or a timeout
        asked.append(item)
        return None

    src = callers.keychain_then_secrets(sec, keychain=no_keychain)
    assert src("harbor-files-token-pilot") == P_TOK
    assert src("harbor-files-token-agents") == A_TOK  # quotes and `export` handled
    assert src("tok-other") is None  # only the two known items have a fallback
    assert asked == ["harbor-files-token-pilot", "harbor-files-token-agents", "tok-other"]


def test_files_token_keychain_preferred_when_present(tmp_path):
    from agent_harbor.files import callers

    sec = _secrets(tmp_path / "secrets.env", f"HARBOR_FILES_TOKEN={P_TOK}\n")
    src = callers.keychain_then_secrets(sec, keychain=lambda item: K_TOK)
    assert src("harbor-files-token-pilot") == K_TOK
    # a too-short Keychain value is not trusted: the fallback is used
    src = callers.keychain_then_secrets(sec, keychain=lambda item: "short")
    assert src("harbor-files-token-pilot") == P_TOK


def test_files_token_fallback_refreshes_on_change_and_missing_key_refused(tmp_path):
    from agent_harbor.files import callers
    from agent_harbor.files.store import FilesDB

    sec = _secrets(tmp_path / "secrets.env", "TELEGRAM_BOT_TOKEN=x\n")
    db = FilesDB(tmp_path / "files.sqlite")
    db.migrate()
    callers.register(db, "pilot", "harbor-files-token-pilot", ["personal"], "personal")
    callers.register(db, "agents", "harbor-files-token-agents", ["personal"], "personal")
    reg = callers.TokenRegistry(db, callers.keychain_then_secrets(sec, keychain=lambda item: None))
    try:
        assert reg.identify(P_TOK) is None and reg.identify(A_TOK) is None  # key missing: refused
        # the installer's atomic replace (mktemp + mv): new inode/mtime/size, read without a restart
        tmp = _secrets(tmp_path / ".secrets.new", f"TELEGRAM_BOT_TOKEN=x\nHARBOR_FILES_TOKEN={P_TOK}\n")
        os.replace(tmp, sec)
        assert reg.identify(P_TOK).name == "pilot"
        assert reg.identify(A_TOK) is None  # agents key still missing: still refused
        with sec.open("a") as f:  # in-place append: mtime/size change
            f.write(f"HARBOR_FILES_TOKEN_AGENTS={A_TOK}\n")
        assert reg.identify(A_TOK).name == "agents"
    finally:
        db.close()


def test_files_token_fallback_refuses_unsafe_file(tmp_path, caplog):
    from agent_harbor.files import callers

    sec = _secrets(tmp_path / "secrets.env", f"HARBOR_FILES_TOKEN={P_TOK}\n", mode=0o640)
    src = callers.keychain_then_secrets(sec, keychain=lambda item: None)
    assert src("harbor-files-token-pilot") is None  # group-readable: ignored (fail closed)
    link = tmp_path / "link.env"
    sec.chmod(0o600)
    link.symlink_to(sec)
    assert callers.keychain_then_secrets(link, keychain=lambda item: None)("harbor-files-token-pilot") is None
    gone = callers.keychain_then_secrets(tmp_path / "none", keychain=lambda i: None)
    assert gone("harbor-files-token-pilot") is None
    assert src("harbor-files-token-pilot") == P_TOK  # fixed mode: used again
    assert P_TOK not in caplog.text  # the value is never logged
