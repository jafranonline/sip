#!/bin/sh
# Build Sip.app into ../build. Then run claude-usage/usage_guard.py install to (re)load it.
set -eu
cd "$(dirname "$0")"
app=../build/Sip.app
rm -rf "$app"
mkdir -p "$app/Contents/MacOS"
cp Info.plist "$app/Contents/Info.plist"
swiftc -O -parse-as-library -target arm64-apple-macos14 Sip.swift -o "$app/Contents/MacOS/Sip"
codesign --force --sign - "$app"
echo "built $app"
