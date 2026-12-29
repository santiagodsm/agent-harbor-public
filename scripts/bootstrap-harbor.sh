#!/bin/zsh
# Bootstrap the `harbor` user's environment on the Mac mini. Run AS harbor, after the owner
# has created the user:   sudo -u harbor /bin/zsh /path/to/agent-harbor/scripts/bootstrap-harbor.sh
# Idempotent and non-destructive: never touches existing repos' contents, keys, secrets.env,
# authorized_keys or data. Usage: bootstrap-harbor.sh [--source <checkout>] [--quiet] [repo ...]
# Default repos: agent-harbor agent-harbor-sandbox
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin

if [ "$(id -un)" != "harbor" ]; then
  echo "run this as the harbor user (current: $(id -un))" >&2; exit 1
fi

SRC=$(cd "$(dirname "$0")/.." && pwd -P)
QUIET=0
while [ $# -gt 0 ]; do
  case "$1" in
    --source) SRC=$(cd "$2" && pwd -P); shift 2 ;;
    --quiet) QUIET=1; shift ;;   # used by install-mini.sh: skip the first-time NEXT STEPS text
    *) break ;;
  esac
done
REPOS=("$@"); [ ${#REPOS[@]} -eq 0 ] && REPOS=(agent-harbor agent-harbor-sandbox)
GITHUB_OWNER=${GITHUB_OWNER:-your-github-user}
H=$HOME

umask 077
mkdir -p "$H/repos" "$H/bin" "$H/agent-system/config" "$H/agent-system/data" "$H/agent-system/logs" "$H/agent-system/run" "$H/.ssh"
chmod 700 "$H/bin" "$H/agent-system" "$H/agent-system/config" "$H/agent-system/data" "$H/agent-system/logs" "$H/agent-system/run" "$H/.ssh"
# WP1 (2026-10-26), review fix 4: harbor is only the Git lockbox; ONE user (miniowner, the
# coordinator/worker account) may READ the bare repos, through ACL entries for that user only.
# No group access: every local user is in group staff. harbor owns these files, so it sets the
# ACLs itself with `chmod +a` (no root). `chmod +a` merges an identical entry instead of adding a
# duplicate, so re-running is idempotent. The home keeps its default `group:everyone deny delete`.
READER=${HARBOR_REPO_READER:-miniowner}
DIR_ACE="user:$READER allow list,search,readattr,readextattr,readsecurity"
FILE_ACE="user:$READER allow read,readattr,readextattr,readsecurity"
chmod 700 "$H" "$H/repos"
chmod +a "user:$READER allow search" "$H"   # traverse only: cannot list the home
chmod +a "$DIR_ACE" "$H/repos"             # list repos/ (no inheritance)
echo "dirs ready under $H (all 0700; ACL: $READER may traverse the home and list repos/)"

# Programs (0700) and the modules/data they load from their own directory (0600). harbor-merge
# refuses to run if $H/bin or these files are symlinks, not owned by harbor, or group/world
# writable, so install real files (rm first: never write through an existing symlink).
install_file() {  # install_file <src> <dest> <mode>
  rm -f "$2"; cp "$1" "$2"; chmod "$3" "$2"
}
for f in "$SRC"/gateway/harbor-shell "$SRC"/gateway/harbor-backup-serve "$SRC"/gateway/harbor-merge \
         "$SRC"/backup/harbor-backup "$SRC"/backup/harbor-backup-nightly "$SRC"/backup/harbor-restore \
         "$SRC"/backup/harbor-backup-pull; do
  install_file "$f" "$H/bin/$(basename "$f")" 700
done
for f in "$SRC"/gateway/harbor_common.py "$SRC"/gateway/schema_agent.sql "$SRC"/gateway/risk-policy.json \
         "$SRC"/backup/harbor_backup_common.py; do
  install_file "$f" "$H/bin/$(basename "$f")" 600
done
mkdir -p "$H/bin/hooks"; chmod 700 "$H/bin/hooks"
for h in update post-receive; do install_file "$SRC/gateway/hooks/$h" "$H/bin/hooks/$h" 700; done
echo "programs installed in $H/bin: harbor-shell harbor-backup-serve harbor-merge harbor-backup"
echo "  harbor-backup-nightly harbor-restore harbor-backup-pull hooks/{update,post-receive} (0700); harbor_common.py schema_agent.sql"
echo "  risk-policy.json harbor_backup_common.py (0600)"

# Secrets template (never overwritten)
SEC=$H/agent-system/config/secrets.env
if [ ! -f "$SEC" ]; then
  cat > "$SEC" <<'EOF'
# Agent Harbor runtime secrets for the harbor user. Mode 0600. Never commit or back up.
# Source of truth for every value: the owner's 1Password.
TELEGRAM_BOT_TOKEN=
BACKUP_PASSPHRASE=
COORDINATOR_API_TOKEN_MINI_WORKER=
COORDINATOR_API_TOKEN_MACBOOK_WORKER=
EOF
  chmod 600 "$SEC"; echo "created secrets template $SEC (fill it in)"
else
  echo "secrets file exists, untouched: $SEC"
fi
# Backup passphrase file consumed by harbor-backup (derived from secrets.env at runtime by the launchd job)

# Deploy keys + ssh aliases
SSHCFG=$H/.ssh/config
touch "$SSHCFG"; chmod 600 "$SSHCFG"
for r in "${REPOS[@]}"; do
  k=$H/.ssh/github-deploy-$r
  if [ ! -f "$k" ]; then
    ssh-keygen -q -t ed25519 -N "" -C "agent-harbor-deploy-$r@harbor" -f "$k"; echo "generated deploy key $k"
  fi
  if ! grep -q "^Host github-$r\$" "$SSHCFG"; then
    cat >> "$SSHCFG" <<EOF
Host github-$r
  HostName github.com
  User git
  IdentityFile $k
  IdentitiesOnly yes
EOF
    echo "ssh alias github-$r added"
  fi
done

# Bare repos with hooks and mirror target
for r in "${REPOS[@]}"; do
  bare=$H/repos/$r.git
  if [ ! -d "$bare" ]; then
    git init -q --bare -b main "$bare"; echo "created $bare"
  fi
  for h in update post-receive; do
    rm -f "$bare/hooks/$h"; ln -s "$H/bin/hooks/$h" "$bare/hooks/$h"
  done
  # hooks import harbor_common.py from the directory above hooks/ -> $H/bin, which is where they live
  echo "github-$r:$GITHUB_OWNER/$r.git" > "$bare/harbor-mirror"
  # 0600: git keeps new files owner-only (it chmods them; chmod never strips ACL entries)
  git --git-dir="$bare" config core.sharedRepository 0600
  chmod -R go-rwx "$bare"
  # Read-only ACL for $READER on everything that exists, plus inheritable entries so objects,
  # packs and refs git creates later get read access too (directories: list/search, files: read
  # via a file-only inherit entry, so files never get the execute bit that `search` maps to).
  chmod -RN "$bare"   # harbor owns the whole tree and sets no other ACLs: start clean
  find "$bare" -type d -exec chmod +a "$DIR_ACE,directory_inherit" {} +
  find "$bare" -type d -exec chmod +a "$FILE_ACE,file_inherit,directory_inherit,only_inherit" {} +
  find "$bare" -type f -exec chmod +a "$FILE_ACE" {} +
done
echo "hooks installed and mirror targets written"

[ "$QUIET" = 1 ] && exit 0
cat <<EOF

NEXT STEPS (the owner)
1. Add each deploy key below to its GitHub repo with WRITE access
   (Settings -> Deploy keys, or: gh repo deploy-key add <pubfile> --repo $GITHUB_OWNER/<repo> --allow-write --title harbor-mirror):
EOF
for r in "${REPOS[@]}"; do echo "   $r: $(cat "$H/.ssh/github-deploy-$r.pub")"; done
cat <<EOF
2. Put the worker and backup public keys into $H/.ssh/authorized_keys (lines printed by scripts/bootstrap-worker.sh on each worker).
3. Fill $SEC from 1Password (TELEGRAM_BOT_TOKEN, BACKUP_PASSPHRASE). chmod 600 is already set.
4. Accept GitHub's host key once:  ssh -T github-agent-harbor   (expect "successfully authenticated")
EOF
