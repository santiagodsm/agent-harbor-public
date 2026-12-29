#!/bin/zsh
# install-mini.sh: install Agent Harbor on the Mac mini AS miniowner, without root (WP1,
# 2026-10-26). App, venv, data and config live on the internal disk under ~/agent-harbor; jobs
# are LaunchAgents in gui/<uid> (never LaunchDaemons). Idempotent.
#
# Usage (normally through the one-liner in the design notes marked install-oneliner):
#   zsh install-mini.sh <40-hex sha on main> [--agents coordinator,worker,tcc-watch,backup]
#                       [--run-backup] [--no-launchd]
#   zsh install-mini.sh --rollback      # boot out every Agent Harbor LaunchAgent; files are kept
#
#   --agents      which LaunchAgents to (re)load, in this order (default: the four core ones,
#                 coordinator,worker,tcc-watch,backup). The staged deploy loads them one at a time
#                 with a watch period in between. Opt-in services (W11, 2026-10-27) are loaded ONLY
#                 when named here: `files` (com.agentharbor.files, harbor-files on 127.0.0.1:8745)
#                 and `transcribe` (com.agentharbor.transcribe, transcribe-svc on 127.0.0.1:8746).
#                 A requested label whose plist is not in the tree is a FAIL before anything is
#                 stopped; an unrequested one is never touched (unless it is already loaded: then
#                 it is stopped for the swap and restarted on the new code like any other job).
#                 `files` also gets, before its load: files.sqlite migrate, the tokens of its two
#                 callers `pilot` (the coordinator) and `agents` (the `files` catalog tool), each in
#                 secrets.env + a login Keychain copy (no prompt), register-caller for both, `check`.
#                 `transcribe` gets its own venv (~/agent-harbor/venv-transcribe, built in step f)
#                 and `check` before its load.
#                 `chat` (task 0130, 2026-11-15): Shelly's chat lane, com.agentharbor.chat
#                 (`agent_harbor.cli worker --lane chat`, agent mini-chat). Its coordinator token
#                 COORDINATOR_API_TOKEN_MINI_CHAT is generated in secrets.env (step g, like the other
#                 worker tokens) and copied to the login Keychain item agent-harbor-chat-token (no
#                 prompt; if the copy fails the lane reads secrets.env). Load it after the coordinator
#                 in the same run (the coordinator reads worker tokens at start). Health: the job runs
#                 and agent mini-chat heartbeats within 30 s.
#   --fetch-transcribe-model  only with `transcribe` in --agents: download its model once (about
#                 1.6 GB, internal disk, needs 22 GB free) before the load. Never done implicitly.
#   --run-backup  after loading com.agentharbor.backup, run it once now and wait for the result.
#   --no-launchd  install files only. First install only: refused while any Agent Harbor job is
#                 loaded (it would replace their code and venv under them). Upgrade a live system
#                 with a full install (default --agents), the design notes.
#   --launchd-only  skip steps b-j: (re)load the given agents from the app already installed at
#                 exactly <sha> (staged deploy: no reinstall under a running coordinator).
#   --enable-dev  turn coding on for Shelly (HARBOR_DEV_ENABLED / HARBOR_REVIEW_ENABLED = 1 in the
#                 installed worker plist; remembered in config/coding-enabled for later installs).
#                 REFUSED while `sudo -n -u harbor true` works for this user: the temporary
#                 sudoers rule must be removed first (deploy ordering, the design notes).
#                 With --accept-harbor-sudo as well, it succeeds
#                 while the rule is there, with a WARNING; the acceptance is remembered in
#                 config/coding-accept-harbor-sudo and written as HARBOR_ACCEPT_HARBOR_SUDO=1 into
#                 the worker plist (the worker's coding gate reads it). It is dropped by itself on the
#                 first install that finds the rule gone, so a rule that comes back is refused again.
#   --accept-harbor-sudo  only with --enable-dev: accept the temporary sudoers rule (see above).
#   --disable-dev turn coding off again (removes both config files; plist values "0").
#                 Without either flag the remembered choice applies; the repo plist ships with "0".
#
# Trust model (honest): the code comes only from the authoritative bare repo (fetched through
# the Git gateway with the mini worker's key), at exactly <sha>, which must be on main; objects
# are fsck'd, the tree may hold no symlinks, and `git archive` of that commit is the only source.
# This stops installing unreviewed code by accident. It is NOT a barrier against miniowner's
# own processes: everything here runs as miniowner, the same account in which workers run
# Claude Code with full access, so any of them could change the installed app afterwards.
#
# Steps (PASS/FAIL each, stops at the first FAIL, never prints a secret):
#   a preflight   user, GUI session, granted Python, Claude, uv, app root on the internal disk
#   b layout      ~/agent-harbor/{app,venv,data,config,logs,run,state,tmp,bin,backups/outbox,.cache/uv}
#   c source      verified tree of <sha>
#   d adopt       first install only: agent.sqlite (sqlite .backup) and secrets.env from
#                 ~/agent-harbor-migrated (the copy of /Users/harbor; it stays as rollback)
#   e app + bin   app replaced atomically; helper programs into bin/
#   f venv        on the Full Disk Access Python; bin/python must resolve to exactly that binary;
#                 locked dependencies WITH the `browser` extra (playwright, task 0107: the mini only;
#                 Inky's venv on the MacBook is built without extras and never gets it)
#   f-browser     Chromium for that Playwright under ~/agent-harbor/browsers (download only, never run;
#                 a failure is a WARNING: the browser then answers "not now" and browser_probe fails)
#   g secrets     secrets.env 0600, required keys; missing worker tokens generated
#                 with files in --agents: both harbor-files caller tokens (+ Keychain copies) here,
#                 before any job loads (the coordinator reads HARBOR_FILES_TOKEN only at start)
#   h keys        coordinator-merge key + localhost known_hosts; MacBook backup-pull forced command
#   i claude      env.DISABLE_AUTOUPDATER=1 merged into ~/.claude/settings.json (backup first)
#   j check       check-config: secrets present, database migrated
#   j-browser     read-only browser health lines (python -m agent_harbor.browser check: Chromium under
#                 the app dir, profiles internal, the 6.1 port check, serve entry, no stale host)
#   k launchd     plists into ~/Library/LaunchAgents; bootout, WAIT until gone, bootstrap
#   l health      per agent
#
# selfheal (task 0026, 2026-10-27): before any job is stopped, the affected harbor_* services get a
# selfheal maintenance window (ops/harbor-maintenance, AH_MAINT_MINUTES, default 30) so selfheal does
# not restart or re-load them mid-install; it is ended after the health checks pass and left to
# expire on a FAIL (selfheal then resumes by itself). Every job stopped in step e0 is loaded again
# when the installer exits, on every path (EXIT trap restore_stopped), selected or not.
# Review fixes (2026-10-27): after starting the window the installer waits (AH_SELFHEAL_WAIT s,
# default 1500, polling every AH_SELFHEAL_POLL s) until ~/selfheal/.lock holds no live pid: a run
# already past its harbor checks (e.g. a repair Claude) does not see the window. On timeout it
# refuses and clears the window (nothing was stopped). The window is sized MAINT_MIN, or
# MAINT_MIN + AH_BACKUP_WAIT/60 with --run-backup (capped at 120), and renewed after the wait,
# before each step k and before the backup wait. Only the flags this run created are removed.
set -u
setopt NO_NOMATCH PIPE_FAIL
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
umask 077

HOME_DIR=${AH_HOME:-$HOME}
APP=${AH_APP:-$HOME_DIR/agent-harbor}
MIGRATED=${AH_MIGRATED:-$HOME_DIR/agent-harbor-migrated/agent-system}
PY=${AH_PY:-$HOME_DIR/.local/share/uv/python/cpython-3.12.12-macos-aarch64-none/bin/python3.12}
CLAUDE=${AH_CLAUDE:-$HOME_DIR/.local/bin/claude}
UV=${AH_UV:-/opt/homebrew/bin/uv}
LAUNCHCTL=${AH_LAUNCHCTL:-/bin/launchctl}
LA_DIR=${AH_LAUNCH_AGENTS:-$HOME_DIR/Library/LaunchAgents}
CLAUDE_SETTINGS=${AH_CLAUDE_SETTINGS:-$HOME_DIR/.claude/settings.json}
AUTH_KEYS=${AH_AUTHORIZED_KEYS:-$HOME_DIR/.ssh/authorized_keys}
HOST_KEYS_DIR=${AH_HOST_KEYS_DIR:-/etc/ssh}
WORKER_KEY=${AH_WORKER_KEY:-$HOME_DIR/.ssh/agent-harbor-worker}
SOURCE=${AH_SOURCE:-harbor@127.0.0.1:agent-harbor}
SUDO=${AH_SUDO:-/usr/bin/sudo}
PLUTIL=${AH_PLUTIL:-/usr/bin/plutil}
UPLOAD_PACK=${AH_UPLOAD_PACK:-}
EXPECT_USER=${AH_EXPECT_USER:-$(id -un)}
SETTINGS_FILE=${HARBOR_CONFIG:-$HOME_DIR/agent-harbor/config/harbor.toml}
UID_N=$(id -u)
DOMAIN=gui/$UID_N
PORT=8740
LABELS=(coordinator worker chat tcc-watch backup files transcribe)   # deploy order (every label we know)
CORE_LABELS=(coordinator worker tcc-watch backup)                # the default --agents; files and
                                                                 # transcribe load only when named (W11)
FILES_PORT=8745                          # harbor-files API (launchd/mini/com.agentharbor.files.plist)
TRANSCRIBE_PORT=8746                     # transcribe-svc API (W12's com.agentharbor.transcribe.plist)
SVC_WAIT=${AH_SVC_WAIT:-30}              # l-files / l-transcribe: seconds for /v1/health to answer
[[ $SVC_WAIT == <-> ]] || SVC_WAIT=30
CURL=${AH_CURL:-/usr/bin/curl}
SECURITY=${AH_SECURITY:-/usr/bin/security}
OPENSSL=${AH_OPENSSL:-/usr/bin/openssl}
# harbor-files' callers (W11 + W10, settled in task 0050): `pilot` = the coordinator (reads its
# token from secrets.env HARBOR_FILES_TOKEN), `agents` = the `files` catalog tool (its token is
# staged from the Keychain item harbor-files-token-agents, tools/files/manifest.json). For each:
# source of truth in secrets.env, copy in the login Keychain (harbor-files reads only the Keychain).
FILES_CALLERS=(pilot agents)
typeset -A FILES_TOKEN_KEYS=(pilot HARBOR_FILES_TOKEN agents HARBOR_FILES_TOKEN_AGENTS)
typeset -A FILES_TOKEN_ITEMS=(pilot harbor-files-token-pilot agents harbor-files-token-agents)
FILES_CALLER_SCOPES='personal,project:*'
FILES_CALLER_DEFAULT=personal
TRANSCRIBE_MIN_FREE_GB=${AH_TRANSCRIBE_MIN_FREE_GB:-22}   # fetch-model: 1.6 GB + the 20 GB floor
BOOTOUT_WAIT=${AH_BOOTOUT_WAIT:-30}
MAINT_MIN=${AH_MAINT_MINUTES:-30}
[[ $MAINT_MIN == <-> ]] && (( MAINT_MIN >= 1 )) || MAINT_MIN=30
WIN_MIN=$MAINT_MIN                       # window length actually used (main: + backup wait)
BACKUP_WAIT=${AH_BACKUP_WAIT:-900}
[[ $BACKUP_WAIT == <-> ]] || BACKUP_WAIT=900
SELFHEAL_DIR=${AH_SELFHEAL_DIR:-$HOME_DIR/selfheal}
SELFHEAL_WAIT=${AH_SELFHEAL_WAIT:-1500}  # max seconds to wait for a running selfheal
SELFHEAL_POLL=${AH_SELFHEAL_POLL:-10}
TCC_WAIT=${AH_TCC_WAIT:-120}            # l-tcc-watch: max seconds for the first run (it takes ~80 s)
# task 0107 (B1): Chromium for the browser tool (the design notes, 13 step 6)
BROWSER=${AH_BROWSER:-1}                 # 0 = skip the Chromium download (the extra is still locked in)
BROWSER_MIN_FREE_GB=${AH_BROWSER_MIN_FREE_GB:-21}   # about 0.4 GB download + the 20 GB disk floor
[[ $BROWSER_MIN_FREE_GB == <-> ]] || BROWSER_MIN_FREE_GB=21
BROWSER_TIMEOUT=${AH_BROWSER_TIMEOUT:-900}          # hard limit for `playwright install chromium`
[[ $BROWSER_TIMEOUT == <-> ]] || BROWSER_TIMEOUT=900
DF=${AH_DF:-/bin/df}
[[ $TCC_WAIT == <-> ]] || TCC_WAIT=120
CHANGED=0                                # 1 once app files or a job were touched (step e / k)
STEP=start
WORK=""

pass(){ print -r -- "PASS  [$STEP] $1"; }
info(){ print -r -- "      $1"; }
fail(){ print -r -- "FAIL  [$STEP] $1"; print -r -- ""; print -r -- "SUMMARY: stopped at step $STEP. Nothing after it was done."; exit 1; }
indent(){ sed 's/^/      /'; }

# ---- launchd helpers (the old installer's bootout race: error 5 on bootstrap) -------------------
# loaded <label>: 0 if the job is known to launchd in our gui domain.
loaded(){ $LAUNCHCTL print "$DOMAIN/$1" >/dev/null 2>&1; }

# wait_gone <label> [seconds]: `launchctl bootout` returns before the job is really gone; a
# bootstrap in that window fails with "Bootstrap failed: 5: Input/output error". Poll until
# `launchctl print` fails, at most <seconds>.
wait_gone(){
  local label=$1 secs=${2:-$BOOTOUT_WAIT} n=0
  while loaded $label; do
    (( n >= secs * 5 )) && return 1
    sleep 0.2
    (( n++ ))
  done
  return 0
}

# relaunch <label> <plist>: bootout if loaded, wait until gone, bootstrap (retried on the race).
relaunch(){
  local label=$1 plist=$2 i out
  if loaded $label; then
    $LAUNCHCTL bootout "$DOMAIN/$label" >/dev/null 2>&1
    wait_gone $label || { print -r -- "$label still loaded ${BOOTOUT_WAIT} s after bootout"; return 1; }
  fi
  for i in 1 2 3; do
    out=$($LAUNCHCTL bootstrap $DOMAIN "$plist" 2>&1) && return 0
    print -r -- "bootstrap $label attempt $i: $out"
    wait_gone $label 10
    sleep 1
  done
  return 1
}

# job_field <launchctl print output> <field>
job_field(){ print -r -- "$1" | /usr/bin/awk -v k="$2" -F' = ' '{sub(/^[ \t]+/, "", $1)} $1 == k {print $2; exit}'; }

# stop_for_swap: review fix 5. Every Agent Harbor job runs on $APP/venv (and coordinator/worker
# import from it), so before step e replaces app/ and step f reinstalls the venv, boot out every
# loaded job (reverse deploy order) and wait until each is really gone. The stopped labels are
# left in the global STOPPED array (call it directly, never in $(...)): step k bootstraps the
# selected ones from the new plists and re-bootstraps the others from their current plists.
# Refuses while a backup is running (its archive would be cut short): re-run afterwards.
typeset -ga STOPPED
stop_for_swap(){
  local l label job
  STOPPED=()
  # a running backup refuses the swap BEFORE anything is stopped (W11: files/transcribe come after
  # backup in LABELS, so the reverse loop would otherwise stop them first)
  if loaded com.agentharbor.backup; then
    job=$($LAUNCHCTL print $DOMAIN/com.agentharbor.backup 2>/dev/null)
    if [[ $(job_field "$job" state) == running ]]; then
      info "a backup is running now; re-run the install when it has finished"; return 1
    fi
  fi
  for l in ${(Oa)LABELS}; do
    label=com.agentharbor.$l
    loaded $label || continue
    STOPPED+=($l)   # recorded BEFORE the bootout: restore_stopped must know even if we die right here
    $LAUNCHCTL bootout "$DOMAIN/$label" >/dev/null 2>&1
    wait_gone $label || { info "$label still loaded ${BOOTOUT_WAIT} s after bootout"; return 1; }
    info "$label booted out before the swap"
  done
  return 0
}

# restore_stopped: EXIT trap (task 0026; incident 2026-10-27: a partial install left jobs booted
# out). Every job stop_for_swap booted out must be loaded again when the installer ends, on every
# path (FAIL, Ctrl-C, success), selected or not. A job still out is bootstrapped from the plist now
# in ~/Library/LaunchAgents (the new one if step k already wrote it, else its current one). On a
# FAIL after the swap the code may be half new; a crash-looping job is visible to selfheal once the
# maintenance window expires, an unloaded one is not.
restore_stopped(){
  local l label out
  for l in $STOPPED; do
    label=com.agentharbor.$l
    loaded $label && continue
    out="$LA_DIR/$label.plist missing or a symlink"
    if [[ -f $LA_DIR/$label.plist && ! -L $LA_DIR/$label.plist ]] && out=$(relaunch $label $LA_DIR/$label.plist); then
      print -r -- "      RESTORED $label (stopped for the swap, loaded again on exit)"
    else
      print -r -- "      WARNING $label was stopped for the swap and could NOT be loaded again: $out"
    fi
  done
  return 0
}

# ---- selfheal maintenance window (task 0026) ------------------------------------------------------
typeset -ga MAINT_ON   # selfheal services whose window this run started and has not ended yet
# maint_names <label...>: selfheal's service names for these launchd labels
maint_names(){
  local l
  for l in "$@"; do
    case $l in
      coordinator) print harbor_coordinator ;; worker) print harbor_worker ;;
      tcc-watch) print harbor_tcc ;; backup) print harbor_backup ;;
      files) print harbor_files ;; transcribe) print harbor_transcribe ;;
      chat) print harbor_chat ;;   # task 0130
    esac
  done
}
typeset -ga MAINT_ALL  # every service this run keeps in a window (renewals cover them all)
MAINT_HELPER="" MAINT_REASON=""
# maint_start <helper> <reason> <label...>: window of WIN_MIN minutes for those services (call
# directly, never in $(...): it sets MAINT_ALL/MAINT_ON). Returns 1 if the flags could not be written.
maint_start(){
  local helper=$1 reason=$2; shift 2
  local -a names=($(maint_names "$@"))
  (( $#names )) || return 0
  MAINT_HELPER=$helper MAINT_REASON=$reason
  MAINT_ALL=($names)
  maint_write $names
}
# maint_write <service...>: run the helper's start (it never shortens a later window). Only the
# services it reports as "created" (no fresh flag before) go into MAINT_ON, the set maint_stop
# removes: a window someone else opened (the owner by hand, another deploy) is left alone.
maint_write(){
  local out rc line
  out=$(HARBOR_MAINT_DIR=$APP/run/maintenance /bin/zsh $MAINT_HELPER start ${(j:,:)@} $WIN_MIN "$MAINT_REASON" 2>&1)
  rc=$?
  [[ -n $out ]] && print -r -- "$out" | indent
  for line in ${(f)out}; do
    [[ $line == harbor_*': created, '* ]] && MAINT_ON=(${MAINT_ON:#${line%%:*}} ${line%%:*})
  done
  return $rc
}
# maint_renew: push the window out again (after the selfheal wait, before each step k and before
# the backup wait) so a slow install never outlives it. A failure only warns.
maint_renew(){
  (( $#MAINT_ALL )) || return 0
  maint_write $MAINT_ALL >/dev/null || info "WARNING could not renew the selfheal maintenance window"
}
# maint_stop [helper]: end the windows this run created (call directly).
maint_stop(){
  local helper=${1:-$MAINT_HELPER}
  (( $#MAINT_ON )) || return 0
  HARBOR_MAINT_DIR=$APP/run/maintenance /bin/zsh $helper stop ${(j:,:)MAINT_ON} | indent
  (( ${pipestatus[1]} == 0 )) || return 1
  MAINT_ON=()
}

# selfheal_pid: prints the pid of a live selfheal run (~/selfheal/.lock/pid), else returns 1.
# Same test selfheal itself uses for a stale lock (kill -0 on the recorded pid).
selfheal_pid(){
  local p
  [[ -d $SELFHEAL_DIR/.lock ]] || return 1
  p=$(cat $SELFHEAL_DIR/.lock/pid 2>/dev/null) || return 1
  [[ $p == <-> ]] && kill -0 $p 2>/dev/null || return 1
  print -r -- $p
}
# wait_selfheal: call AFTER maint_start. A selfheal run that already passed its harbor checks (or
# is inside its repair Claude, up to 20 min) does not see the new window (incident 2026-10-27), so
# wait until no run holds the lock. 1 on timeout (SELFHEAL_WAIT s).
wait_selfheal(){
  local pid t0=$(date +%s) n=0 el
  pid=$(selfheal_pid) || return 0
  info "a selfheal run (pid $pid) is in progress and may not see the window: waiting for it to end (at most $(( SELFHEAL_WAIT / 60 )) min)"
  while pid=$(selfheal_pid); do
    el=$(( $(date +%s) - t0 ))
    (( el >= SELFHEAL_WAIT )) && return 1
    (( ++n % 6 == 0 )) && info "still waiting for selfheal (pid $pid), ${el} s so far"
    sleep $SELFHEAL_POLL
  done
  info "selfheal run ended after $(( $(date +%s) - t0 )) s"
}
# maint_begin <helper> <reason> <label...>: window, then the selfheal wait, then a renewal. Fails
# the install (window cleared, nothing stopped) if either part fails.
maint_begin(){
  maint_start "$@" || fail "could not start the selfheal maintenance window (nothing was stopped)"
  info "selfheal maintenance window started for ${(j:,:)MAINT_ALL} ($WIN_MIN min)"
  if ! wait_selfheal; then
    maint_stop
    fail "selfheal still running (pid $(selfheal_pid)) after $(( SELFHEAL_WAIT / 60 )) min; nothing was stopped and the window was cleared. Re-run the install later"
  fi
  maint_renew
}

# on_exit: EXIT trap of a real run. A run that failed before touching anything (no file swapped,
# no job stopped) clears its window at once; after that the window is left to expire.
on_exit(){
  local rc=$?
  restore_stopped
  if (( rc != 0 && ! CHANGED && ! $#STOPPED && $#MAINT_ON )) && maint_stop; then
    print -r -- "      selfheal maintenance window cleared (the install stopped before any job or file was touched)"
  fi
  (( $#MAINT_ON )) && print -r -- "      selfheal maintenance window for ${(j:,:)MAINT_ON} left to expire (at most $WIN_MIN min): selfheal then watches them again"
  [[ -n $WORK && -d $WORK ]] && rm -rf -- "$WORK"
  return 0
}

rollback(){
  STEP=rollback
  local l
  for l in ${(Oa)LABELS}; do
    if loaded com.agentharbor.$l; then
      $LAUNCHCTL bootout "$DOMAIN/com.agentharbor.$l" >/dev/null 2>&1
      if wait_gone com.agentharbor.$l; then info "com.agentharbor.$l booted out"; else info "com.agentharbor.$l STILL LOADED"; fi
    else
      info "com.agentharbor.$l not loaded"
    fi
  done
  pass "every Agent Harbor LaunchAgent is out of $DOMAIN (plists and files kept; old harbor units stay disabled)"
}

# ---- verified source tree --------------------------------------------------------------------
# fetch_tree <source repo/url> <sha> <work dir> [upload-pack]: leaves the verified tree in <work>/tree.
fetch_tree(){
  local src=$1 sha=$2 work=$3 upack=${4:-} got links
  if [[ ! $sha =~ '^[0-9a-f]{40}$' ]]; then print -r -- "commit must be 40 lowercase hex chars, got '$sha'"; return 1; fi
  local -x GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0
  unset GIT_DIR GIT_WORK_TREE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES 2>/dev/null
  local -a up=()
  [[ -n $upack ]] && up=(--upload-pack="$upack")
  /usr/bin/git -c safe.directory="$src" clone --quiet --bare --no-local --no-hardlinks \
      -c transfer.fsckObjects=true "${up[@]}" -- "$src" "$work/repo.git" 2>&1 \
    || { print -r -- "git clone of $src failed"; return 1; }
  chmod 700 "$work/repo.git" || return 1
  local g=(/usr/bin/git --git-dir="$work/repo.git" -c core.attributesFile=/dev/null)
  got=$("${g[@]}" rev-parse --verify --quiet "$sha^{commit}") || got=""
  if [[ $got != "$sha" ]]; then print -r -- "commit $sha not found in $src"; return 1; fi
  if ! "${g[@]}" merge-base --is-ancestor "$sha" refs/heads/main 2>/dev/null; then
    print -r -- "commit $sha is not on main of $src (only reviewed, merged code is installed)"; return 1
  fi
  links=$("${g[@]}" ls-tree -r "$sha" | awk '$1 == "120000" {print $4}')
  if [[ -n $links ]]; then print -r -- "tree at $sha contains symlinks: ${links//$'\n'/ }"; return 1; fi
  mkdir -m 700 "$work/tree" || return 1
  "${g[@]}" archive --format=tar "$sha" | /usr/bin/tar -x -f - -C "$work/tree" \
    || { print -r -- "git archive | tar failed"; return 1; }
  chmod -R u+rwX,go-w "$work/tree" || return 1
  return 0
}

# ---- small checks -----------------------------------------------------------------------------
# internal_dir <path>: exists or can be created; not a symlink; not on /Volumes (external drive).
internal_dir(){
  local p=$1 real
  if [[ -L $p ]]; then print -r -- "$p is a symlink"; return 1; fi
  mkdir -p -m 700 -- "$p" || { print -r -- "cannot create $p"; return 1; }
  real=${p:A}
  if [[ $real == /Volumes/* ]]; then print -r -- "$p resolves to $real, on an external volume"; return 1; fi
  return 0
}

# write_known_hosts <file>: this host's own public keys for 127.0.0.1/localhost (authoritative:
# read locally from /etc/ssh, no network trust-on-first-use).
write_known_hosts(){
  local out=$1 f n=0 tmp
  tmp=$(mktemp "${out:h}/.known_hosts.XXXXXX") || return 1
  for f in $HOST_KEYS_DIR/ssh_host_*_key.pub(N); do
    print -r -- "127.0.0.1,localhost $(awk '{print $1" "$2}' "$f")" >> $tmp && (( n++ ))
  done
  (( n )) || { rm -f -- $tmp; print -r -- "no host keys in $HOST_KEYS_DIR"; return 1; }
  chmod 600 $tmp && mv -f -- $tmp "$out"
}

# ensure_forced_key <authorized_keys> <pubkey file> <command>: one line for that key, with
# `command="<command>",restrict`; any other line with the same key blob is replaced. The file
# is backed up first and rewritten atomically (0600).
ensure_forced_key(){
  local ak=$1 pub=$2 cmd=$3 typ blob line tmp
  typ=$(awk 'NR==1{print $1}' "$pub"); blob=$(awk 'NR==1{print $2}' "$pub")
  [[ $typ == ssh-* && -n $blob ]] || { print -r -- "$pub is not an ssh public key"; return 1; }
  line="command=\"$cmd\",restrict $typ $blob agent-harbor-backup-pull"
  mkdir -p -m 700 -- "${ak:h}" || return 1
  if [[ -f $ak ]] && grep -qxF -- "$line" "$ak"; then print -r -- "already present"; return 0; fi
  [[ -f $ak ]] && cp -p -- "$ak" "$ak.bak-agent-harbor-$(date +%Y%m%d-%H%M%S)"
  tmp=$(mktemp "${ak:h}/.authorized_keys.XXXXXX") || return 1
  { [[ -f $ak ]] && grep -vF -- " $blob" "$ak"; print -r -- "$line"; } > $tmp
  chmod 600 $tmp && mv -f -- $tmp "$ak" && print -r -- "added"
}

# merge_claude_settings <settings.json>: env.DISABLE_AUTOUPDATER="1", every other key kept.
# Backs the file up first; refuses (exit 1) to touch a file that is not a JSON object.
merge_claude_settings(){
  local f=$1
  mkdir -p -- "${f:h}" || return 1
  /usr/bin/python3 -I - "$f" <<'PYEOF'
import json, os, shutil, sys, time
path = sys.argv[1]
data = {}
if os.path.exists(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except ValueError as e:
        sys.exit("%s is not valid JSON (%s); not touched" % (path, e))
    if not isinstance(data, dict):
        sys.exit("%s is not a JSON object; not touched" % path)
env = data.get("env")
if env is not None and not isinstance(env, dict):
    sys.exit("%s: 'env' is not an object; not touched" % path)
if (env or {}).get("DISABLE_AUTOUPDATER") == "1":
    print("already set")
    sys.exit(0)
if os.path.exists(path):
    shutil.copy2(path, "%s.bak-agent-harbor-%s" % (path, time.strftime("%Y%m%d-%H%M%S")))
data.setdefault("env", {})["DISABLE_AUTOUPDATER"] = "1"
tmp = path + ".tmp-agent-harbor"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(data, fh, indent=2)
    fh.write("\n")
if os.path.exists(path):
    shutil.copymode(path, tmp)
os.replace(tmp, path)
print("set (backup kept)")
PYEOF
}

# adopt_db <src agent.sqlite> <dest agent.sqlite>: consistent copy (WAL included) + integrity.
adopt_db(){
  local src=$1 dst=$2 v
  /usr/bin/sqlite3 "$src" ".backup '$dst.adopt'" || { rm -f -- "$dst.adopt"; print -r -- "sqlite backup of $src failed"; return 1; }
  /usr/bin/sqlite3 "$dst.adopt" "PRAGMA journal_mode=WAL;" >/dev/null || return 1
  [[ $(/usr/bin/sqlite3 "$dst.adopt" "PRAGMA integrity_check;") == ok ]] || { print -r -- "integrity_check of the copy failed"; return 1; }
  v=$(/usr/bin/sqlite3 "$dst.adopt" "SELECT MAX(version) FROM schema_migration;" 2>/dev/null) || v="?"
  chmod 600 "$dst.adopt" && mv -f -- "$dst.adopt" "$dst" || return 1
  print -r -- "schema v$v"
}

# fix_venv_python <venv> <python>: point bin/python straight at <python> (uv links through the
# minor-version directory cpython-3.12-..., which would silently follow a future 3.12.x install
# that has NO Full Disk Access) and set pyvenv.cfg's home to match.
fix_venv_python(){
  local venv=$1 py=$2 cfg tmp
  ln -sfn -- "$py" "$venv/bin/python" || return 1
  cfg=$venv/pyvenv.cfg
  tmp=$(mktemp "$venv/.pyvenv.XXXXXX") || return 1
  awk -v h="${py:h}" '/^home = /{print "home = " h; next} {print}' "$cfg" > $tmp && mv -f -- $tmp "$cfg"
  local vp=$venv/bin/python
  [[ ${vp:A} == ${py:A} ]] || { print -r -- "$vp resolves to ${vp:A}, not $py"; return 1; }
}

# ---- coding switch (review 2026-10-27: deploy ordering) -------------------------------------------
# harbor_sudo_open: 0 when this user can `sudo -n -u harbor` (a temporary rule is there).
# Any process of miniowner, including a coding Claude session, could then act as harbor and
# bypass harbor-merge, so coding is never turned on while it works.
harbor_sudo_open(){ $SUDO -n -u harbor /usr/bin/true >/dev/null 2>&1; }
SUDO_RULE_MSG="sudo -n -u harbor still works for $EXPECT_USER (temporary sudoers rule). Remove it first: ssh -t mini 'sudo rm /etc/sudoers.d/agent-harbor-temp', check 'sudo -n -u harbor true' fails, then rerun with --enable-dev"

# enable_dev <marker> [<accept marker>]: remember "coding on". Refused while the harbor sudo rule
# is open, unless an accept marker path is given (--accept-harbor-sudo): then it succeeds with a WARNING and the acceptance is remembered next to the marker.
# With the rule gone an old acceptance is removed (not needed; never carried over to a new rule).
enable_dev(){
  local marker=$1 accept=${2:-}
  if harbor_sudo_open; then
    [[ -n $accept ]] || { print -r -- "$SUDO_RULE_MSG (or accept the risk with --accept-harbor-sudo)"; return 1; }
    print -r -- "accepted $(date -u '+%FT%TZ') by $(id -un)" > $accept.new \
      && chmod 600 $accept.new && mv -f -- $accept.new $accept || return 1
    print -r -- "WARNING coding ON with the temporary sudoers rule still there (accepted with --accept-harbor-sudo): a coding session can act as harbor and bypass harbor-merge. Remove it as soon as possible: ssh -t mini 'sudo rm /etc/sudoers.d/agent-harbor-temp'"
  elif [[ -n $accept ]]; then
    rm -f -- $accept
    print -r -- "sudo -n -u harbor refused: --accept-harbor-sudo not needed"
  fi
  print -r -- "enabled $(date -u '+%FT%TZ') by $(id -un)" > $marker.new && chmod 600 $marker.new && mv -f -- $marker.new $marker
}

# apply_coding <plist> <marker> [<accept marker>]: write the coding switch into an installed worker
# plist (HARBOR_DEV_ENABLED, HARBOR_REVIEW_ENABLED, HARBOR_ACCEPT_HARBOR_SUDO).
#   marker absent                         -> coding "0"
#   marker present, rule gone             -> coding "1", accept "0" (an old acceptance file is removed)
#   marker present, rule open, accepted   -> coding "1", accept "1", WARNING (the owner's approval)
#   marker present, rule open, no accept  -> coding "0" with a warning (the install itself goes on)
apply_coding(){
  local plist=$1 marker=$2 accept=${3:-} v=0 a=0 why="enable with --enable-dev" msg
  if [[ -f $marker ]]; then
    if harbor_sudo_open; then
      if [[ -n $accept && -f $accept ]]; then
        v=1 a=1
      else
        why="WARNING kept off: $SUDO_RULE_MSG"
      fi
    else
      v=1
      [[ -n $accept && -f $accept ]] && rm -f -- $accept
    fi
  fi
  $PLUTIL -replace EnvironmentVariables.HARBOR_DEV_ENABLED -string $v "$plist" \
    && $PLUTIL -replace EnvironmentVariables.HARBOR_REVIEW_ENABLED -string $v "$plist" \
    && $PLUTIL -replace EnvironmentVariables.HARBOR_ACCEPT_HARBOR_SUDO -string $a "$plist" || return 1
  if (( a )); then
    msg="WARNING coding ON (dev + review) WITH the temporary sudoers rule still there (accepted, $accept)"
  elif (( v )); then
    msg="coding ON (dev + review); sudo -n -u harbor refused"
  else
    msg="coding OFF (dev + review = 0; $why)"
  fi
  print -r -- "$msg"
}

# tcc_first_run <label>: health check of tcc-watch after its bootstrap (RunAtLoad). The first run
# takes about 80 s (deploy 2026-10-27: the old 40 s wait gave a false FAIL), so wait up to TCC_WAIT s
# (default 120) for it to end with exit 0. Still running at the deadline is a PASS ("running"):
# the job is loaded and has not failed; its result lands in logs/tcc-watch.log. FAIL only on a
# non-zero exit, or when the job never ran at all. Prints one line for pass/fail.
tcc_first_run(){
  local label=$1 job code state runs t0=$(date +%s)
  while :; do
    job=$($LAUNCHCTL print $DOMAIN/$label 2>/dev/null)
    code=$(job_field "$job" "last exit code") state=$(job_field "$job" state) runs=$(job_field "$job" runs)
    [[ $runs == <-> ]] || runs=0
    if (( runs >= 1 )) && [[ $state != running && -n $code && $code != *never* ]]; then
      if [[ $code == 0 || $code == "0: "* ]]; then
        print -r -- "tcc-watch ran: exit 0 ($(tail -1 $APP/logs/tcc-watch.log 2>/dev/null))"; return 0
      fi
      print -r -- "tcc-watch first run: last exit code $code"; return 1
    fi
    if (( $(date +%s) - t0 >= TCC_WAIT )); then
      if [[ $state == running ]]; then
        print -r -- "tcc-watch first run still running after $TCC_WAIT s (normal: it takes about 80 s); its result goes to $APP/logs/tcc-watch.log"; return 0
      fi
      print -r -- "tcc-watch did not run within $TCC_WAIT s (state ${state:-unknown}, runs $runs, last exit code ${code:-none})"; return 1
    fi
    sleep 1
  done
}

# ---- opt-in services: harbor-files and transcribe-svc (W11, 2026-10-27) ----------------------------
# window_labels <selected...>: the labels whose harbor_* service gets the maintenance window of a
# full install: the four core ones (always stopped and restarted), plus files/transcribe when they
# are selected or already loaded (a loaded one is stopped for the swap too). Never a window for a
# service that is neither there nor being installed.
window_labels(){
  local l
  local -a sel=("$@")
  for l in $LABELS; do
    if (( ${CORE_LABELS[(Ie)$l]} || ${sel[(Ie)$l]} )) || loaded com.agentharbor.$l; then print -r -- $l; fi
  done
}

# require_plists <tree> <label...>: every requested label must have its plist in the tree. Run
# before anything is stopped, so a missing one (e.g. transcribe before W12 is merged) is a clean
# FAIL that names the file. Labels that were not requested are never checked.
require_plists(){
  local tree=$1 l f; shift
  for l in "$@"; do
    f=$tree/launchd/mini/com.agentharbor.$l.plist
    [[ -f $f && ! -L $f ]] || { print -r -- "agent '$l' was requested but launchd/mini/com.agentharbor.$l.plist is not in the installed tree (missing or a symlink); nothing was stopped"; return 1; }
  done
  return 0
}

# kc <security args...>: /usr/bin/security under a 20 s hard limit (a Keychain that wanted to ask
# something must never hang the install; over ssh it fails instead of prompting).
kc(){ /usr/bin/perl -e 'alarm 20; exec @ARGV or exit 127' $SECURITY "$@"; }

# ensure_files_token <secrets.env> <key> <keychain item> [caller]: the token of one harbor-files
# caller (task 0050: `pilot` and `agents`). Decision (W11): the source of truth is <key> in secrets.env (0600, generated once: 64 hex chars from
# openssl, never rotated by an install, inside the encrypted nightly backup so a restore keeps it;
# the coordinator reads the pilot token from there). harbor-files reads tokens first from the login
# Keychain (files/callers.py: `security find-generic-password -s <item> -w`), so the installer keeps a
# copy there (preferred; since fix h it falls back to secrets.env when the copy is missing): generic password <item>, account = this user, ACL -T /usr/bin/security (the LaunchAgent
# reads it without a prompt). It is written with `security -i` (the token goes on stdin, never in
# argv), under a time limit, and read back to compare. The token is never printed.
# Prints one line. Returns 0 = both in place, 2 = secrets.env ok but the Keychain copy failed (the
# install goes on; a NOTE, since harbor-files falls back to the secrets.env key, fix h), 1 =
# secrets.env could not be read or written.
ensure_files_token(){
  local sec=$1 key=$2 item=$3 who=${4:-$3} tok tmp cur acct=$(id -un) how=kept
  [[ -f $sec && ! -L $sec ]] || { print -r -- "$sec missing or a symlink"; return 1; }
  tok=$(/usr/bin/awk -F= -v k="$key" '$1 == k {sub(/^[^=]*=/, ""); print; exit}' $sec)
  if [[ ! $tok =~ '^[0-9a-f]{64}$' ]]; then
    tok=$($OPENSSL rand -hex 32) && [[ $tok =~ '^[0-9a-f]{64}$' ]] || { print -r -- "openssl rand failed"; return 1; }
    tmp=$(mktemp "${sec:h}/.secrets.XXXXXX") || { print -r -- "mktemp next to $sec failed"; return 1; }
    { grep -v "^$key=" $sec || true; print -r -- "$key=$tok"; } > $tmp
    chmod 600 $tmp && mv -f -- $tmp $sec || { rm -f -- $tmp; print -r -- "writing $key to $sec failed"; return 1; }
    how=generated
  fi
  cur=$(kc find-generic-password -a $acct -s $item -w 2>/dev/null) || cur=""
  if [[ $cur == $tok ]]; then
    print -r -- "$key in secrets.env ($how); Keychain item $item matches (values not shown)"; return 0
  fi
  # token is hex only, so it needs no quoting inside the security -i command line
  print -r -- "add-generic-password -U -a $acct -s $item -l $item -T /usr/bin/security -w $tok" \
    | kc -i >/dev/null 2>&1
  cur=$(kc find-generic-password -a $acct -s $item -w 2>/dev/null) || cur=""
  if [[ $cur == $tok ]]; then
    print -r -- "$key in secrets.env ($how); Keychain item $item written (values not shown)"; return 0
  fi
  # fix h (2026-10-27): harbor-files falls back to this same secrets.env key when the Keychain item
  # is missing (files/callers.py keychain_then_secrets), so a missing copy is only a NOTE when the
  # file really holds the token now (re-read to be sure); otherwise the caller is refused: WARNING.
  if [[ $(/usr/bin/awk -F= -v k="$key" '$1 == k {sub(/^[^=]*=/, ""); print; exit}' $sec) == $tok ]]; then
    print -r -- "NOTE $key in secrets.env ($how); the login Keychain copy $item could not be written without a prompt (Keychain locked over ssh?). harbor-files reads the $who token from secrets.env instead (fallback); nothing to do. Optional Keychain copy, from a Terminal on the mini (Screen Sharing): zsh ~/agent-harbor/app/scripts/install-mini.sh <same sha> --agents files --launchd-only"
  else
    print -r -- "WARNING $key could not be confirmed in secrets.env and the login Keychain copy $item could not be written without a prompt (Keychain locked over ssh?). harbor-files runs; the $who caller is refused until one of them holds the token. Fix in a Terminal on the mini (Screen Sharing): zsh ~/agent-harbor/app/scripts/install-mini.sh <same sha> --agents files --launchd-only"
  fi
  return 2
}

# ensure_files_tokens <secrets.env>: both callers' tokens (review fix wave A, finding 1). Run in
# step g (and in --launchd-only before anything is stopped) whenever files is in --agents, so the
# coordinator, which reads HARBOR_FILES_TOKEN from secrets.env only when it starts, is loaded AFTER
# its token exists (step k loads the coordinator before files). Same rules as ensure_files_token
# (no prompt, 20 s limit, token on stdin only, never printed). Prints its lines. Returns 1 if
# secrets.env could not be read or written, 2 if a Keychain copy is missing (a NOTE: harbor-files
# reads secrets.env then), else 0.
ensure_files_tokens(){
  local sec=$1 who out rc worst=0
  for who in $FILES_CALLERS; do
    out=$(ensure_files_token $sec ${FILES_TOKEN_KEYS[$who]} ${FILES_TOKEN_ITEMS[$who]} $who); rc=$?
    print -r -- "$out"
    (( rc == 1 )) && return 1
    (( rc == 2 )) && worst=2
  done
  return $worst
}

# prep_files <app root> <venv python>: what harbor-files needs before its first load (and on every
# load: each step is idempotent). migrate files.sqlite, then for each caller (pilot, agents) its
# token and register-caller (scopes personal + project:*, default personal; an install resets them
# to these values), then `check` (database, callers, HomeData UUID guard, bounded: a missing or
# slow drive is a FAIL here, before the job is loaded). Prints its lines; 1 on a failure.
prep_files(){
  local app=$1 py=$2 out rc who
  out=$(HARBOR_HOME=$app $py -m agent_harbor.files migrate 2>&1) || { print -r -- "$out"; print -r -- "files migrate failed"; return 1; }
  print -r -- "$out"
  for who in $FILES_CALLERS; do
    out=$(ensure_files_token $app/config/secrets.env ${FILES_TOKEN_KEYS[$who]} ${FILES_TOKEN_ITEMS[$who]} $who); rc=$?
    print -r -- "$out"
    (( rc == 1 )) && return 1
    out=$(HARBOR_HOME=$app $py -m agent_harbor.files register-caller --name $who \
            --token-keychain ${FILES_TOKEN_ITEMS[$who]} --scopes $FILES_CALLER_SCOPES --default-scope $FILES_CALLER_DEFAULT 2>&1) \
      || { print -r -- "$out"; print -r -- "register-caller $who failed"; return 1; }
    print -r -- "$out"
  done
  out=$(HARBOR_HOME=$app $py -m agent_harbor.files check 2>&1) || { print -r -- "$out"; print -r -- "files check failed (lines above)"; return 1; }
  print -r -- "$out"
}

# build_transcribe_venv <app root> <granted python>: W12's own venv (the design notes, task
# 0050). The `transcribe` extra (mlx-whisper, mlx, torch, numba: about 1 GB) never goes into the main
# venv. Same rules as step f: built on exactly the granted Python (Full Disk Access) with
# fix_venv_python, locked dependencies only (uv export --frozen --extra transcribe, installed with
# --require-hashes), the app itself --no-deps, and the running interpreter must resolve to that exact
# binary. Uses UV_CACHE_DIR / UV_PYTHON_DOWNLOADS / UV_NO_CONFIG from the caller (step f). Prints
# one line; 1 on a failure.
build_transcribe_venv(){
  local app=$1 py=$2 venv=$1/venv-transcribe out
  local vpy=$venv/bin/python
  if [[ ! -x $vpy || ${vpy:A} != ${py:A} ]]; then
    rm -rf -- $venv
    out=$($UV venv --quiet --python $py $venv 2>&1) || { print -r -- "$out"; print -r -- "uv venv $venv failed"; return 1; }
  fi
  out=$(fix_venv_python $venv $py) || { print -r -- "$out"; return 1; }
  ( cd $app/app && $UV export --frozen --no-dev --no-emit-project --extra transcribe --quiet \
      -o $app/run/requirements-transcribe.txt ) || { print -r -- "uv export --extra transcribe failed"; return 1; }
  out=$($UV pip install --quiet --python $vpy --require-hashes -r $app/run/requirements-transcribe.txt 2>&1) \
    || { print -r -- "$out"; print -r -- "installing the transcribe dependencies failed"; return 1; }
  out=$($UV pip install --quiet --python $vpy --no-deps --reinstall $app/app 2>&1) \
    || { print -r -- "$out"; print -r -- "installing agent-harbor into $venv failed"; return 1; }
  out=$($vpy -c 'import os, sys; print(os.path.realpath(sys.executable))' 2>&1) \
    || { print -r -- "$out"; print -r -- "$vpy does not run"; return 1; }
  [[ $out == ${py:A} ]] || { print -r -- "$venv runs $out, not the granted $py"; return 1; }
  print -r -- "venv $venv (transcribe extra, locked, hashes checked); the interpreter is exactly $py"
}

# install_browser <app root> <venv python>: task 0107 B1 (the design notes, 13 step
# 6). The `browser` extra (playwright) is already in the main venv (step f exports --extra browser).
# Chromium for exactly that Playwright version goes under <app>/browsers (PLAYWRIGHT_BROWSERS_PATH),
# never ~/Library/Caches/ms-playwright; only the Chromium build (--no-shell: the host uses the new
# headless mode of the real browser). Download and unpack only: Chromium is NEVER run here (TCC rule:
# no Chromium over SSH; the first run is browser_probe inside the worker LaunchAgent). Bounded by
# BROWSER_TIMEOUT and refused below BROWSER_MIN_FREE_GB free. Prints its lines; 0 = installed,
# 2 = not installed (the caller makes it a WARNING; the install goes on).
install_browser(){
  local app=$1 vpy=$2 out free b=$1/browsers ver
  mkdir -p -m 700 -- $b || { print -r -- "cannot create $b"; return 2; }
  chmod 700 $b
  free=$($DF -g $app | awk 'NR==2 {print $4}')
  if [[ $free != <-> ]] || (( free < BROWSER_MIN_FREE_GB )); then
    print -r -- "internal disk free ${free:-?} GB, below $BROWSER_MIN_FREE_GB GB: Chromium not downloaded"; return 2
  fi
  ver=$($vpy -c 'from importlib.metadata import version; print(version("playwright"))' 2>/dev/null) \
    || { print -r -- "playwright is not in $vpy (browser extra missing)"; return 2; }
  out=$(PLAYWRIGHT_BROWSERS_PATH=$b /usr/bin/perl -e 'alarm shift; exec @ARGV or exit 127' $BROWSER_TIMEOUT \
          $vpy -m playwright install --no-shell chromium 2>&1) \
    || { print -r -- "${out[-1500,-1]}"; print -r -- "playwright install chromium failed or took over $BROWSER_TIMEOUT s"; return 2; }
  chmod -R go-rwx $b
  print -r -- "Chromium for playwright $ver under $b (downloaded only, not run)"
}

# browser_check <app root> <venv python>: the read-only health lines of the browser (OK/WARN/FAIL
# lines; python -m agent_harbor.browser check, bounded to 60 s). Never launches Chromium.
browser_check(){
  local app=$1 vpy=$2
  HARBOR_HOME=$app PLAYWRIGHT_BROWSERS_PATH=$app/browsers /usr/bin/perl -e 'alarm 60; exec @ARGV or exit 127' \
    $vpy -m agent_harbor.browser check 2>&1
}

# prep_transcribe <app root> <fetch 0|1>: before transcribe-svc's load. With fetch=1 (only from
# --fetch-transcribe-model) first download the model once (`fetch-model`, about 1.6 GB, internal
# disk; refused below TRANSCRIBE_MIN_FREE_GB free; one hour at most). Then `check` (mlx-whisper,
# ffmpeg, model, token, job table; never downloads). A missing model alone is a WARNING (exit 2):
# the service loads NOT READY (health answers, jobs refused with 503) and nothing calls it before
# W17. Any other FAIL line returns 1 (the job is not loaded).
prep_transcribe(){
  local app=$1 fetch=$2 vpy=$1/venv-transcribe/bin/python out rc kb
  [[ -x $vpy ]] || { print -r -- "$vpy missing: run a full install with transcribe in --agents first"; return 1; }
  if (( fetch )); then
    kb=$(/bin/df -k $app | /usr/bin/awk 'NR == 2 {print $4}')
    [[ $kb == <-> ]] && (( kb >= TRANSCRIBE_MIN_FREE_GB * 1024 * 1024 )) \
      || { print -r -- "only $(( ${kb:-0} / 1024 / 1024 )) GB free under $app; fetch-model needs $TRANSCRIBE_MIN_FREE_GB GB (the disk must stay over 20 GB)"; return 1; }
    out=$(HARBOR_HOME=$app /usr/bin/perl -e 'alarm 3600; exec @ARGV or exit 127' $vpy -m agent_harbor.transcribe fetch-model 2>&1) \
      || { print -r -- "$out"; print -r -- "fetch-model failed"; return 1; }
    print -r -- "$out"
  fi
  out=$(HARBOR_HOME=$app $vpy -m agent_harbor.transcribe check 2>&1); rc=$?
  print -r -- "$out"
  (( rc == 0 )) && return 0
  if print -r -- "$out" | grep '^FAIL' | grep -vq '^FAIL  model '; then
    print -r -- "transcribe check failed (lines above)"; return 1
  fi
  print -r -- "WARNING the transcription model is not downloaded: transcribe-svc loads NOT READY (health answers, jobs refused). Download it once with --fetch-transcribe-model"
  return 2
}

# svc_health <port> [seconds]: poll `curl -sf -m 10 http://127.0.0.1:<port>/v1/health` (selfheal's
# check_ for both services) until it answers, at most <seconds> (SVC_WAIT). Prints the answer (at
# most 300 chars; it carries no secret) or the reason.
svc_health(){
  local port=$1 secs=${2:-$SVC_WAIT} t0=$(date +%s) body
  while :; do
    if body=$($CURL -sf -m 10 http://127.0.0.1:$port/v1/health 2>/dev/null); then
      print -r -- "${body[1,300]}"; return 0
    fi
    (( $(date +%s) - t0 >= secs )) && { print -r -- "no answer on 127.0.0.1:$port/v1/health within $secs s"; return 1; }
    sleep 1
  done
}

# chat_health <label>: task 0130. The job runs and agent mini-chat heartbeated in the last 30 s
# (it registers at start and long-polls every <= 25 s). A lane that never heartbeats usually means
# the coordinator does not know its token yet: (re)load the coordinator in the same run.
CHAT_WAIT=${AH_CHAT_WAIT:-40}
[[ $CHAT_WAIT == <-> ]] || CHAT_WAIT=40
chat_health(){
  local label=$1 t0=$(date +%s) job age
  while :; do
    job=$($LAUNCHCTL print $DOMAIN/$label 2>/dev/null)
    if [[ $(job_field "$job" state) == running ]]; then
      age=$(/usr/bin/sqlite3 -readonly -cmd ".timeout 3000" $APP/data/agent.sqlite \
        "select cast((julianday('now') - julianday(last_heartbeat)) * 86400 as int) from agent where agent_id='mini-chat' and status='online'" 2>/dev/null)
      if [[ $age == <-> ]] && (( age < 30 )); then
        print -r -- "chat lane running (pid $(job_field "$job" pid)), agent mini-chat heartbeat ${age} s old"; return 0
      fi
    fi
    if (( $(date +%s) - t0 >= CHAT_WAIT )); then
      print -r -- "no fresh mini-chat heartbeat within $CHAT_WAIT s (state $(job_field "$job" state)); if the log says 401, the coordinator must be (re)loaded after the token was created (put coordinator before chat in --agents)"
      return 1
    fi
    sleep 2
  done
}

main(){
  local SHA="" AGENTS=${(j:,:)CORE_LABELS} RUN_BACKUP=0 NO_LAUNCHD=0 LAUNCHD_ONLY=0 DEV="" ACCEPT_SUDO=0 FETCH_MODEL=0
  while (( $# )); do
    case $1 in
      --rollback) rollback; return 0 ;;
      --agents) (( $# >= 2 )) || { print "--agents needs a value"; exit 1; }; AGENTS=$2; shift 2 ;;
      --run-backup) RUN_BACKUP=1; shift ;;
      --no-launchd) NO_LAUNCHD=1; shift ;;
      --launchd-only) LAUNCHD_ONLY=1; shift ;;
      --enable-dev) DEV=on; shift ;;
      --disable-dev) DEV=off; shift ;;
      --accept-harbor-sudo) ACCEPT_SUDO=1; shift ;;
      --fetch-transcribe-model) FETCH_MODEL=1; shift ;;
      *) SHA=$1; shift ;;
    esac
  done
  local -a SEL=(${(s:,:)AGENTS}) l
  if (( RUN_BACKUP )); then   # the window must outlast the backup wait (review fix 4)
    WIN_MIN=$(( MAINT_MIN + (BACKUP_WAIT + 59) / 60 ))
    (( WIN_MIN > 120 )) && WIN_MIN=120
  fi
  for l in $SEL; do (( ${LABELS[(Ie)$l]} )) || { print "unknown agent '$l' (allowed: ${(j:,:)LABELS})"; exit 1; }; done
  if (( FETCH_MODEL )) && (( ! ${SEL[(Ie)transcribe]} )); then
    print -r -- "--fetch-transcribe-model only goes with transcribe in --agents"; exit 1
  fi
  print "Agent Harbor mini install as $(id -un) ($(date '+%F %T')), commit ${SHA:-<missing>}, agents ${(j:,:)SEL}"

  # ---- a. preflight ----
  STEP=a-preflight
  [[ $SHA =~ '^[0-9a-f]{40}$' ]] || fail "usage: install-mini.sh <40-hex sha> [--agents ...] [--run-backup] | --rollback"
  [[ $EUID -ne 0 ]] || fail "do not run as root: everything installs as $EXPECT_USER"
  [[ $(id -un) == $EXPECT_USER ]] || fail "run as $EXPECT_USER (now $(id -un))"
  $LAUNCHCTL print $DOMAIN >/dev/null 2>&1 || fail "no GUI session for uid $UID_N ($DOMAIN): log $EXPECT_USER in on the mini first"
  [[ -x $PY && ! -L $PY ]] || fail "$PY (the Full Disk Access Python) missing or a symlink"
  "$PY" -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))' || fail "$PY is not Python 3.12"
  [[ -x $CLAUDE ]] || fail "$CLAUDE missing"
  info "claude -> ${CLAUDE:A} (needs Full Disk Access; auto-update is turned off in step i)"
  [[ -x $UV ]] || fail "$UV not found"
  [[ -x /usr/bin/openssl && -x /usr/bin/sqlite3 ]] || fail "/usr/bin/openssl or /usr/bin/sqlite3 missing"
  local out
  out=$(internal_dir $APP) || fail "$out"
  pass "user $(id -un), $DOMAIN present, Python 3.12 at $PY, app root $APP on the internal disk"
  local CODING=$APP/config/coding-enabled CODING_ACCEPT=$APP/config/coding-accept-harbor-sudo
  if (( ACCEPT_SUDO )) && [[ $DEV != on ]]; then
    STEP=a-coding
    fail "--accept-harbor-sudo only goes with --enable-dev"
  fi
  if [[ $DEV == on ]]; then
    STEP=a-coding
    out=$(internal_dir $APP/config) || fail "$out"
    local -a acc=()
    (( ACCEPT_SUDO )) && acc=($CODING_ACCEPT)
    out=$(enable_dev $CODING $acc) || fail "--enable-dev refused: $out"
    [[ -n $out ]] && info "$out"
    pass "coding will be ON for the worker (remembered in $CODING)"
  elif [[ $DEV == off ]]; then
    STEP=a-coding
    rm -f -- $CODING $CODING_ACCEPT
    pass "coding will be OFF for the worker"
  fi

  local TREE=$APP/app VENV=$APP/venv SEC=$APP/config/secrets.env
  if (( LAUNCHD_ONLY )); then
    STEP=a-installed
    [[ $(cat $APP/app/.installed-commit 2>/dev/null) == $SHA ]] || fail "$APP/app is not installed at $SHA; run without --launchd-only first"
    out=$(require_plists $TREE $SEL) || fail "$out"
    pass "files already installed at ${SHA[1,12]}: only (re)loading ${(j:,:)SEL}"
    if (( ${SEL[(Ie)files]} )); then
      # review fix wave A (finding 1): tokens before anything is stopped or loaded (step g is skipped here)
      STEP=a-files-tokens
      local tkrc=0
      out=$(ensure_files_tokens $SEC) || tkrc=$?
      print -r -- "$out" | indent
      (( tkrc == 1 )) && fail "harbor-files caller tokens could not be written to secrets.env (lines above)"
      pass "harbor-files caller tokens (${(j:, :)FILES_CALLERS}) in secrets.env before any job loads"
    fi
    if (( ${SEL[(Ie)chat]} )); then
      # task 0130: step g is skipped here; the token must already be in secrets.env (and known to
      # the running coordinator, which reads worker tokens at start)
      STEP=a-chat-token
      grep -q '^COORDINATOR_API_TOKEN_MINI_CHAT=.' $SEC || fail "COORDINATOR_API_TOKEN_MINI_CHAT missing from secrets.env: run a full install with chat in --agents first"
      pass "chat lane token present in secrets.env"
    fi
    # restarting the coordinator also disturbs the worker (heartbeats), so it gets a window too
    local -a MSEL=($SEL)
    (( ${SEL[(Ie)coordinator]} && ! ${SEL[(Ie)worker]} )) && MSEL+=(worker)
    STEP=a-maint
    maint_begin $TREE/ops/harbor-maintenance "install-mini ${SHA[1,12]} (launchd-only ${(j:,:)SEL})" $MSEL
    pass "selfheal maintenance window on for ${(j:,:)MAINT_ALL} ($WIN_MIN min); no selfheal run in progress"
  else

  # ---- b. layout ----
  STEP=b-layout
  local d
  for d in app data config logs run state tmp bin backups backups/outbox .cache .cache/uv; do
    out=$(internal_dir $APP/$d) || fail "$out"
  done
  chmod 700 $APP $APP/{data,config,logs,run,state,tmp,bin,backups,backups/outbox} || fail "chmod under $APP"
  pass "$APP/{app,data,config,logs,run,state,tmp,bin,backups/outbox,.cache/uv} (0700, internal disk)"

  # ---- c. verified tree ----
  STEP=c-source
  out=$(write_known_hosts $APP/config/known_hosts) || fail "known_hosts: $out"
  WORK=$(mktemp -d $APP/tmp/install.XXXXXX) || fail "mktemp failed"
  local -x GIT_SSH_COMMAND="/usr/bin/ssh -F /dev/null -i $WORKER_KEY -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$APP/config/known_hosts"
  out=$(fetch_tree "$SOURCE" $SHA $WORK "$UPLOAD_PACK") || fail "$out"
  TREE=$WORK/tree
  local f
  for f in pyproject.toml uv.lock src/agent_harbor/cli.py backup/harbor-backup-nightly ops/harbor-tcc-watch \
           ops/harbor-fda-run ops/harbor-maintenance gateway/harbor-backup-serve launchd/mini/com.agentharbor.coordinator.plist; do
    [[ -f $TREE/$f && ! -L $TREE/$f ]] || fail "verified tree lacks $f"
  done
  # The commit holds example values only; fill in this unpacked copy from config/harbor.toml.
  out=$(HARBOR_CONFIG=$SETTINGS_FILE PYTHONDONTWRITEBYTECODE=1 "$PY" $TREE/scripts/configure.py --in-place $TREE 2>&1) || fail "$out"
  info "$out"
  out=$(require_plists $TREE $SEL) || fail "$out"
  pass "commit $SHA verified (on main of $SOURCE, fsck'd, no symlinks)"

  # ---- d. adopt the migrated data (first install only) ----
  STEP=d-adopt
  if [[ -f $APP/data/agent.sqlite ]]; then
    info "data/agent.sqlite exists: kept"
  elif [[ -f $MIGRATED/data/agent.sqlite ]]; then
    out=$(adopt_db $MIGRATED/data/agent.sqlite $APP/data/agent.sqlite) || fail "adopting agent.sqlite: $out"
    info "agent.sqlite adopted from $MIGRATED ($out); the migrated copy is left in place"
  else
    info "no database yet (a new one is created in step j)"
  fi
  if [[ -f $APP/config/secrets.env ]]; then
    info "config/secrets.env exists: kept"
  elif [[ -f $MIGRATED/config/secrets.env ]]; then
    ( umask 077; cp -- $MIGRATED/config/secrets.env $APP/config/secrets.env.adopt ) \
      && chmod 600 $APP/config/secrets.env.adopt && mv -f -- $APP/config/secrets.env.adopt $APP/config/secrets.env \
      || fail "copying secrets.env failed"
    info "secrets.env adopted from $MIGRATED (0600, values not shown)"
  else
    fail "no $APP/config/secrets.env and nothing to adopt in $MIGRATED"
  fi
  pass "data and config in place"

  # ---- e0. stop the running jobs before their code and venv are replaced (upgrade) ----
  STEP=e0-stop
  if (( NO_LAUNCHD )); then
    for l in $LABELS; do
      loaded com.agentharbor.$l && fail "com.agentharbor.$l is loaded: --no-launchd (first install only) would replace its code under it. Upgrade with a full install: --agents ${(j:,:)CORE_LABELS} (the design notes)"
    done
    pass "no Agent Harbor job is loaded"
  else
    # selfheal must not restart or re-load what this install stops (incident 2026-10-27)
    maint_begin $TREE/ops/harbor-maintenance "install-mini ${SHA[1,12]}" $(window_labels $SEL)
    stop_for_swap || fail "could not stop the running jobs (lines above); stopped so far: ${(j:,:)STOPPED:-none}; fix and re-run the install"
    pass "Agent Harbor jobs stopped before the swap (${(j:,:)STOPPED:-none were loaded})"
  fi

  # ---- e. app + helper programs ----
  STEP=e-app
  CHANGED=1
  local new old
  new=$(mktemp -d $APP/.app.new.XXXXXX) || fail "mktemp"
  cp -R $TREE/. $new/ && chmod -R go-rwx $new || fail "staging app failed"
  if [[ -e $APP/app || -L $APP/app ]]; then
    old=$APP/.app.old.$$
    mv -- $APP/app $old && mv -- $new $APP/app && rm -rf -- $old || fail "replacing $APP/app failed"
  else
    mv -- $new $APP/app || fail "moving $APP/app failed"
  fi
  print -r -- $SHA > $APP/app/.installed-commit
  for f in backup/harbor-backup backup/harbor-backup-nightly backup/harbor-restore gateway/harbor-backup-serve \
           ops/harbor-tcc-watch ops/harbor-fda-run ops/harbor-watchdog ops/harbor-say; do
    rm -f -- $APP/bin/${f:t}; cp -- $TREE/$f $APP/bin/${f:t} && chmod 700 $APP/bin/${f:t} || fail "installing $f"
  done
  rm -f -- $APP/bin/harbor_backup_common.py
  cp -- $TREE/backup/harbor_backup_common.py $APP/bin/ && chmod 600 $APP/bin/harbor_backup_common.py || fail "installing harbor_backup_common.py"
  pass "$APP/app = tree of ${SHA[1,12]}; helper programs in $APP/bin"

  # ---- f. venv on the granted Python ----
  STEP=f-venv
  local VPY=$APP/venv/bin/python
  local -x UV_CACHE_DIR=$APP/.cache/uv UV_PYTHON_DOWNLOADS=never UV_NO_CONFIG=1
  if [[ ! -x $VPY || ${VPY:A} != ${PY:A} ]]; then
    rm -rf -- $VENV
    $UV venv --quiet --python $PY $VENV 2>&1 | indent || fail "uv venv failed"
  else
    info "venv already on $PY"
  fi
  out=$(fix_venv_python $VENV $PY) || fail "$out"
  # task 0130: the `chat` extra (WP6's anthropic SDK) once pyproject.toml defines it
  local -a extras=(--extra browser)
  grep -qE '^chat = \[' $APP/app/pyproject.toml && extras+=(--extra chat)
  ( cd $APP/app && $UV export --frozen --no-dev --no-emit-project $extras --quiet -o $APP/run/requirements.txt ) \
    || fail "uv export of the locked dependencies failed"
  $UV pip install --quiet --python $VENV/bin/python --require-hashes -r $APP/run/requirements.txt 2>&1 | indent \
    || fail "installing locked dependencies failed"
  $UV pip install --quiet --python $VENV/bin/python --no-deps --reinstall $APP/app 2>&1 | indent \
    || fail "installing agent-harbor failed"
  $VENV/bin/python -c 'import agent_harbor.cli' || fail "agent_harbor does not import in the venv"
  out=$($VENV/bin/python -c 'import os, sys; print(os.path.realpath(sys.executable))')
  [[ $out == ${PY:A} ]] || fail "the venv runs $out, not the granted $PY"
  pass "venv $VENV: agent-harbor ${SHA[1,12]}; the running interpreter is exactly $PY"
  # task 0107 (B1): Chromium under the app dir for the browser extra installed just above
  STEP=f-browser
  if [[ $BROWSER == 1 ]]; then
    local brc=0
    out=$(install_browser $APP $VENV/bin/python) || brc=$?
    if (( brc == 0 )); then pass "$out"; else print -r -- "$out" | indent; info "WARNING Chromium not installed (lines above): the browser answers 'not now' and browser_probe fails; the rest of the install goes on"; fi
  else
    info "AH_BROWSER=0: Chromium download skipped"
  fi
  # task 0050: transcribe-svc's own venv, built when transcribe is selected and refreshed on every
  # full install once it exists (it holds a copy of the app, which must match app/)
  if (( ${SEL[(Ie)transcribe]} )) || [[ -d $APP/venv-transcribe ]]; then
    STEP=f-venv-transcribe
    out=$(build_transcribe_venv $APP $PY) || { print -r -- "$out" | indent; fail "the transcribe venv could not be built (lines above)"; }
    pass "$out"
  fi

  # ---- g. secrets ----
  STEP=g-secrets
  local st k
  [[ -f $SEC && ! -L $SEC ]] || fail "$SEC missing or a symlink"
  st=$(/usr/bin/stat -f '%Su %Lp' -- $SEC)
  [[ $st == "$(id -un) 600" ]] || fail "secrets.env owner/mode is '$st', expected '$(id -un) 600'"
  for k in TELEGRAM_BOT_TOKEN BACKUP_PASSPHRASE; do
    grep -q "^$k=." $SEC || fail "$k missing from secrets.env"
  done
  for k in COORDINATOR_API_TOKEN_MINI_WORKER COORDINATOR_API_TOKEN_MACBOOK_WORKER COORDINATOR_API_TOKEN_MINI_CHAT; do
    if grep -q "^$k=." $SEC; then info "$k present (kept)"; continue; fi
    local tmp=$(mktemp "$APP/config/.secrets.XXXXXX")
    { grep -v "^$k=" $SEC || true; print -r -- "$k=$(/usr/bin/openssl rand -hex 32)"; } > $tmp
    chmod 600 $tmp && mv -f -- $tmp $SEC || fail "writing $k"
    info "$k generated (64 hex chars; store it in that worker's Keychain)"
  done
  pass "secrets.env 0600 with every required key (values not shown)"
  if (( ${SEL[(Ie)chat]} )); then
    # task 0130: the chat lane's token, Keychain copy of the secrets.env key (rc 2 = copy failed:
    # the lane falls back to secrets.env, worker/keychain.read_lane_token)
    STEP=g-chat-token
    local ctrc=0
    out=$(ensure_files_token $SEC COORDINATOR_API_TOKEN_MINI_CHAT agent-harbor-chat-token chat) || ctrc=$?
    print -r -- "$out" | indent
    (( ctrc == 1 )) && fail "the chat lane token could not be written to secrets.env (line above)"
    (( ctrc == 2 )) && info "NOTE the chat lane will read its token from secrets.env (no Keychain copy)"
    pass "chat lane token in secrets.env (and the Keychain when possible)"
  fi
  if (( ${SEL[(Ie)files]} )); then
    # before any job loads: the coordinator (loaded first in step k) reads HARBOR_FILES_TOKEN at start
    STEP=g-files-tokens
    local tkrc=0
    out=$(ensure_files_tokens $SEC) || tkrc=$?
    print -r -- "$out" | indent
    (( tkrc == 1 )) && fail "harbor-files caller tokens could not be written to secrets.env (lines above)"
    pass "harbor-files caller tokens (${(j:, :)FILES_CALLERS}) in secrets.env before any job loads"
  fi

  # ---- h. keys: merge door + MacBook backup pull ----
  STEP=h-keys
  if [[ ! -f $APP/config/coordinator-merge ]]; then
    /usr/bin/ssh-keygen -q -t ed25519 -N "" -C "coordinator-merge@agent-harbor" -f $APP/config/coordinator-merge \
      || fail "ssh-keygen failed"
    info "generated $APP/config/coordinator-merge (private key, 0600)"
  fi
  chmod 600 $APP/config/coordinator-merge
  info "harbor's authorized_keys needs (gateway step):"
  info "  command=\"/Users/harbor/bin/harbor-shell coordinator-merge\",restrict,from=\"127.0.0.1,::1\" $(awk '{print $1" "$2}' $APP/config/coordinator-merge.pub)"
  if [[ -f $APP/config/backup-pull.pub ]]; then
    out=$(ensure_forced_key $AUTH_KEYS $APP/config/backup-pull.pub "$APP/bin/harbor-backup-serve") || fail "authorized_keys: $out"
    info "MacBook backup-pull key in $AUTH_KEYS: $out (forced command harbor-backup-serve, outbox only)"
  else
    info "no $APP/config/backup-pull.pub: copy ~/.ssh/agent-harbor-backup.pub from the MacBook there and rerun"
  fi
  pass "coordinator-merge key ready; backup pull key handled"

  # ---- i. Claude Code auto-update off ----
  STEP=i-claude
  out=$(merge_claude_settings $CLAUDE_SETTINGS 2>&1) || fail "$CLAUDE_SETTINGS: $out"
  pass "env.DISABLE_AUTOUPDATER=1 in $CLAUDE_SETTINGS: $out"

  # ---- j. config + database ----
  STEP=j-check
  HARBOR_HOME=$APP $VENV/bin/python -m agent_harbor.cli check-config 2>&1 | indent || fail "check-config failed (lines above)"
  pass "configuration complete; $APP/data/agent.sqlite migrated"
  # task 0107 (B1): read-only browser health lines (never launches Chromium)
  STEP=j-browser
  local bck=0
  out=$(browser_check $APP $VENV/bin/python) || bck=$?
  print -r -- "$out" | indent
  if (( bck == 0 )); then pass "browser health lines (above)"; else info "WARNING browser health has FAIL lines (above): keep the browser switch off until browser_probe passes"; fi
  fi  # not --launchd-only

  (( NO_LAUNCHD )) && { STEP=done; pass "files installed; --no-launchd: nothing (re)loaded"; return 0; }

  # ---- k + l. LaunchAgents, one at a time, each with its health check ----
  mkdir -p -m 755 -- $LA_DIR || fail "cannot create $LA_DIR"
  # every local of the health checks declared ONCE here: in zsh, `local i` for a name already local
  # in this function prints its value (the stray "i=1" / "code=0" lines of earlier installs)
  local label plist before job i ok code runs0 runs t0 wait newest
  for l in $LABELS; do
    (( ${SEL[(Ie)$l]} )) || continue
    label=com.agentharbor.$l
    STEP=k-$l
    maint_renew
    plist=$LA_DIR/$label.plist
    [[ -L $plist ]] && fail "$plist is a symlink"
    if [[ $l == backup ]]; then
      job=$($LAUNCHCTL print $DOMAIN/$label 2>/dev/null)
      if [[ $(job_field "$job" state) == running ]]; then info "$label is running a backup now: not reloaded"; continue; fi
    fi
    if [[ $l == files ]]; then
      out=$(prep_files $APP $VENV/bin/python) || { print -r -- "$out" | indent; fail "harbor-files is not ready to load (lines above); it was not loaded"; }
      print -r -- "$out" | indent
      pass "files.sqlite migrated, callers ${(j:, :)FILES_CALLERS} registered, check passed"
    fi
    if [[ $l == transcribe ]]; then
      out=$(prep_transcribe $APP $FETCH_MODEL); i=$?
      print -r -- "$out" | indent
      (( i == 1 )) && fail "transcribe-svc is not ready to load (lines above); it was not loaded"
      (( i == 0 )) && pass "transcribe venv checked (mlx-whisper, ffmpeg, model, job table)"
      (( i == 2 )) && info "transcribe-svc will load NOT READY until the model is downloaded"
      maint_renew
    fi
    before=0
    [[ $l == coordinator && -f $APP/logs/coordinator.log ]] && before=$(wc -l < $APP/logs/coordinator.log | tr -d ' ')
    cp -- $TREE/launchd/mini/$label.plist $plist.new && chmod 644 $plist.new && mv -f -- $plist.new $plist \
      || fail "cannot write $plist"
    if [[ $l == worker ]]; then
      out=$(apply_coding $plist $CODING $CODING_ACCEPT) || fail "cannot set the coding switch in $plist: $out"
      info "$out"
    fi
    /usr/bin/plutil -lint $plist >/dev/null || fail "$plist does not lint"
    CHANGED=1
    # relaunch runs in $(...): record the label here, BEFORE its bootout (review fix 2), so the EXIT
    # trap reloads it if the bootstrap fails 3 times or we are interrupted in between
    loaded $label && (( ! ${STOPPED[(Ie)$l]} )) && STOPPED+=($l)
    out=$(relaunch $label $plist) || fail "loading $label: $out"
    [[ -n $out ]] && print -r -- "$out" | indent
    pass "$label loaded in $DOMAIN"
    STEP=l-$l
    case $l in
      coordinator)
        ok=""
        for i in {1..30}; do
          [[ $(curl -s -m 2 http://127.0.0.1:$PORT/healthz) == '{"ok":true'(,*|)'}' ]] && { ok=1; break; }  # may carry more keys ("incidents")
          sleep 1
        done
        [[ -n $ok ]] || { tail -20 $APP/logs/coordinator.err.log 2>/dev/null | indent; fail "coordinator did not answer on 127.0.0.1:$PORT"; }
        ok=""
        for i in {1..30}; do
          if [[ -f $APP/logs/coordinator.log ]] && tail -n +$(( before + 1 )) $APP/logs/coordinator.log | grep -q 'telegram bot @.* ready'; then ok=1; break; fi
          sleep 1
        done
        [[ -n $ok ]] || fail "coordinator is up but Telegram is not ready (see $APP/logs/coordinator.log)"
        grep -q "merge gate via ssh" $APP/logs/coordinator.log 2>/dev/null || info "merge gate not announced yet (needs the gateway step)"
        pass "/healthz ok; Telegram polling; commit ${SHA[1,12]}" ;;
      worker)
        sleep 8
        job=$($LAUNCHCTL print $DOMAIN/$label 2>/dev/null)
        [[ $(job_field "$job" state) == running ]] || { tail -20 $APP/logs/worker.log 2>/dev/null | indent; fail "worker is not running"; }
        pass "worker running (pid $(job_field "$job" pid)); log $APP/logs/worker.log" ;;
      chat)
        out=$(chat_health $label) || { print -r -- "$out" | indent; tail -20 $APP/logs/chat.log 2>/dev/null | indent; fail "chat lane: $out"; }
        pass "$out; log $APP/logs/chat.log" ;;
      tcc-watch)
        out=$(tcc_first_run $label) || { print -r -- "$out" | indent; tail -10 $APP/logs/tcc-watch.log 2>/dev/null | indent; fail "tcc-watch first run failed"; }
        pass "$out" ;;
      backup)
        if (( ! RUN_BACKUP )); then pass "backup scheduled 03:15 (not run now; use --run-backup)"; continue; fi
        wait=$BACKUP_WAIT
        maint_renew
        job=$($LAUNCHCTL print $DOMAIN/$label 2>/dev/null)
        runs0=$(job_field "$job" runs); runs0=${runs0:-0}
        t0=$(date +%s)
        $LAUNCHCTL kickstart $DOMAIN/$label || fail "kickstart $label failed"
        while :; do
          sleep 3
          job=$($LAUNCHCTL print $DOMAIN/$label 2>/dev/null)
          runs=$(job_field "$job" runs); runs=${runs:-0}
          [[ $(job_field "$job" state) != running ]] && (( runs > runs0 )) && break
          (( $(date +%s) - t0 > wait )) && fail "backup did not finish within $wait s"
        done
        code=$(job_field "$job" "last exit code")
        tail -6 $APP/logs/backup.log 2>/dev/null | indent
        newest=($APP/backups/outbox/agent-harbor-*.tgz.enc(N.om[1]))
        [[ $code == 0 || $code == "0: "* ]] || fail "backup ended with last exit code $code (2 = in the outbox but not copied to HomeData)"
        pass "backup ran: ${newest[1]:t} in the outbox and on HomeData" ;;
      files|transcribe)
        [[ $l == files ]] && i=$FILES_PORT || i=$TRANSCRIBE_PORT
        out=$(svc_health $i) || { tail -20 $APP/logs/$l.err.log 2>/dev/null | indent; fail "$label: $out"; }
        pass "$label answers on 127.0.0.1:$i/v1/health: $out" ;;
    esac
  done

  # jobs stopped in step e0 but not selected: back up on the new code, from their current plists
  for l in $STOPPED; do
    (( ${SEL[(Ie)$l]} )) && continue
    label=com.agentharbor.$l
    STEP=k-$l
    [[ -f $LA_DIR/$label.plist && ! -L $LA_DIR/$label.plist ]] || fail "$label was stopped for the swap but $LA_DIR/$label.plist is missing"
    out=$(relaunch $label $LA_DIR/$label.plist) || fail "restarting $label: $out"
    pass "$label (not selected) restarted on the new code with its current plist"
  done

  # every health check passed: give the services back to selfheal now (on a FAIL it expires)
  STEP=l-maint
  if maint_stop $TREE/ops/harbor-maintenance; then pass "selfheal maintenance window ended"
  else info "could not end the selfheal maintenance window; it expires by itself within $MAINT_MIN min"; fi

  STEP=done
  print -r -- ""
  print -r -- "Rollback (boot out every new LaunchAgent): zsh $APP/app/scripts/install-mini.sh --rollback"
  pass "install at ${SHA[1,12]} complete"
}

if [[ ${AH_INSTALL_LIB_ONLY:-} != 1 ]]; then
  trap on_exit EXIT
  trap 'exit 130' INT TERM HUP
  main "$@"
fi
