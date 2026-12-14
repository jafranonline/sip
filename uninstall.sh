#!/bin/sh
# Remove Velocity's agents and the Claude Code pause hook, and resume anything paused.
set -eu
cd "$(dirname "$0")"
/usr/bin/python3 claude-usage/usage_guard.py uninstall
