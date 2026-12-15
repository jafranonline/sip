# Sip

A small macOS menu bar app for developers using Claude Code on a Claude subscription. It shows usage for each of your accounts, starts your 5-hour sessions at times you choose, stops Claude Code at the plan limit so you don't spend usage credits, and helps you notice when a session's context gets expensive.

## What it does

- **Menu bar**: per account, a small ring that fills with session usage, then usage and time to reset. One account: `36% · 1h20`. Several: `P 36% · 1h20  O 5% · 2h10`. Turns red at 90% or when paused. The menu adds weekly usage, pace (`Pace 7%/h · limit at 18:10`), the last context tip, usage bars, a chart of session usage over the window, a Schedule submenu titled with the next auto-start (add or remove times, pause, start a session now) and a Settings submenu (usage credits switch per account, edit config, open log). It redraws as soon as new usage arrives and refreshes on wake.
- **Session start**: at each of an account's `start_times` it sends "hi" to Claude Code (Haiku, no tools, no CLAUDE.md or hooks, one-word reply, about 600 tokens) if no session is running, so the 5-hour window starts when you want it to.
- **High-usage alert**: a macOS notification once per window when the session passes `alert_percent` with enough time left.
- **Credit guard**: with "Allow usage credits" off, as soon as the 5-hour, weekly or a model-specific limit is reached, or credits start being spent, every Claude Code process on that account is frozen and new prompts are refused. Everything resumes on its own at the reset.
- **Token assist**: a Claude Code statusline (`ctx 84k/200k 42% · 5h 21% 2h49 · wk 71%`) and a one-line `/compact` suggestion once a session's context passes `context_warn_tokens`. No AI calls, nothing sent anywhere.

## Requirements

- macOS 14 or later, Apple Silicon
- Xcode Command Line Tools (`xcode-select --install`)
- Claude Code installed and signed in with a Claude subscription

## Install

```sh
git clone https://github.com/jafranonline/sip.git ~/Tools/sip
cd ~/Tools/sip
scripts/install.sh      # first run creates ~/Library/Application Support/Sip/config.json
$EDITOR ~/Library/Application\ Support/Sip/config.json
scripts/install.sh      # builds the app, loads the jobs, adds hooks and statusline
```

`scripts/uninstall.sh` removes the jobs, hooks and statusline and unfreezes anything paused.

After editing `config.json` later: changes to limits, alerts and `credits_allowed` apply on the next check. Start times are easiest to change from the Schedule submenu, which saves and reloads the schedule at once; after editing `start_times` by hand, add or remove any time in the menu or run `python3 core/sip.py schedule`. Adding or removing an account needs `scripts/install.sh`.

## Config (`~/Library/Application Support/Sip/config.json`)

```json
{
  "accounts": [
    { "name": "personal", "claude_config_dir": "~/.claude", "start_times": ["06:00", "11:00"],
      "credits_allowed": false, "alert_percent": 90, "alert_min_remaining_minutes": 60 },
    { "name": "office", "claude_config_dir": "~/.claude-office", "start_times": ["09:00"] }
  ],
  "check_interval_minutes": 5,
  "token_assist": { "context_warn_tokens": 120000 }
}
```

| Key | Meaning |
|---|---|
| `name` | Lowercase letters, digits, dashes. Unique. Names the account's state folder. |
| `claude_config_dir` | Claude Code config dir of the account (`CLAUDE_CONFIG_DIR`). |
| `start_times` | `HH:MM` list for session starts. Empty for none. |
| `credits_allowed` | `false`: the credit guard is active. The menu toggles this. |
| `schedule_paused` | `true`: scheduled starts are skipped; times are kept. The menu toggles this. |
| `alert_percent`, `alert_min_remaining_minutes` | High-usage alert threshold. |
| `check_interval_minutes` | Normal usage check interval. Drops to 1 minute at 90%+ and while paused. |
| `context_warn_tokens` | Context size where the statusline turns yellow and the `/compact` hint appears. |
| `clear_hint_tokens` | Context size from which a `/clear` hint follows a `git commit` or `git push` (default 80000). |
| `subagent_model` | `sonnet` (default), `haiku`, `opus`, `fable` or `null`. Install sets `env.CLAUDE_CODE_SUBAGENT_MODEL` in each account's `settings.json`; uninstall removes it only if you haven't changed it. `model` in an agent's frontmatter still wins; built-ins without one use this. |
| `auto_compact_window` | Per account, optional, integer 150000 or more. Install writes it as `autoCompactWindow` in that account's `settings.json`; uninstall removes it only if you haven't changed it. |

An old single-account config is converted automatically the first time Sip reads it.

## Things to know

- Usage comes from the endpoint behind Claude Code's `/usage` command, signed in with each account's own Claude Code login from the Keychain. It is undocumented and can change; failures show as "Last check failed" in the menu and in `~/Library/Logs/Sip/sip.log`.
- A freeze is a real `SIGSTOP`: a paused terminal doesn't respond until the reset, and a reply that was streaming errors and needs a retry.
- Session starts and checks need the Mac awake and you logged in.
- Install edits each account's `settings.json` (backup kept as `settings.json.sip-backup`): the pause and context hooks are added, other hooks are left alone. The statusline is installed only if you don't already have one.
