#!/bin/sh
# Build Sip.app, then install agents, hooks and statusline.
set -eu
root="$(cd "$(dirname "$0")/.." && pwd)"
"$root/scripts/build.sh"
for py in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    [ -x "$py" ] && break
done
"$py" "$root/core/sip.py" install
