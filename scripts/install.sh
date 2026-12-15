#!/bin/sh
# Build Sip.app, then install agents, hooks and statusline.
set -eu
root="$(cd "$(dirname "$0")/.." && pwd)"
"$root/scripts/build.sh"
/usr/bin/python3 "$root/core/sip.py" install
