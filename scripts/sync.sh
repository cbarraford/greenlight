#!/usr/bin/env bash
# Copy greenlight to the host it runs on, into ~/.claude/skills/greenlight. The host: GREENLIGHT_HOST, else the menubar app's `host` setting.
# A local memory/ (notes greenlight writes there) syncs both ways, newest file wins.
# ponytail: deletions don't propagate; remove a note on both sides by hand
set -euo pipefail
cd "$(dirname "$0")/.."
H=${GREENLIGHT_HOST:-$(defaults read dev.greenlight.app host 2>/dev/null || true)}
D=${GREENLIGHT_CODE:-.claude/skills/greenlight}
[ -n "$H" ] && [ "$H" != local ] && [ "${H#-}" = "$H" ] || { echo "usage: GREENLIGHT_HOST=<ssh host> scripts/sync.sh" >&2; exit 1; }
D=${D#"~/"}  # ssh and rsync both start in the home folder
# Only a plain copy is synced: files put over a checkout stop its next `git pull`, and over a link they change what the app installed
kind=$(ssh "$H" sh -s -- "$(printf %q "$D")" <<'REMOTE'
if [ -e "$1/.git" ]; then echo git
elif [ -L "$1" ]; then echo link
elif ! command -v rsync >/dev/null; then echo norsync
else mkdir -p "$1" && echo copy; fi
REMOTE
)
case $kind in
  copy) ;;
  git) echo "$H has a git checkout at $D: run git pull there instead (from here: make deploy)" >&2; exit 1 ;;
  link) echo "$D on $H is a link, to a version the app installed or to a checkout elsewhere: update that instead" >&2; exit 1 ;;
  norsync) echo "$H has no rsync, which copies the files: install it there first (Ubuntu or Debian: sudo apt install rsync)" >&2; exit 1 ;;
  *) echo "couldn't tell what $H has at $D" >&2; exit 1 ;;
esac
[ -d memory ] && { rsync -au "$H":"$D"/memory/ memory/ 2>/dev/null || true; }  # pull notes the host's runs wrote
git describe --always --dirty --exclude '*' > VERSION  # the host's copy has no .git: diag.py reads its version from here (-dirty: uncommitted edits went too)
rsync -a --exclude .git --exclude .gitignore --exclude memory --exclude app ./ "$H":"$D"/
if [ -d memory ]; then rsync -au memory/ "$H":"$D"/memory/; fi
