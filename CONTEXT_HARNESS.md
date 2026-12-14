# Sip

Shareable macOS menu bar app plus modules for Claude Code developers. No user-specific paths in code: everything resolves from the repo location; per-user settings live in gitignored `claude-usage/config.json`.

- `install.sh` / `uninstall.sh` - build the app, install or remove agents, hooks and statusline.
- `app/` - `Sip.swift` (AppKit `NSStatusItem`, one block per account), `Info.plist`, `build.sh` -> `build/Sip.app`. Finds modules relative to the bundle.
- `claude-usage/` - module 1.
  - `usage_guard.py` - `start <account>` | `check` (every 60 s, per account fetches when due: 5 min, 1 min at 90%+/paused) | `refresh` | `schedule` (rewrites start agents only) | `install` | `uninstall`. Alerts, credit guard (pause = SIGSTOP matching `claude` processes + `pause.json` flag; auto-resume at reset or when credits allowed). Migrates an old single-account config on first load.
  - `hook.sh <account>` - UserPromptSubmit/PreToolUse gate, exits 2 while `state/<account>/pause.json` exists.
  - `statusline.py` - Claude Code statusLine: context tokens, 5-hour and weekly usage.
  - `context_hook.py <account>` - UserPromptSubmit nudges, never blocks: `/clear` hint after a `git commit|push` in the last turn once context >= `clear_hint_tokens` (once per commit), else `/compact` past `context_warn_tokens` (once per 40k band).
  - `config.example.json` -> `config.json` (gitignored): `accounts` list (optional `auto_compact_window` per account), `check_interval_minutes`, `token_assist` (`subagent_model` becomes `env.CLAUDE_CODE_SUBAGENT_MODEL` at install).
  - Runtime (gitignored): `state/<account>/{usage,pause,state,context,auto_compact,subagent_model}.json`, `logs/guard.log` (every line carries `account=`).
- `gateway/` - module 2, optional. `gateway.py serve|token`: localhost REST + SSE (`127.0.0.1:<gateway.port>`) that runs `claude -p --safe-mode` per request on a chosen account. Bearer token (`state/token`), origin allowlist, cwd under `allowed_roots`, per-account concurrency cap, timeout, refuses paused accounts. Imports `usage_guard` for config. `test_gateway.py` uses a fake `claude`. Agent `dev.sip.gateway` when `gateway.enabled`. Runtime (gitignored): `state/`, `logs/gateway.log`.
- `README.md` - install guide. `.private/plans/` - local plans (not published).

LaunchAgents: `dev.sip.{app,check}` and `dev.sip.start.<account>`; install also removes any `dev.velocity.*`. Process match: `CLAUDE_CONFIG_DIR` in process env equals the account's `claude_config_dir` (absent = `~/.claude`).
