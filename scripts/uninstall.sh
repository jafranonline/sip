#!/bin/sh
# Remove Sip agents, hooks and statusline, and resume anything paused.
set -eu
cd "$(dirname "$0")"
/usr/bin/python3 claude-usage/usage_guard.py uninstall
