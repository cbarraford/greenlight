#!/usr/bin/env bash
# Prints the macOS SDK that Command Line Tools swiftc should build Greenlight with (build.sh, release.sh, the Makefile), when
# they don't build with Xcode.
# Some CLT SDKs declare SwiftUI's @State as a macro from SwiftUIMacros, a compiler plugin the CLT don't ship ("plugin for
# module 'SwiftUIMacros' not found" on every @State). Then this picks the newest installed SDK that needs no such plugin.
# SDKROOT set: that, unchanged. GREENLIGHT_CLT: the CLT folder (tests).
set -euo pipefail
[ -z "${SDKROOT:-}" ] || { printf '%s\n' "$SDKROOT"; exit 0; }
clt=${GREENLIGHT_CLT:-/Library/Developer/CommandLineTools}
default=$clt/SDKs/MacOSX.sdk
# The plugin may be in the toolchain or the SDK: if it's there, any SDK works
plugin() { local d; for d in "$clt/usr/lib/swift/host/plugins" "$1/usr/lib/swift/host/plugins"; do compgen -G "$d/libSwiftUIMacros*" >/dev/null && return 0; done; return 1; }
needs_plugin() { grep -rqs 'macro State()' "$1/System/Library/Frameworks/SwiftUI.framework/Modules"; }
usable() { ! needs_plugin "$1" || plugin "$1"; }
if usable "$default"; then printf '%s\n' "$default"; exit 0; fi
while IFS= read -r sdk; do
  if usable "$sdk"; then
    echo "sdk.sh: $(basename "$default") needs SwiftUI's macro plugin, which the Command Line Tools lack: building with $(basename "$sdk")" >&2
    printf '%s\n' "$sdk"; exit 0
  fi
done < <(find "$clt/SDKs" -maxdepth 1 -name 'MacOSX[0-9]*.sdk' 2>/dev/null | sed 's|.*/MacOSX||; s|\.sdk$||' | sort -t. -k1,1nr -k2,2nr | sed "s|^|$clt/SDKs/MacOSX|; s|$|.sdk|")
echo "sdk.sh: warning: no installed SDK builds SwiftUI's @State without the SwiftUIMacros plugin: install Xcode, or an older Command Line Tools" >&2
printf '%s\n' "$default"
