#!/bin/sh
# Build Sip.app into <repo>/build. Then run scripts/install.sh to (re)load it.
set -eu
root="$(cd "$(dirname "$0")/.." && pwd)"
app="$root/build/Sip.app"
rm -rf "$app"
mkdir -p "$app/Contents/MacOS"
cp "$root/app/Info.plist" "$app/Contents/Info.plist"
swiftc -O -parse-as-library -target arm64-apple-macos14 "$root/app/Sip.swift" -o "$app/Contents/MacOS/Sip"
codesign --force --sign - "$app"
echo "built $app"
