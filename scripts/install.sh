#!/bin/sh
# Build Sip.app and install the claude-usage module (agents, hooks, statusline).
set -eu
cd "$(dirname "$0")"
./app/build.sh
/usr/bin/python3 claude-usage/usage_guard.py install
