#!/bin/zsh
# Install the Agent Harbor hooks into a bare repository.
#   install-hooks.sh <bare-repo-path> [--copy]
# Default: symlink hooks to this checkout's gateway/hooks (so updates propagate).
# --copy: copy the hook files and harbor_common.py next to them (self-contained).
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin

REPO=${1:?usage: install-hooks.sh <bare-repo-path> [--copy]}
MODE=${2:-link}
HERE=$(cd "$(dirname "$0")" && pwd -P)
HOOKS_SRC=$HERE/hooks

[ -d "$REPO/hooks" ] || { echo "not a bare repo (no hooks dir): $REPO" >&2; exit 1; }

for h in update post-receive; do
  dest=$REPO/hooks/$h
  rm -f "$dest"
  if [ "$MODE" = "--copy" ]; then
    mkdir -p "$REPO/hooks/../harbor-gateway"
    cp "$HERE/harbor_common.py" "$REPO/harbor-gateway/harbor_common.py"
    # copied hooks look for harbor_common.py one directory above hooks/, so keep that layout
    sed "s#sys.path.insert(0, os.path.dirname(HERE))#sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'harbor-gateway'))#" \
      "$HOOKS_SRC/$h" > "$dest"
    chmod 700 "$dest"
  else
    ln -s "$HOOKS_SRC/$h" "$dest"
  fi
  echo "installed hooks/$h -> $( [ "$MODE" = "--copy" ] && echo copy || echo "$HOOKS_SRC/$h")"
done
