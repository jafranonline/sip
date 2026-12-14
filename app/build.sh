#!/bin/sh
# Build Velocity.app into ../build. Then run claude-usage/usage_guard.py install to (re)load it.
set -eu
cd "$(dirname "$0")"
app=../build/Velocity.app
rm -rf "$app"
mkdir -p "$app/Contents/MacOS"
cp Info.plist "$app/Contents/Info.plist"
swiftc -O -parse-as-library -target arm64-apple-macos14 Velocity.swift -o "$app/Contents/MacOS/Velocity"
codesign --force --sign - "$app"
echo "built $app"
