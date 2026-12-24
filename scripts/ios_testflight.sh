#!/usr/bin/env bash
# Archives the iPhone app and uploads it to TestFlight, for your own team only. docs/iphone.md › TestFlight has what Apple needs first.
#   scripts/ios_testflight.sh            build and upload
#   scripts/ios_testflight.sh --check    build an unsigned archive and look for what Apple refuses, uploading nothing
set -euo pipefail
case "$#:${1:-}" in 0: | 1:--check) ;; *) echo "usage: ios_testflight.sh [--check]" >&2; exit 2 ;; esac  # never upload on a typo
cd "$(dirname "$0")/../ios"
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT
archive="$out/Greenlight.xcarchive"
app="$archive/Products/Applications/Greenlight.app"
build=(xcodebuild archive -quiet -project Greenlight.xcodeproj -scheme Greenlight -configuration Release
  -destination "generic/platform=iOS" -archivePath "$archive" -derivedDataPath "$out/dd"
  "CURRENT_PROJECT_VERSION=$(date -u +%Y%m%d%H%M)")  # Apple refuses a build number it has seen

plist() { /usr/libexec/PlistBuddy -c "Print :$2" "$1/Info.plist"; }
fail() { echo "$*" >&2; exit 1; }

check() {
  local b
  for b in "$app" "$app"/PlugIns/*.appex; do
    [[ $(plist "$b" UIDeviceFamily | tr -dc 0-9) == 1 ]] || fail "${b##*/} isn't built for iPhone only."
    [[ $(plist "$b" CFBundleVersion) == $(plist "$app" CFBundleVersion) ]] || fail "${b##*/} has another build number than the app."
  done
  [[ -f "$app/PrivacyInfo.xcprivacy" ]] || fail "The app has no privacy manifest."
}

xcodegen generate --quiet
if [[ "${1:-}" == --check ]]; then
  "${build[@]}" CODE_SIGNING_ALLOWED=NO
  check
  echo "The archive is fine. Nothing was uploaded."
  exit
fi

settings=$(xcodebuild -showBuildSettings -project Greenlight.xcodeproj -target Greenlight 2>/dev/null)
grep -q ' DEVELOPMENT_TEAM = .' <<<"$settings" || fail "Put DEVELOPMENT_TEAM = <your team ID> in ios/Config/Local.xcconfig first."
"${build[@]}" -allowProvisioningUpdates
check
cat >"$out/export.plist" <<'P'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>method</key><string>app-store-connect</string>
  <key>destination</key><string>upload</string>
  <key>testFlightInternalTestingOnly</key><true/>
</dict></plist>
P
xcodebuild -exportArchive -archivePath "$archive" -exportPath "$out/export" -exportOptionsPlist "$out/export.plist" -allowProvisioningUpdates
echo "Uploaded build $(plist "$app" CFBundleVersion). Apple works on it for a few minutes before TestFlight shows it."
