# Velocity

Shareable macOS menu bar app plus modules for Claude Code developers (and later other automation tools). No user-specific paths in code: everything resolves from the repo location; per-user settings live in gitignored `claude-usage/config.json`.

- `install.sh` / `uninstall.sh` - build the app, install or remove agents and the Claude Code pause hook.
- `app/` - `Velocity.swift` (AppKit `NSStatusItem`), `Info.plist`, `build.sh` -> `build/Velocity.app`. Finds modules relative to the bundle.
- `claude-usage/` - module 1.
  - `usage_guard.py` - `start` | `check` (every 60 s, fetches when due: 5 min, 1 min at 90%+/paused) | `refresh` | `install` | `uninstall`. Alerts, credit guard (pause = SIGSTOP matching `claude` processes + `pause.json` flag; auto-resume at reset or when credits allowed).
  - `hook.sh` - UserPromptSubmit/PreToolUse gate, exits 2 while `pause.json` exists.
  - `config.example.json` -> `config.json` (gitignored). Runtime: `usage.json`, `pause.json`, `state.json`, `logs/`.
- `README.md` - install guide. `.private/plans/` - local plans (gitignored, not published).

LaunchAgents: `dev.velocity.{app,claude-check,claude-start}`. Process match: `CLAUDE_CONFIG_DIR` in process env equals `claude_config_dir` (absent = `~/.claude`).
