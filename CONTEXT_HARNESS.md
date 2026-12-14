# Sip

Shareable macOS menu bar app plus modules for Claude Code developers. No user-specific paths in code: everything resolves from the repo location; per-user settings live in gitignored `claude-usage/config.json`.

- `install.sh` / `uninstall.sh` - build the app, install or remove agents, hooks and statusline.
- `app/` - `Sip.swift` (AppKit `NSStatusItem`, one block per account), `Info.plist`, `build.sh` -> `build/Sip.app`. Finds modules relative to the bundle.
- `claude-usage/` - module 1.
  - `usage_guard.py` - `start <account>` | `check` (every 60 s, per account fetches when due: 5 min, 1 min at 90%+/paused) | `refresh` | `schedule` (rewrites start agents only) | `install` | `uninstall`. Alerts, credit guard (pause = SIGSTOP matching `claude` processes + `pause.json` flag; auto-resume at reset or when credits allowed). Migrates an old single-account config on first load.
  - `hook.sh <account>` - UserPromptSubmit/PreToolUse gate, exits 2 while `state/<account>/pause.json` exists.
  - `statusline.py` - Claude Code statusLine: context tokens, 5-hour and weekly usage.
  - `context_hook.py <account>` - UserPromptSubmit nudges, never blocks: `/clear` hint after a `git commit|push` in the last turn once context >= `clear_hint_tokens` (once per commit), else `/compact` past `context_warn_tokens` (once per 40k band).
  - `subagent_guard.py <account>` - PreToolUse `Agent` hook: adds `model` from `token_assist.subagent_route` when the subagent names none. Registered unless `subagent_guard` is false.
  - `config.example.json` -> `config.json` (gitignored): `accounts` list (optional `auto_compact_window` per account), `check_interval_minutes`, `token_assist`.
  - Runtime (gitignored): `state/<account>/{usage,pause,state,context,auto_compact}.json`, `logs/guard.log` (every line carries `account=`).
- `README.md` - install guide. `.private/plans/` - local plans (not published).

LaunchAgents: `dev.sip.{app,check}` and `dev.sip.start.<account>`; install also removes any `dev.velocity.*`. Process match: `CLAUDE_CONFIG_DIR` in process env equals the account's `claude_config_dir` (absent = `~/.claude`).
