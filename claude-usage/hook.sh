#!/bin/sh
# Claude Code hook (UserPromptSubmit, PreToolUse): refuse work while Velocity has paused this account.
flag="$(dirname "$0")/pause.json"
[ -f "$flag" ] || exit 0
until=$(/usr/bin/sed -n 's/.*"until_local": *"\([^"]*\)".*/\1/p' "$flag")
echo "Velocity: Claude usage limit reached. Paused until ${until:-the reset} so no usage credits are spent. Turn on \"Allow usage credits\" in the Velocity menu to continue now." >&2
exit 2
