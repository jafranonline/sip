#!/bin/sh
# Remove Sip agents, hooks and statusline, and resume anything paused.
set -eu
root="$(cd "$(dirname "$0")/.." && pwd)"
/usr/bin/python3 "$root/core/sip.py" uninstall
