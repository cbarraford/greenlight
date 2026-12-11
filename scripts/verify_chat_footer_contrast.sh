#!/usr/bin/env bash
# Run the native chat footer test under macOS Increase Contrast and restore the user's settings.
set -euo pipefail

if [[ "$(uname -s)" != Darwin ]]; then
    echo "Run this on the test Mac." >&2
    exit 2
fi

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
shots="${UITEST_SHOT_DIR:-$(mktemp -d "${TMPDIR:-/tmp}/gl-chat-contrast-XXXXXX")}"
slot_root="${GREENLIGHT_TRYOUT_SLOT_DIR:-$HOME/.greenlight-tryout/locks/gui}"
slot="$slot_root/slot-1.lock"
mkdir -p "$slot_root"
if ! mkdir "$slot" 2>/dev/null; then
    echo "The test Mac GUI slot is busy; rerun when its UI test finishes." >&2
    exit 2
fi
printf '{"pid":%s,"ts":%s,"label":"chat-footer-contrast"}\n' "$$" "$(date +%s)" > "$slot/meta.json"
contrast_before="$(defaults read com.apple.universalaccess increaseContrast 2>/dev/null || true)"
transparency_before="$(defaults read com.apple.universalaccess reduceTransparency 2>/dev/null || true)"

restore() {
    local prior_rc=$? restore_failed=0
    trap - EXIT
    if [[ -z "$contrast_before" ]]; then
        defaults delete com.apple.universalaccess increaseContrast >/dev/null 2>&1 ||
            [[ -z "$(defaults read com.apple.universalaccess increaseContrast 2>/dev/null || true)" ]] || restore_failed=1
    else
        defaults write com.apple.universalaccess increaseContrast -bool "$contrast_before" || restore_failed=1
    fi
    if [[ -z "$transparency_before" ]]; then
        defaults delete com.apple.universalaccess reduceTransparency >/dev/null 2>&1 ||
            [[ -z "$(defaults read com.apple.universalaccess reduceTransparency 2>/dev/null || true)" ]] || restore_failed=1
    else
        defaults write com.apple.universalaccess reduceTransparency -bool "$transparency_before" || restore_failed=1
    fi
    killall cfprefsd >/dev/null 2>&1 || true
    rm -f "$slot/meta.json"
    rmdir "$slot" || restore_failed=1
    if ((restore_failed)); then
        echo "Could not restore every macOS accessibility setting; check System Settings." >&2
        exit 1
    fi
    exit "$prior_rc"
}
trap restore EXIT

mkdir -p "$shots"
defaults write com.apple.universalaccess increaseContrast -bool true
defaults write com.apple.universalaccess reduceTransparency -bool true
killall cfprefsd >/dev/null 2>&1 || true

cd "$root"
if command -v uv >/dev/null 2>&1; then
    UITEST_REQUIRE_CONTRAST=1 UITEST_SHOT_DIR="$shots" uv run --no-project python tests/test_uitest_l1.py
else
    UITEST_REQUIRE_CONTRAST=1 UITEST_SHOT_DIR="$shots" python3 tests/test_uitest_l1.py
fi
echo "Native chat footer contrast screenshots: $shots"
