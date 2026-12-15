#!/bin/sh
# Claude Code hook (UserPromptSubmit, PreToolUse): refuse work while Sip has paused this account.
# Usage: pause_gate.sh <account>
# Hooks written by an older install pass no account; stay silent until scripts/install.sh rewrites them.
[ -n "${1:-}" ] || exit 0
flag="$HOME/Library/Application Support/Sip/state/$1/pause.json"
[ -f "$flag" ] || exit 0
until=$(/usr/bin/sed -n 's/.*"until_local": *"\([^"]*\)".*/\1/p' "$flag")
echo "Sip: Claude usage limit reached. Paused until ${until:-the reset} so no usage credits are spent. Turn on \"Allow usage credits\" in the Sip menu to continue now." >&2
exit 2
