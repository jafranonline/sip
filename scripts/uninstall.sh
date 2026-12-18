#!/bin/sh
# Remove Sip agents, hooks and statusline, and resume anything paused.
set -eu
root="$(cd "$(dirname "$0")/.." && pwd)"
for py in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    [ -x "$py" ] && break
done
"$py" "$root/core/sip.py" uninstall
