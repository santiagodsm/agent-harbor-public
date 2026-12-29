#!/bin/zsh
# build.sh: compile and ad-hoc sign the harbor-mac helper with the Command Line Tools swiftc (no
# Xcode). the design notes, task 0035.
#
#   build.sh [--testing] [--out <path>] [--identity <sha1> --keychain <path>]
#
# --testing  compile with -D HARBOR_MAC_TESTING (test-only env overrides and the stop gate; never
#            install a testing build). Default output: ./build/harbor-mac (or harbor-mac-testing).
# --identity / --keychain (task 0143): sign with this code-signing certificate (SHA-1 of the
#            identity) from this keychain file instead of ad hoc. The designated requirement is then
#            `identifier "com.agentharbor.harbor-mac" and certificate leaf = H"<sha1>"`, the same for
#            every build, so TCC grants and the Keychain item ACL survive a rebuild. An ad-hoc build's
#            requirement is its cdhash, which changes with every build (grants lost).
#            A locked keychain is unlocked with a password prompt (a terminal is needed) and locked
#            again after signing. scripts/harbor-mac-signing.sh creates the identity once.
#
# Building never runs the binary and never touches TCC. Installing is a separate step
# (scripts/install-harbor-mac.sh). An ad-hoc build loses its Calendars / Reminders / Mail /
# Messages grants on install, so its swap needs the supervised setup session.
# Exit 0 ok, 2 usage, 1 build or sign failure.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin

HERE=${0:A:h}
TESTING=0
OUT=""
IDENTITY=""
KEYCHAIN=""
while (( $# )); do
  case $1 in
    --testing) TESTING=1; shift ;;
    --out) (( $# >= 2 )) || { print -u2 "--out needs a path"; exit 2; }; OUT=$2; shift 2 ;;
    --identity) (( $# >= 2 )) || { print -u2 -r -- "--identity needs a SHA-1"; exit 2; }; IDENTITY=$2; shift 2 ;;
    --keychain) (( $# >= 2 )) || { print -u2 -r -- "--keychain needs a path"; exit 2; }; KEYCHAIN=$2; shift 2 ;;
    *) print -u2 "usage: build.sh [--testing] [--out <path>] [--identity <sha1> --keychain <path>]"; exit 2 ;;
  esac
done
if [[ -n $IDENTITY || -n $KEYCHAIN ]]; then
  [[ $IDENTITY =~ '^[0-9A-Fa-f]{40}$' ]] || { print -u2 -r -- "--identity must be the 40-hex SHA-1 of the signing identity"; exit 2; }
  [[ -f $KEYCHAIN ]] || { print -u2 -r -- "--keychain $KEYCHAIN is not a keychain file"; exit 2; }
fi
if [[ -z $OUT ]]; then
  OUT=$HERE/build/harbor-mac
  (( TESTING )) && OUT=$HERE/build/harbor-mac-testing
fi
mkdir -p -- ${OUT:h}

flags=(-O -swift-version 5)
(( TESTING )) && flags+=(-D HARBOR_MAC_TESTING)
tmp=${OUT}.tmp.$$
trap 'rm -f -- $tmp' EXIT
# The Info.plist goes into the binary's __TEXT,__info_plist section: TCC takes the bundle id and
# the usage strings from there for a bare command-line tool.
swiftc $flags -o $tmp $HERE/Sources/*.swift \
  -framework EventKit -framework Contacts -framework Security \
  -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker $HERE/Info.plist
# Ad-hoc signature with a fixed identifier (no certificate, no Keychain, no dialog), hardened
# runtime (release 2 review): DYLD_* variables are ignored and only Apple- or same-signer libraries
# load, so nothing can be injected into the binary that holds the TCC grants and the SMTP Keychain
# item. Entitlements: harbor-mac.entitlements (no get-task-allow / library-validation / dyld keys).
# Both builds are hardened; the testing build differs only by its compile flag.
if [[ -n $IDENTITY ]]; then
  # task 0143: stable signer. Unlock only if needed (prompt on the terminal), lock again after.
  # (no "is it locked?" probe: on a locked keychain that call can raise a GUI dialog). The caller
  # may say it unlocked the keychain itself (HARBOR_SIGN_UNLOCKED=1, tests); otherwise ask here.
  relock=0
  relock_now(){
    if (( relock )); then
      relock=0
      security lock-keychain $KEYCHAIN || print -u2 "WARNING: could not lock $KEYCHAIN; run: security lock-keychain $KEYCHAIN"
    fi
  }
  # relocked on every exit path, also Ctrl-C or a dropped ssh -t (review 0143)
  trap 'relock_now; rm -f -- $tmp' EXIT
  trap 'exit 130' INT HUP TERM
  if [[ ${HARBOR_SIGN_UNLOCKED:-0} != 1 ]]; then
    [[ -t 0 ]] || { print -u2 "signing needs the keychain password and there is no terminal (ssh -t)"; exit 1; }
    print "password of the signing keychain $KEYCHAIN:"
    relock=1
    security unlock-keychain $KEYCHAIN || { print -u2 "could not unlock $KEYCHAIN"; exit 1; }
  fi
  sign_rc=0
  codesign --force --keychain $KEYCHAIN --sign $IDENTITY --options runtime \
    --entitlements $HERE/harbor-mac.entitlements --identifier com.agentharbor.harbor-mac $tmp || sign_rc=$?
  relock_now
  (( sign_rc == 0 )) || { print -u2 "codesign with identity $IDENTITY failed ($sign_rc)"; exit 1; }
else
  codesign --force --sign - --options runtime --entitlements $HERE/harbor-mac.entitlements \
    --identifier com.agentharbor.harbor-mac $tmp
fi
mv -f -- $tmp $OUT
trap - EXIT
print "built $OUT ($( (( TESTING )) && print testing || print production ))"
codesign -dvvv $OUT 2>&1 | grep -E '^(Identifier|CDHash|Authority)=|flags=' || true
codesign -d -r- $OUT 2>&1 | grep '^designated' || true
