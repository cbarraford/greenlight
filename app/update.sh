#!/bin/bash
# Puts a downloaded Greenlight.app in the old one's place, and the old one back if the new one can't start (docs/UPDATES.md).
# The app has launchd run this as it quits, with an update it has already checked (app/Sources/Updater.swift).
#   update.sh <pid of the app> <installed .app> <downloaded .app> <state dir> <build> [open command]
# In the state dir: `launched` holds the last build that came up (the app writes it), `failed` one that didn't (written here).
set -euo pipefail
[ $# -ge 5 ] || { echo "usage: update.sh <pid> <installed .app> <downloaded .app> <state dir> <build> [open]" >&2; exit 2; }
pid=$1 app=$2 new=$3 state=$4 build=$5 open=${6:-/usr/bin/open}
exe=$app/Contents/MacOS/Greenlight
# Hidden siblings: a rename in one folder is a single step, wherever the download was
old=$(dirname "$app")/.$(basename "$app").old in=$(dirname "$app")/.$(basename "$app").new

for _ in $(seq 600); do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done
if kill -0 "$pid" 2>/dev/null; then echo "still running: nothing changed" >&2; exit 1; fi
# macOS (27) looks the app up as it exits, to decide if what it left running (a Chief turn) may go on. An app that's being moved
# can't be looked up, and then it ends all of it.
# ponytail: a fixed wait, the answer took 0.1 s; nothing tells us when it's been given
sleep 3

# An earlier run that was cut off between its two renames left only the old one
[ -e "$app" ] || [ ! -e "$old" ] || mv "$old" "$app"
swapped=
# Whatever stops this, there's an app to open again
back() {
  if [ -e "$old" ] && [ -z "$swapped" ]; then [ -e "$app" ] || mv "$old" "$app"; fi
  [ -n "$swapped" ] || "$open" "$app" || true
}
trap back EXIT
rm -rf "$old" "$in"
mv "$new" "$in"
mv "$app" "$old"
mv "$in" "$app"
swapped=1
rm -f "$state/launched" "$state/failed"

# The whole list first: grep -q stops at the match, ps then dies of the closed pipe, and pipefail calls that "not running"
running() { local all; all=$(ps -axo comm=); grep -Fxq "$exe" <<<"$all"; }
up() { [ "$(cat "$state/launched" 2>/dev/null)" = "$build" ]; }
# Up: it said so. Down: no process and no word from it. Slow or stuck but running: not a crash, so leave it be.
came_up() {
  "$open" "$app" || true
  local gone=0
  for _ in $(seq 600); do
    if up; then return 0; fi
    if running; then gone=0; else gone=$((gone + 1)); fi
    [ "$gone" -lt 10 ] || return 1
    sleep 0.5
  done
}
if came_up || came_up; then rm -rf "$old"; exit 0; fi

mv "$app" "$in"
mv "$old" "$app"
printf '%s\n' "$build" > "$state/failed"
rm -rf "$in"
"$open" "$app"
