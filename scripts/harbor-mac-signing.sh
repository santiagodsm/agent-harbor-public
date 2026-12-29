#!/bin/zsh
# harbor-mac-signing.sh: the one-time stable signing identity for the harbor-mac helper (task 0143).
#
#   harbor-mac-signing.sh create     make the identity (the owner, once, in a terminal on the mini)
#   harbor-mac-signing.sh status     what is configured; never unlocks anything
#
# Why: an ad-hoc signed binary's designated requirement is its cdhash, so TCC (Calendars,
# Reminders, Contacts, Mail and Messages automation) and the SMTP Keychain item ACL forget the
# helper on every rebuild. Signed with one certificate, the requirement is
#   identifier "com.agentharbor.harbor-mac" and certificate leaf = H"<sha1>"
# for every build, so the grants he gives once stay with every later build.
#
# What `create` does, all as miniowner, nothing as root, no TCC change, no login keychain change:
#   1. a self-signed code-signing certificate (RSA 2048, 10 years) made with openssl in a private
#      temp dir, never trusted system-wide (codesign and TCC do not need trust for this);
#   2. a NEW keychain file ~/Library/Keychains/harbor-signing.keychain-db, protected by a password
#      he types (keep it in 1Password); it is NOT added to the keychain search list;
#   3. the key imported there, usable only by /usr/bin/codesign, the keychain set to lock itself
#      after 5 minutes and on sleep; the temp files deleted;
#   4. ~/agent-harbor/config/harbor-mac-signing.conf (0600) with the SHA-1 and the keychain path,
#      which scripts/install-harbor-mac.sh build reads.
# Security: whoever can unlock that keychain can sign a binary that inherits the helper's grants,
# so the password must not be stored on the mini. A build asks for it (build.sh) and locks again.
# HARBOR_APP_ROOT overrides ~/agent-harbor, HARBOR_SIGNING_KEYCHAIN the keychain path (tests).
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin

ROOT=${HARBOR_APP_ROOT:-$HOME/agent-harbor}
KC=${HARBOR_SIGNING_KEYCHAIN:-$HOME/Library/Keychains/harbor-signing.keychain-db}
CONF=$ROOT/config/harbor-mac-signing.conf
CN="Agent Harbor harbor-mac signing"

usage(){ print -u2 "usage: harbor-mac-signing.sh create | status"; exit 2; }

cmd=${1:-}; (( $# )) && shift
case $cmd in
  status)
    if [[ -f $CONF ]]; then print "config: $CONF"; grep -E '^(IDENTITY|KEYCHAIN)=' $CONF | sed 's/^/  /'; else print "config: none (builds are ad hoc: grants are lost on every install)"; fi
    if [[ -f $KC ]]; then print "keychain: $KC"; else print "keychain: none"; fi ;;
  create)
    (( $# == 0 )) || usage
    [[ ! -e $KC ]] || { print -u2 "refused: $KC already exists (one identity is enough; status shows it)"; exit 4; }
    [[ ! -e $CONF ]] || { print -u2 "refused: $CONF already exists"; exit 4; }
    [[ -t 0 ]] || { print -u2 "create needs a terminal (it asks for a new keychain password)"; exit 2; }
    # The password is typed only into `security`'s own prompts (never an argument: `ps` shows
    # arguments to every process on the mini). Expect 3 prompts: new password twice, then once
    # more to unlock and once for the key access list. Save it in 1Password; never on the mini.
    print "You will choose a NEW password for the signing keychain (save it in 1Password)."
    tmp=$(mktemp -d); chmod 700 $tmp
    made=0
    cleanup(){
      rm -rf -- $tmp
      if (( made )); then   # a half-made keychain is removed, so `create` can simply be run again
        security lock-keychain $KC 2>/dev/null || true
        security delete-keychain $KC 2>/dev/null || rm -f -- $KC
        print -u2 "create failed: the half-made keychain $KC was removed; run create again"
      fi
    }
    trap cleanup EXIT INT HUP TERM
    cat > $tmp/cs.cnf <<EOF
[req]
distinguished_name=dn
prompt=no
[dn]
CN=$CN
[ext]
basicConstraints=critical,CA:false
keyUsage=critical,digitalSignature
extendedKeyUsage=critical,codeSigning
EOF
    (umask 077; openssl req -x509 -newkey rsa:2048 -nodes -keyout $tmp/k.pem -out $tmp/c.pem -days 3650 \
      -config $tmp/cs.cnf -extensions ext >/dev/null 2>&1)
    p12pw=$(openssl rand -hex 16)
    (umask 077; openssl pkcs12 -export -inkey $tmp/k.pem -in $tmp/c.pem -out $tmp/c.p12 -passout "pass:$p12pw")
    mkdir -p -- ${KC:h}
    made=1
    security create-keychain $KC
    security set-keychain-settings -l -u -t 300 $KC   # lock on sleep and after 5 minutes
    security unlock-keychain $KC
    # -x: the private key can never be exported; -T: codesign may use it
    security import $tmp/c.p12 -k $KC -P "$p12pw" -x -T /usr/bin/codesign >/dev/null
    rm -f -- $tmp/k.pem $tmp/c.p12
    # codesign may use the key without a dialog (there is no screen over SSH)
    security set-key-partition-list -S apple-tool:,apple: -s $KC >/dev/null
    sha=$(security find-identity -p codesigning $KC | sed -n 's/^ *1) \([0-9A-F]\{40\}\) .*/\1/p' | head -1)
    security lock-keychain $KC
    unset p12pw
    [[ -n $sha ]] || { print -u2 "no identity found after import"; exit 1; }
    made=0
    mkdir -p -m 700 -- ${CONF:h}
    (umask 077; print -r -- "IDENTITY=$sha" > $CONF.tmp; print -r -- "KEYCHAIN=$KC" >> $CONF.tmp)
    mv -f -- $CONF.tmp $CONF
    print "created: identity $sha in $KC (locked)"
    print "designated requirement of every build from now on:"
    print "  identifier \"com.agentharbor.harbor-mac\" and certificate leaf = H\"${(L)sha}\""
    print "next: install-harbor-mac.sh build (asks for this password once), then the last supervised swap + grants" ;;
  *) usage ;;
esac
