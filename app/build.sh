#!/usr/bin/env bash
# Build and install ~/Applications/Greenlight.app. Notifications need a real (ad-hoc signed) bundle.
# GREENLIGHT_APP=greenlight-<workspace> builds a copy under that name with its own bundle id (so its own settings), and
# GREENLIGHT_DEV=<dir> makes it a dev copy (scripts/dev.py): unoptimized, as that halves the build, and told where its live pages are.
set -euo pipefail
cd "$(dirname "$0")"
name=${GREENLIGHT_APP:-Greenlight} dev=${GREENLIGHT_DEV:-}
case "$name" in
  ''|*[!A-Za-z0-9._-]*|.*|-*) echo "build.sh: error: invalid GREENLIGHT_APP: $name" >&2; exit 1 ;;
esac
[ "${#name}" -le 61 ] || { echo "build.sh: error: GREENLIGHT_APP too long" >&2; exit 1; }
id=dev.greenlight.app
[ "$name" = Greenlight ] || id=$id.$(printf %s "${name#greenlight-}" | tr -c 'A-Za-z0-9-' -)
dest=~/Applications/$name.app
# Built and signed aside, then moved in: a failed build (or signing) leaves the installed app as it was, and a running one
# keeps its binary. Staged in a hidden folder in your home, not ~/Applications: on the same volume, so the move is a rename, but
# a build killed mid-way (dev.py's timeout) leaves no second signed copy where LaunchServices looks. Its folder is named for its
# process, and swept once that's gone (not by age: a build can wait on codesign's prompt for as long as you leave it).
for f in ~/.greenlight-stage.*.*; do p=${f#"$HOME"/.greenlight-stage.}; p=${p%%.*}
  [ -d "$f" ] && [ -n "$p" ] && ! kill -0 "$p" 2>/dev/null && rm -rf "$f" || true
done
find ~ -maxdepth 1 -name '.greenlight-stage.??????' -mmin +60 -exec rm -rf {} + 2>/dev/null || true  # this PR's earlier naming, without the pid
mkdir -p ~/Applications; stage=$(mktemp -d ~/.greenlight-stage.$$.XXXXXX) app=$stage/$name.app
bin=$(mktemp -t greenlight-build)
t=""
trap 'rm -rf "$bin" "$bin.dSYM" "$stage" ${t:+"$t"}' EXIT
# The signer first: a cert that can't sign fails the build in a second, not after the compile.
# Ad-hoc signing changes the app's identity every build, so macOS asks for the mic and speech again. Without an Apple
# Development cert (below), a self-signed "Greenlight Dev" one keeps those, though not the Keychain keys. It lives in its own
# keychain (password in a 0600 file), because codesign can't use a key in the login keychain over ssh (errSecInternalComponent).
# GREENLIGHT_SIGN=auto|apple|self-signed|adhoc controls code signing (default: auto).
sign_mode=${GREENLIGHT_SIGN:-auto}
case "$sign_mode" in
  auto|apple|self-signed|adhoc) ;;
  *) echo "build.sh: error: invalid GREENLIGHT_SIGN: $sign_mode (expected auto|apple|self-signed|adhoc)" >&2; exit 1 ;;
esac
d=~/.config/greenlight kc=~/.config/greenlight/signing.keychain-db
devid="" apple="" cn="" team=""
if [ "$sign_mode" = auto ] || [ "$sign_mode" = apple ]; then
  line=$(security find-identity -v -p codesigning | grep '"Apple Development: ' | sort -t'"' -k2 | head -1 || true)
  if [ -z "$line" ] && security find-identity -p codesigning | grep '"Apple Development: ' >/dev/null; then
    if [ "$sign_mode" = apple ]; then
      echo "build.sh: error: your Apple Development cert isn't valid: renew it if it expired (Xcode → Settings → Accounts → Manage Certificates), install Apple's WWDR intermediate if it's missing, or set GREENLIGHT_SIGN=self-signed" >&2; exit 1
    fi
    echo "build.sh: warning: Apple Development cert is expired or invalid; falling back to Greenlight Dev (set GREENLIGHT_SIGN=apple to require it)" >&2
  elif [ -z "$line" ] && [ "$sign_mode" = apple ]; then
    echo "build.sh: error: GREENLIGHT_SIGN=apple requires a valid Apple Development certificate (none found; set GREENLIGHT_SIGN=self-signed or adhoc)" >&2; exit 1
  fi
  apple=$(printf %s "$line" | awk '{print $2}') cn=$(printf %s "$line" | cut -d'"' -f2)
  team=$([ -n "$apple" ] && security find-certificate -a -Z -p | awk -v h="$apple" '/^SHA-1 hash:/{on=($3==h)} on; /END CERTIFICATE/{on=0}' |
    openssl x509 -noout -subject 2>/dev/null | sed -n 's/.*OU *= *\([A-Z0-9]\{10\}\).*/\1/p' || true)
  if [ -n "$apple" ] && [ -z "$team" ]; then echo "build.sh: error: couldn't read the team (OU) from \"$cn\"" >&2; exit 1; fi
fi
if [ "$sign_mode" = self-signed ] || { [ "$sign_mode" = auto ] && [ -z "$apple" ]; }; then
  if [ ! -f "$kc" ]; then
    (umask 077; mkdir -p "$d"; openssl rand -hex 16 > "$d/signing.pass"); t=$(umask 077; mktemp -d)
    security create-keychain -p "$(cat "$d/signing.pass")" "$kc" && security set-keychain-settings "$kc"
    openssl req -x509 -newkey rsa:2048 -nodes -keyout "$t/k" -out "$t/c" -days 3650 -subj "/CN=Greenlight Dev" -addext basicConstraints=critical,CA:false \
      -addext keyUsage=critical,digitalSignature -addext extendedKeyUsage=critical,codeSigning 2>/dev/null
    openssl pkcs12 -export -legacy -inkey "$t/k" -in "$t/c" -out "$t/p.p12" -passout pass:x 2>/dev/null || openssl pkcs12 -export -inkey "$t/k" -in "$t/c" -out "$t/p.p12" -passout pass:x
    security unlock-keychain -p "$(cat "$d/signing.pass")" "$kc" && security import "$t/p.p12" -k "$kc" -P x -T /usr/bin/codesign >/dev/null; rm -rf "$t"; t=""
    security set-key-partition-list -S apple-tool:,apple:,codesign: -s -k "$(cat "$d/signing.pass")" "$kc" >/dev/null
  fi
  security unlock-keychain -p "$(cat "$d/signing.pass")" "$kc"
  # codesign only finds identities in keychains on the search list (--keychain alone says "no identity found"): add it once, keeping the rest
  kcs=(); while IFS= read -r l; do l=${l#*\"}; kcs+=("${l%\"}"); done < <(security list-keychains -d user)
  case " ${kcs[*]:-} " in *" $kc "*) ;; *) security list-keychains -d user -s ${kcs[@]+"${kcs[@]}"} "$kc" ;; esac
  devid=$(security find-identity -p codesigning "$kc" | awk '/"Greenlight Dev"/{print $2; exit}')
fi
# The macOS 27 SDK's @State is a macro from SwiftUIMacros, a plugin only Xcode ships: build with the active Xcode toolchain
# (xcode-select -p, else /Applications/Xcode.app/Contents/Developer), else Command Line Tools with an SDK sdk.sh picks.
sel=$(xcode-select -p 2>/dev/null || true)
tc=""
for cand in "$sel" /Applications/Xcode.app/Contents/Developer; do
  if [ -n "$cand" ] && [ -e "$cand/Platforms/MacOSX.platform/Developer/usr/lib/swift/host/plugins/libSwiftUIMacros.dylib" ] &&
     sdk=$(env -u SDKROOT DEVELOPER_DIR="$cand" xcrun --sdk macosx --show-sdk-path 2>/dev/null) && [ -n "$sdk" ]; then
    tc=$cand; SDKROOT=$sdk; export SDKROOT; break
  fi
done
if [ -z "$tc" ]; then
  tc=/Library/Developer/CommandLineTools; SDKROOT=$(./sdk.sh); export SDKROOT
fi
# Production builds compile ONLY Sources/*.swift without -DGREENLIGHT_TESTS so Tests/*.swift never ships in Greenlight.app.
# Dev builds (GREENLIGHT_DEV) add -g (and get-task-allow below) so `sample`, `xctrace`, and `scripts/prof.py app` get full Swift frames without shipping local paths or larger binaries in release builds.
swift_args=(-O)
[ -n "$dev" ] && swift_args=(-g -Onone)
echo "Compiling $name: this can take a few minutes…"
DEVELOPER_DIR="$tc" swiftc "${swift_args[@]}" Sources/*.swift -o "$bin"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$app/Contents/Helpers"
mv "$bin" "$app/Contents/MacOS/$name"
if [ -f Tools/gl-sim.swift ]; then
  DEVELOPER_DIR="$tc" swiftc "$([ -n "$dev" ] && echo -Onone || echo -O)" Tools/gl-sim.swift -o "$app/Contents/Helpers/gl-sim"
fi
ver=$(git rev-parse --short HEAD 2>/dev/null || echo unknown)
# shellcheck source=app/bundle.sh
. ./bundle.sh  # the Info.plist and resources a release (release.sh) has too
gl_plist "$app/Contents/Info.plist" "$id" "$name" 1.0 "$ver" "$dev"
gl_resources "$app"
gl_sign_helper() {
  local helper="$app/Contents/Helpers/gl-sim"
  [ -f "$helper" ] || return 0
  if [ -n "$team" ]; then
    codesign -fs "$apple" --timestamp=none "$helper"
  elif [ -z "$devid" ]; then
    codesign -fs - "$helper"
  else
    codesign -fs "$devid" --keychain "$kc" "$helper" || codesign -fs - "$helper"
  fi
}
gl_sign_helper
ent_args=()
if [ -n "$dev" ]; then
  cat > "$stage/dev.entitlements" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict><key>com.apple.security.get-task-allow</key><true/></dict></plist>
PLIST
  ent_args=(--entitlements "$stage/dev.entitlements")
fi
if [ -n "$team" ] && codesign -fs "$apple" --timestamp=none ${ent_args[@]+"${ent_args[@]}"} -r="designated => anchor apple generic and certificate leaf[subject.OU] = \"$team\" and certificate leaf[subject.CN] = \"$cn\"" "$app"; then :
elif [ -n "$apple" ]; then
  # not Greenlight Dev instead: a build signed by the other one has a requirement your mic, speech and Keychain grants don't match
  echo "build.sh: error: signing with \"$cn\" failed: unlock the login keychain (it is locked over ssh), or click Always Allow when codesign asks on the Mac's screen, then build again" >&2; exit 1
elif [ -z "$devid" ]; then
  echo "build.sh: no signing cert; signing ad hoc (macOS will ask for the mic, speech and Keychain again)" >&2; codesign -fs - ${ent_args[@]+"${ent_args[@]}"} "$app"
else
  codesign -fs "$devid" --keychain "$kc" ${ent_args[@]+"${ent_args[@]}"} "$app" ||
    { echo "build.sh: signing with Greenlight Dev failed; signing ad hoc (macOS will ask for the mic, speech and Keychain again)" >&2; codesign -fs - ${ent_args[@]+"${ent_args[@]}"} "$app"; }
fi
# The old one goes with the staging folder, or back if the new one can't go in (unless another build put its own there meanwhile)
[ ! -e "$dest" ] || mv "$dest" "$stage/old.app"
if [ -e "$dest" ] || ! mv "$app" "$dest"; then
  [ -e "$dest" ] || [ ! -e "$stage/old.app" ] || mv "$stage/old.app" "$dest" || true; echo "build.sh: error: couldn't move the new $name.app into ~/Applications" >&2; exit 1
fi
# mv puts it inside a folder that turned up after the check (a build racing this one): take it out, leaving theirs
if [ -e "$dest/$name.app" ]; then rm -rf "$dest/$name.app"; echo "build.sh: error: another build installed $name.app meanwhile" >&2; exit 1; fi
app=$dest
# re-register so Finder/Dock pick up icon changes instead of a cached blank one
touch "$app"; /System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$app"
echo "$app"
