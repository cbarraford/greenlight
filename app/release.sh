#!/usr/bin/env bash
# Build a release Greenlight.app and zip it (docs/RELEASING.md). Not your own build (that's build.sh): nothing is installed.
#   app/release.sh <version> <short version> <build> <backend .tar.gz> <out dir>
# Signing, from the environment:
#   GREENLIGHT_SIGN_ID   a "Developer ID Application: …" identity (with GREENLIGHT_KEYCHAIN, the keychain that holds it):
#                        hardened runtime and a secure timestamp, as notarization needs. Unset: ad hoc, and the feed says so.
#   GREENLIGHT_NOTARY_KEY, GREENLIGHT_NOTARY_KEY_ID, GREENLIGHT_NOTARY_ISSUER   an App Store Connect API key (.p8): notarize
#                        and staple. Unset: not notarized.
# Prints one JSON line: {zip, signing, notarized}.
set -euo pipefail
[ $# -eq 5 ] || { echo "usage: app/release.sh <version> <short> <build> <backend.tar.gz> <out dir>" >&2; exit 2; }
ver=$1 short=$2 build=$3 backend=$4 out=$5
case "$backend" in /*) ;; *) backend=$PWD/$backend ;; esac
case "$out" in /*) ;; *) out=$PWD/$out ;; esac
cd "$(dirname "$0")"
case "$ver" in ''|*[!A-Za-z0-9._+-]*|[!A-Za-z0-9]*) echo "release.sh: bad version: $ver" >&2; exit 2 ;; esac
case "$short" in ''|*[!0-9.]*) echo "release.sh: bad short version: $short" >&2; exit 2 ;; esac
case "$build" in ''|*[!0-9]*) echo "release.sh: bad build: $build" >&2; exit 2 ;; esac
[ -f "$backend" ] || { echo "release.sh: no backend at $backend" >&2; exit 2; }
min_macos=15.0  # scripts/release.py's MIN_MACOS matches; release-check.yml opens the app on macOS 15
# Not build.sh's dev.greenlight.app: a self-built app is another app to macOS, and the updater never replaces it. Never change
# this one: people's settings, permissions and Keychain items are filed under it.
name=Greenlight id=io.github.cbarraford.greenlight
mkdir -p "$out"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
app=$work/$name.app
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$app/Contents/Helpers"
# The macOS 27 SDK's @State is a macro from SwiftUIMacros, a plugin only Xcode ships: build with Xcode's toolchain when it has it
# (as the Makefile does), else the Command Line Tools with an SDK sdk.sh picks.
tc=/Applications/Xcode.app/Contents/Developer
if [ -e "$tc/Platforms/MacOSX.platform/Developer/usr/lib/swift/host/plugins/libSwiftUIMacros.dylib" ] &&
   sdk=$(env -u SDKROOT DEVELOPER_DIR="$tc" xcrun --sdk macosx --show-sdk-path 2>/dev/null) && [ -n "$sdk" ]; then
  SDKROOT=$sdk; export SDKROOT
else
  tc=/Library/Developer/CommandLineTools; SDKROOT=$(./sdk.sh); export SDKROOT
fi
# Apple silicon only
DEVELOPER_DIR="$tc" swiftc -O -target "arm64-apple-macos$min_macos" Sources/*.swift -o "$app/Contents/MacOS/$name"
DEVELOPER_DIR="$tc" swiftc -O -target "arm64-apple-macos$min_macos" Tools/gl-sim.swift -o "$app/Contents/Helpers/gl-sim"
# shellcheck source=app/bundle.sh
. ./bundle.sh
gl_plist "$app/Contents/Info.plist" "$id" "$name" "$short" "$build" "" "$min_macos"
gl_resources "$app"
cp "$backend" "$app/Contents/Resources/backend.tar.gz"  # installed where greenlight runs (scripts/update.py install)
printf '%s\n' "$ver" > "$app/Contents/Resources/VERSION"

# The only entitlement under the hardened runtime: the mic (voice mode). Keychain items and child processes need none.
cat > "$work/entitlements.plist" <<'XML'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict><key>com.apple.security.device.audio-input</key><true/></dict></plist>
XML
signing=adhoc notarized=false
# Inside out: the helper first (it needs no entitlement), then the app, whose signature covers it
if [ -n "${GREENLIGHT_SIGN_ID:-}" ]; then
  codesign --force --options runtime --timestamp --identifier "$id.gl-sim" \
    ${GREENLIGHT_KEYCHAIN:+--keychain "$GREENLIGHT_KEYCHAIN"} --sign "$GREENLIGHT_SIGN_ID" "$app/Contents/Helpers/gl-sim"
  codesign --force --options runtime --timestamp --entitlements "$work/entitlements.plist" \
    ${GREENLIGHT_KEYCHAIN:+--keychain "$GREENLIGHT_KEYCHAIN"} --sign "$GREENLIGHT_SIGN_ID" "$app"
  signing=developer_id
else
  echo "release.sh: no GREENLIGHT_SIGN_ID: signing ad hoc (macOS warns on first open, and asks for the mic again after updates)" >&2
  codesign --force --options runtime --identifier "$id.gl-sim" --sign - "$app/Contents/Helpers/gl-sim"
  codesign --force --options runtime --entitlements "$work/entitlements.plist" --sign - "$app"
fi
codesign --verify --strict --deep "$app"

zip=$out/$name-$ver.zip
rm -f "$zip"
ditto -c -k --keepParent "$app" "$zip"  # ditto keeps the signature's extended attributes; zip(1) doesn't
if [ "$signing" = developer_id ] && [ -n "${GREENLIGHT_NOTARY_KEY:-}" ]; then
  xcrun notarytool submit "$zip" --key "$GREENLIGHT_NOTARY_KEY" --key-id "$GREENLIGHT_NOTARY_KEY_ID" \
    --issuer "$GREENLIGHT_NOTARY_ISSUER" --wait --timeout 30m
  xcrun stapler staple "$app"  # the ticket goes in the app, so it opens offline: zip it again
  rm -f "$zip"
  ditto -c -k --keepParent "$app" "$zip"
  spctl --assess --type execute "$app"
  notarized=true
fi
printf '{"zip": "%s", "signing": "%s", "notarized": %s}\n' "$zip" "$signing" "$notarized"
