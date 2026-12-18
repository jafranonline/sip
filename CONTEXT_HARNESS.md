# Sip

Shareable macOS menu bar app plus modules for Claude Code developers. The repo holds code only: code paths resolve from the repo location, user data lives under `~/Library`.

- `app/` - `Sip.swift` (AppKit `NSStatusItem`, one block per account), `Info.plist`. Built to `build/Sip.app` (gitignored); finds `core/sip.py` relative to the bundle.
- `core/`
  - `sip.py` - `start <account>` | `check` (every 60 s, per account fetches when due: 5 min, 3 min at 90%+/paused; failures back off 2-30 min or Retry-After, stored as `retry_at` in usage.json) | `refresh` (forced, exits 1 with the errors so the menu shows them) | `schedule` (rewrites start agents only) | `install` | `uninstall`. Alerts, credit guard (pause = SIGSTOP matching `claude` processes + `pause.json` flag; auto-resume at reset or when credits allowed). Migrates an old single-account config and the old `<repo>/claude-usage/` data folder (config, state, logs) into `~/Library` on first load.
  - `statusline.py` - Claude Code statusLine: context tokens, 5-hour and weekly usage.
  - `hooks/pause_gate.sh <account>` - UserPromptSubmit/PreToolUse gate, exits 2 while `state/<account>/pause.json` exists.
  - `hooks/context.py <account>` - UserPromptSubmit nudges, never blocks: `/clear` hint after a `git commit|push` in the last turn once context >= `clear_hint_tokens` (once per commit), else `/compact` past `context_warn_tokens` (once per 40k band).
  - `config.example.json` - copied to the data dir by `install`: `accounts` list (optional `auto_compact_window` per account), `check_interval_minutes`, `token_assist` (`subagent_model` becomes `env.CLAUDE_CODE_SUBAGENT_MODEL` at install).
- `scripts/` - `build.sh` (-> `build/Sip.app`), `install.sh` (build, then `core/sip.py install`), `uninstall.sh`. Work from any cwd.
- `README.md` - install guide; its illustrations are SVGs in `docs/images/`. `.private/plans/` - local plans (not published).

Data (outside the repo): `~/Library/Application Support/Sip/config.json`, `state/<account>/{usage,pause,state,context,auto_compact,subagent_model,samples}.json`; `~/Library/Logs/Sip/sip.log` (every line carries `account=` where one applies) and `launchd.log`.

Interpreter: first of `/opt/homebrew/bin/python3`, `/usr/local/bin/python3`, `/usr/bin/python3` (the last is the Xcode shim, dead after an Xcode update until the license is accepted); same list in `sip.py`, `Sip.swift`, `scripts/`.

LaunchAgents: `dev.sip.{app,check}` and `dev.sip.start.<account>`; install also removes any `dev.velocity.*`. Process match: `CLAUDE_CONFIG_DIR` in process env (absent = `~/.claude`) equals the account's `claude_config_dir` or one of its `shared_config_dirs` (other dirs signed in to the same login; they get the hooks only). The token is the freshest keychain entry of the account's dir and the default one.
