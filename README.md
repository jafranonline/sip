# Velocity

A small macOS menu bar app for developers using Claude Code on a Claude subscription. It shows your current usage, starts your 5-hour session at times you choose, and stops Claude Code at the plan limit so you don't spend usage credits.

## What it does

- **Menu bar**: session usage and time to reset (`36% · 1h20`). Turns red at 90%. Click for weekly usage and settings.
- **Session start**: at each time in `start_times` it sends "Hi" to Claude Code (Haiku) if no session is running, so the 5-hour window starts when you want it to.
- **High-usage alert**: a macOS notification (and Telegram, if set up) once per window when the session passes 90% with more than an hour left.
- **Credit guard**: with "Allow usage credits" off, as soon as the 5-hour, weekly or a model-specific limit is reached, or credits start being spent, every Claude Code process on the watched account is frozen and new prompts are refused. Everything resumes on its own when the limit resets. Turn "Allow usage credits" on to resume right away.

## Requirements

- macOS 14 or later, Apple Silicon
- Xcode Command Line Tools (`xcode-select --install`)
- Claude Code installed and signed in with a Claude subscription

## Install

```sh
git clone https://github.com/jafranonline/velocity.git ~/Tools/velocity
cd ~/Tools/velocity
./install.sh            # first run creates claude-usage/config.json
$EDITOR claude-usage/config.json
./install.sh            # builds the app, loads the jobs, adds the pause hook
```

Re-run `./install.sh` after every config change. `./uninstall.sh` removes the jobs and the hook and unfreezes anything paused.

## Config (`claude-usage/config.json`)

| Key | Meaning |
|---|---|
| `claude_config_dir` | Claude Code config dir to watch. `~/.claude` unless you use `CLAUDE_CONFIG_DIR`. |
| `start_times` | `HH:MM` list for session starts, e.g. `["06:00", "11:00"]`. Empty for none. |
| `credits_allowed` | `false`: the credit guard is active. The menu toggles this. |
| `check_interval_minutes` | Normal usage check interval. Drops to 1 minute at 90%+ and while paused. |
| `alert_percent`, `alert_min_remaining_minutes` | High-usage alert threshold. |
| `telegram_token_keychain_item`, `telegram_chat_keychain_item` | Optional Keychain item names holding a Telegram bot token and your chat id. |

Store Telegram values with `security add-generic-password -a "$USER" -s <item-name> -w <value>`.

## Things to know

- Usage comes from the endpoint behind Claude Code's `/usage` command, signed in with your own Claude Code login from the Keychain. It is undocumented and can change; failures show as "Last check failed" in the menu and in `claude-usage/logs/guard.log`.
- A freeze is a real `SIGSTOP`: a paused terminal doesn't respond until the reset, and a reply that was streaming errors and needs a retry.
- Session starts and checks need the Mac awake and you logged in.
- The pause hook is added to `<claude_config_dir>/settings.json` (a backup is kept as `settings.json.velocity-backup`). Other hooks are left alone.
