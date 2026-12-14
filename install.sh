#!/bin/sh
# Build Velocity.app and install the claude-usage module (agents + Claude Code pause hook).
set -eu
cd "$(dirname "$0")"
./app/build.sh
/usr/bin/python3 claude-usage/usage_guard.py install
