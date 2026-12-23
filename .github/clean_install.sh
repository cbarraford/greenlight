#!/usr/bin/env bash
# The first install on a throwaway macOS runner (clean-install.yml). NEVER on a Mac you use: it moves Homebrew and Xcode away.
#   clean_install.sh <app zip> <app/Tools/clean_install_ui.swift, built> <folder for screenshots and logs>
set -euo pipefail
[ "${GITHUB_ACTIONS:-}" = true ] && [ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only on a GitHub-hosted runner" >&2; exit 2; }
zip=$1 tool=$2 shots=$3 token=$GH_TOKEN
unset GH_TOKEN
mkdir -p "$shots"
sw_vers

echo "::group::Take away what a new Mac doesn't have"
off=/opt/off
sudo mkdir -p "$off"
for p in /opt/homebrew /Library/Developer/CommandLineTools /Library/Frameworks/Python.framework /Applications/Xcode*.app \
         ~/.local ~/.cargo ~/.claude ~/.config/gh ~/.zprofile ~/.zshrc ~/.bash_profile ~/.bashrc ~/.profile; do
  if [ -e "$p" ] || [ -L "$p" ]; then sudo mv "$p" "$off/$(echo "$p" | tr / _)"; fi
done
sudo mv /usr/local/bin "$off/usr_local_bin"; sudo mkdir -p /usr/local/bin
sudo rm -f /var/db/xcode_select_link
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
for t in brew tmux wt gh glab claude codex; do ! command -v "$t" || { echo "::error::$t is still there"; exit 1; }; done
! xcode-select -p || { echo "::error::still has developer tools"; exit 1; }
echo "::endgroup::"

shot() { screencapture -x "$shots/$1.png" || true; }
fail() { echo "::error::$1"; shot failed; ps -axo pid,ppid,lstart,command | grep -v '/System/' || true; cp ~/Library/Logs/Greenlight/app.jsonl "$shots/" 2>/dev/null || true; ui texts || true; exit 1; }
ui() { "$tool" "$@"; }  # clean_install_ui.swift: texts, click NAME, front, main
wait_for() {  # wait_for SECS WHAT COMMAND…
  local secs=$1 what=$2; shift 2
  for _ in $(seq "$secs"); do if "$@" >/dev/null 2>&1; then return 0; fi; sleep 1; done
  fail "never: $what"
}
ready() { ui texts | grep -q "$1"; }
no_dialog() { if pgrep -fl 'Install Command Line Developer Tools'; then fail "Apple's developer tools dialog is up $1"; fi; }

# From Downloads first (browser quarantine needs a signed, notarized build)
no_dialog "before Greenlight starts"
mkdir -p ~/Downloads
ditto -x -k "$zip" ~/Downloads
open -n ~/Downloads/Greenlight.app
wait_for 60 "the ask to move out of Downloads" ready "Move Greenlight to Applications"
shot 1-downloads
ui front || fail "setup is hidden at launch"
ui click "Quit Greenlight"
wait_for 20 "it quits" bash -c '! pgrep -x Greenlight'
no_dialog "after the first launch"
mv ~/Downloads/Greenlight.app /Applications/

open /Applications/Greenlight.app
wait_for 60 "the setup window" ready "Set up this Mac"
wait_for 60 "what's missing" ui click "Copy"
sleep 3; shot 2-missing
ui front || fail "setup is hidden"
no_dialog "behind setup"
pbpaste > "$shots/command.txt"; cat "$shots/command.txt"
for want in Homebrew worktrunk claude.ai "gh auth login"; do grep -q "$want" "$shots/command.txt" || fail "the command has no $want"; done
if ui click "Install Greenlight"; then fail "it offers to install without a Python"; fi

# Run exactly that, but for the two places that wait for a person: Homebrew's RETURN, and the browser sign-in at the end
sed -e '$d' "$shots/command.txt" | sed -e '$s/ &&$//' > "$shots/run.sh"
start=$(date +%s)
NONINTERACTIVE=1 /bin/zsh -l "$shots/run.sh" 2>&1 | tail -40
echo "the commands took $(( $(date +%s) - start )) s"
cli=$(sed -n '$s/ auth login$//p' "$shots/command.txt")
printf '%s' "$token" | "$cli" auth login --with-token

open -a Finder; sleep 3; open /Applications/Greenlight.app  # coming back checks again
sleep 3; ui front || fail "setup is hidden when you come back"
wait_for 60 "Install after the commands" ui click "Install Greenlight"
shot 3-installing
wait_for 180 "installed" ready "Greenlight is installed"
shot 4-installed
[ -L ~/.claude/skills/greenlight ] && [ -f ~/.claude/skills/greenlight/scripts/greenlight.py ] || fail "no skill link"
[ -f ~/.greenlight/last.json ] || fail "no first scan"
old=$(pgrep -x Greenlight)
ui click "Reopen Greenlight"
# shellcheck disable=SC2016
wait_for 60 "a new Greenlight" bash -c 'p=$(pgrep -x Greenlight) && [ "$p" != "'"$old"'" ]'
wait_for 60 "the dashboard's stream" pgrep -f 'dash.py stream'
sleep 10; shot 5-dashboard
main=$(ui main) || true; [[ $main == "Greenlight · "* ]] || fail "it reopened on '$main', not the dashboard"
if ready "Set up this Mac"; then fail "setup is back after the install"; fi
cp ~/Library/Logs/Greenlight/app.jsonl "$shots/" 2>/dev/null || true
py=/opt/homebrew/bin/python3
"$py" ~/.claude/skills/greenlight/scripts/diag.py errors --since 1h > "$shots/errors.json"; head -60 "$shots/errors.json"
"$py" ~/.claude/skills/greenlight/scripts/update.py status
