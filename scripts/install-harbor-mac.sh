#!/bin/zsh
# install-harbor-mac.sh: stage, install and roll back the harbor-mac helper on the Mac mini, and
# open or close its setup flag (the design notes and 6.7, the design notes,
# task 0035). Run as miniowner on the mini, in the supervised setup session over Screen Sharing.
#
#   install-harbor-mac.sh build [<repo dir>]   compile + ad-hoc sign into libexec/harbor-mac.new
#   install-harbor-mac.sh setup-open [minutes] write the setup flag (default 30, at most 60)
#   install-harbor-mac.sh swap                 install harbor-mac.new as harbor-mac (needs the flag)
#   install-harbor-mac.sh rollback             put harbor-mac.prev back (needs the flag)
#   install-harbor-mac.sh setup-close          remove the setup flag
#   install-harbor-mac.sh status               flag state, code hashes and embedded versions; never runs the helper
#
# Why the swap is gated: TCC grants attach to the binary's designated requirement, and for an
# ad-hoc build that is its cdhash, new with every build. A helper swapped outside a setup session has no grants, and the next call from
# a background job would have no one to answer a dialog. So `swap` and `rollback` refuse unless
# the setup flag ~/agent-harbor/run/setup/harbor-mac holds an unexpired time (line 1, epoch
# seconds, at most 2 h ahead; the helper's own `setup` command checks the same flag).
# Task 0143: once scripts/harbor-mac-signing.sh created the stable identity
# (config/harbor-mac-signing.conf), `build` signs with it, and a `swap` whose staged build has the
# SAME certificate designated requirement as the installed helper keeps every grant, so it needs no
# setup session. The first certificate build still replaces an ad-hoc one: that swap is supervised. The app
# installer (install-mini.sh) never touches ~/agent-harbor/libexec.
#
# This script never runs the helper binary, so it can never raise a permission dialog itself.
# HARBOR_APP_ROOT overrides ~/agent-harbor (tests). Exit 0 ok, 2 usage, 4 refused, 1 failure.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin

ROOT=${HARBOR_APP_ROOT:-$HOME/agent-harbor}
LIBEXEC=$ROOT/libexec
BIN=$LIBEXEC/harbor-mac
STAGED=$LIBEXEC/harbor-mac.new
PREV=$LIBEXEC/harbor-mac.prev
FLAG_DIR=$ROOT/run/setup
FLAG=$FLAG_DIR/harbor-mac
IDENTIFIER=com.agentharbor.harbor-mac
SIGN_CONF=$ROOT/config/harbor-mac-signing.conf
DEFAULT_MIN=30
MAX_MIN=60
MAX_AHEAD_S=$(( 120 * 60 + 60 ))

usage(){ print -u2 "usage: install-harbor-mac.sh build [<repo dir>] | setup-open [minutes] | swap | rollback | setup-close | status"; exit 2; }
refuse(){ print -u2 "refused: $*"; exit 4; }

# flag_state -> prints "open <until>" or "closed <reason>"; same rules as the helper's check
flag_state(){
  local until now
  if [[ -L $FLAG ]]; then print "closed flag is a symlink"; return; fi
  if [[ ! -f $FLAG ]]; then print "closed no setup flag"; return; fi
  if [[ $(stat -f %u -- $FLAG) != $(id -u) ]]; then print "closed flag owned by another user"; return; fi
  { IFS= read -r until || true; } < $FLAG
  [[ $until == <-> && ${#until} -le 12 ]] || { print "closed flag has no expiry"; return; }
  now=$(date +%s)
  (( until > now )) || { print "closed flag expired"; return; }
  (( until <= now + MAX_AHEAD_S )) || { print "closed flag too far ahead"; return; }
  print "open $until"
}

require_flag(){
  local st
  st=$(flag_state)
  [[ $st == open* ]] || refuse "no open setup session (${st#closed }); run 'install-harbor-mac.sh setup-open' in the supervised session (PERSONAL_AGENT 6.7)"
}

# check_binary <path>: signed with our identifier and a production build (never a test build)
check_binary(){
  local f=$1 ident
  [[ -f $f && ! -L $f ]] || refuse "$f is missing or not a regular file"
  ident=$(codesign -dv -- $f 2>&1 | sed -n 's/^Identifier=//p')
  [[ $ident == $IDENTIFIER ]] || refuse "$f is not signed as $IDENTIFIER (found '${ident:-none}')"
  codesign --verify --strict -- $f >/dev/null 2>&1 || refuse "$f has no valid signature (codesign --verify --strict)"
  if grep -aq 'harbor-mac-build:testing' -- $f; then refuse "$f is a testing build"; fi
  grep -aq 'harbor-mac-build:production' -- $f || refuse "$f has no production build marker"
}

cdhash(){ codesign -dvvv -- $1 2>&1 | sed -n 's/^CDHash=//p'; }
# dreq <path>: the designated requirement (`cdhash H"..."` for an ad-hoc build)
dreq(){ codesign -d -r- -- $1 2>&1 | sed -n 's/^designated => //p'; }
# same_signer <a> <b>: both carry the same certificate requirement (never true for ad hoc)
# The staged build must SATISFY the installed one's requirement as verified by codesign against
# the real signature (review 0143: comparing requirement text could be fooled by a binary signed
# with another certificate and an embedded fake requirement). Ad hoc never qualifies.
same_signer(){
  local req
  [[ -f $1 && -f $2 ]] || return 1
  req=$(dreq $2)
  [[ -n $req && $req == *"certificate leaf"* && $req == *"identifier \"$IDENTIFIER\""* ]] || return 1
  codesign --verify --strict -R="$req" -- $1 >/dev/null 2>&1
}
# sigflags <path> -> e.g. 0x10002(adhoc,runtime)
sigflags(){ codesign -dv -- $1 2>&1 | sed -n 's/^CodeDirectory.* flags=\([^ ]*\).*/\1/p'; }
# plist_version <path>: CFBundleShortVersionString of the Info.plist embedded in the binary (task
# 0104 H1). Read from the bytes, the helper is never run.
plist_version(){
  local v
  v=$(LC_ALL=C grep -a -A1 '<key>CFBundleShortVersionString</key>' -- $1 2>/dev/null \
      | LC_ALL=C sed -n 's/.*<string>\([0-9][0-9.]*\)<\/string>.*/\1/p' | head -1) || true
  print -r -- ${v:-unknown}
}

cmd=${1:-}; (( $# )) && shift
case $cmd in
  build)
    (( $# <= 1 )) || usage
    src=${1:-${0:A:h:h}}
    [[ -f $src/tools/harbor-mac/build.sh ]] || { print -u2 "no tools/harbor-mac/build.sh under $src"; exit 1; }
    mkdir -p -m 700 -- $LIBEXEC
    signargs=()
    if [[ -f $SIGN_CONF ]]; then
      sid=$(sed -n 's/^IDENTITY=//p' $SIGN_CONF | head -1); skc=$(sed -n 's/^KEYCHAIN=//p' $SIGN_CONF | head -1)
      [[ -n $sid && -n $skc ]] || { print -u2 "$SIGN_CONF needs IDENTITY= and KEYCHAIN= lines"; exit 1; }
      signargs=(--identity $sid --keychain $skc)
      # what is about to be signed (review 0143: the source tree is writable by agents; build from
      # the installed app at a verified commit and check this line before typing the password)
      if [[ -f $src/.installed-commit ]]; then print "source: $src at installed commit $(head -c 40 $src/.installed-commit)"
      elif git -C $src rev-parse HEAD >/dev/null 2>&1; then print "source: $src at $(git -C $src rev-parse HEAD) ($(git -C $src status --porcelain | wc -l | tr -d ' ') changed files)"
      else print "source: $src (not a git checkout)"; fi
      print "signing with the stable identity $sid (config $SIGN_CONF)"
    fi
    zsh $src/tools/harbor-mac/build.sh --out $STAGED $signargs
    check_binary $STAGED
    [[ $(sigflags $STAGED) == *runtime* ]] || refuse "$STAGED was not signed with the hardened runtime"
    print "staged $STAGED (CDHash $(cdhash $STAGED), flags=$(sigflags $STAGED), version $(plist_version $STAGED)); the installed helper is unchanged"
    if same_signer $STAGED $BIN; then
      print "same signer as the installed helper ($(dreq $STAGED)): swap keeps every grant, no setup session needed"
    else
      print "next: setup-open, then swap, then the grants (PERSONAL_AGENT 6.7 steps 5-7)"
    fi ;;
  setup-open)
    (( $# <= 1 )) || usage
    min=${1:-$DEFAULT_MIN}
    [[ $min == <-> ]] && (( min >= 1 )) || { print -u2 "minutes must be a whole number of at least 1"; exit 2; }
    if (( min > MAX_MIN )); then print "note: $min minutes is over the $MAX_MIN-minute cap; using $MAX_MIN"; min=$MAX_MIN; fi
    mkdir -p -m 700 -- $FLAG_DIR
    until=$(( $(date +%s) + min * 60 ))
    tmp=$FLAG_DIR/.harbor-mac.$$
    print -r -- $until > $tmp && chmod 600 $tmp && mv -f -- $tmp $FLAG || { rm -f -- $tmp; print -u2 "could not write $FLAG"; exit 1; }
    print "setup flag open until $(date -r $until +%H:%M) ($min min): harbor-mac setup and swap are allowed" ;;
  setup-close)
    (( $# == 0 )) || usage
    if [[ -e $FLAG || -L $FLAG ]]; then rm -f -- $FLAG; print "setup flag closed"; else print "setup flag was not open"; fi ;;
  swap)
    (( $# == 0 )) || usage
    keep=0
    if same_signer $STAGED $BIN; then keep=1; else require_flag; fi
    check_binary $STAGED
    # release 2 review: only a hardened-runtime build (DYLD injection blocked) may hold the grants
    # and the SMTP Keychain item. (rollback may still restore an older, pre-hardening build.)
    sig=$(codesign -dv -- $STAGED 2>&1 || true)   # captured first: grep -q + pipefail would race
    [[ $sig == *$'\n'CodeDirectory*flags=*runtime* || $sig == CodeDirectory*flags=*runtime* ]] \
      || refuse "$STAGED is not signed with the hardened runtime (codesign --options runtime); rebuild with tools/harbor-mac/build.sh"
    print "staged CDHash $(cdhash $STAGED): it must equal the one 'build' printed"
    mkdir -p -m 700 -- $LIBEXEC
    if [[ -f $BIN && ! -L $BIN ]]; then cp -p -- $BIN $PREV.tmp.$$ && mv -f -- $PREV.tmp.$$ $PREV; fi
    chmod 755 $STAGED
    mv -f -- $STAGED $BIN   # rename in the same directory: atomic
    print "installed $BIN (CDHash $(cdhash $BIN))"
    if (( keep )); then
      print "same designated requirement as before: the existing grants apply; no setup needed"
    else
      print "this binary has no grants yet: run 'harbor-mac setup calendars|reminders|mail' now, on screen (PERSONAL_AGENT 6.7)"
    fi
    print "record the CDHash in the design notes and the design notes" ;;
  rollback)
    (( $# == 0 )) || usage
    require_flag
    check_binary $PREV
    tmp=$LIBEXEC/.harbor-mac.rollback.$$
    cp -p -- $PREV $tmp && mv -f -- $tmp $BIN
    print "rolled back to $PREV (CDHash $(cdhash $BIN)); its old grants apply only if TCC still has them, check 'harbor-mac status'" ;;
  status)
    (( $# == 0 )) || usage
    st=$(flag_state)
    if [[ $st == open* ]]; then print "setup flag: open until $(date -r ${st#open } +%H:%M)"; else print "setup flag: ${st#closed }"; fi
    for f in $BIN $STAGED $PREV; do
      if [[ -f $f ]]; then print "${f:t}: CDHash $(cdhash $f) version $(plist_version $f)"; print "  requirement: $(dreq $f)"; else print "${f:t}: none"; fi
    done ;;
  *) usage ;;
esac
