#!/bin/zsh
# Prepare this Mac as an Agent Harbor worker (idempotent, no system changes).
# Creates ~/agent-system/{config,logs}, ~/agent-workspaces and the worker SSH key, then prints
# the authorized_keys lines the owner must add to the `harbor` user on the Mac mini.
# On the MacBook it also creates the backup-pull key.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin

HOST=$(hostname -s)
# AH_WORKER=macbook-worker marks a second Mac whose name does not contain "MacBook".
case "${AH_WORKER:-$HOST}" in
  *MacBook*|*macbook*) AGENT=macbook-worker; IS_MACBOOK=1 ;;
  *) AGENT=mini-worker; IS_MACBOOK=0 ;;
esac

mkdir -p ~/agent-system/config ~/agent-system/logs ~/agent-workspaces
chmod 700 ~/agent-system ~/agent-system/config
echo "dirs: ~/agent-system/{config,logs} ~/agent-workspaces"

KEY=~/.ssh/agent-harbor-worker
if [ ! -f "$KEY" ]; then
  mkdir -p ~/.ssh && chmod 700 ~/.ssh
  ssh-keygen -q -t ed25519 -N "" -C "agent-harbor-worker@$HOST" -f "$KEY"
  echo "generated $KEY"
else
  echo "exists    $KEY"
fi

if [ "$IS_MACBOOK" = 1 ]; then
  BKEY=~/.ssh/agent-harbor-backup
  if [ ! -f "$BKEY" ]; then
    ssh-keygen -q -t ed25519 -N "" -C "agent-harbor-backup@$HOST" -f "$BKEY"
    echo "generated $BKEY"
  else
    echo "exists    $BKEY"
  fi
fi

cat <<EOF

Identity on this machine: $AGENT

Add to /Users/harbor/.ssh/authorized_keys on the Mac mini (one line each):
command="/Users/harbor/bin/harbor-shell $AGENT",restrict $(cat "$KEY.pub")
EOF
if [ "$IS_MACBOOK" = 1 ]; then
  echo "command=\"/Users/harbor/bin/harbor-backup-serve\",restrict $(cat ~/.ssh/agent-harbor-backup.pub)"
fi
echo
echo "Nothing else was changed (no ssh config, no launchd)."
