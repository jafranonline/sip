<div align="center">

# Sip

**Use your Claude subscription slowly, on purpose.**

A small macOS menu bar app for people who live in Claude Code. It shows usage for every account you have, starts your 5-hour windows when you want them, freezes Claude Code at the plan limit so you never pay for usage credits by accident, and tells you when a session's context is getting expensive.

![macOS 14+](https://img.shields.io/badge/macOS-14%2B-3B4A63?style=flat-square&logo=apple&logoColor=white)
![Apple Silicon](https://img.shields.io/badge/Apple%20Silicon-arm64-3B4A63?style=flat-square)
![Claude Code](https://img.shields.io/badge/Claude%20Code-subscription-C8693F?style=flat-square)
![No AI calls](https://img.shields.io/badge/AI%20calls-none-5E5850?style=flat-square)

<img src="docs/images/menubar.svg" alt="Sip in the menu bar: a usage ring with 36% and 1h20 to reset, and a two-account view with one account paused in red" width="760">

[Features](#features) · [Install](#install) · [Configure](#configure) · [Commands](#commands) · [Troubleshooting](#troubleshooting) · [Uninstall](#uninstall)

</div>

---

## Features

<img src="docs/images/menu.svg" alt="The Sip menu: session and weekly usage bars, pace chart, context tip, schedule submenu" width="760">

| Feature | What it does |
|---|---|
| **Live usage in the menu bar** | A ring that fills with session usage, then the percentage and time to reset. Several accounts sit side by side (`P 36% · 1h20  O 5% · 2h10`). Red at 90% or when paused. |
| **Pace and projection** | The menu shows weekly usage, your burn rate and when you'll hit the limit at that rate (`Pace 7%/h · limit at 18:10`), plus a chart of the current window. |
| **Scheduled session starts** | At each start time Sip sends a one-word "hi" through Claude Code (Haiku, no tools, no hooks, about 600 tokens), so the 5-hour window begins when you choose, not when you first type. |
| **Credit guard** | With usage credits off, the moment a 5-hour, weekly or model limit is reached, every Claude Code process on that account is frozen and new prompts are refused. Everything resumes on its own at the reset. |
| **High-usage alert** | One notification per window when usage passes your threshold with plenty of time still left. |
| **Token assist** | A statusline for Claude Code, a `/compact` nudge when context grows large, and a `/clear` nudge right after you commit. |
| **Multi-account** | Each account keeps its own config dir, login, schedule, guard and state. |

<img src="docs/images/statusline.svg" alt="Claude Code with the Sip statusline and a hint suggesting /clear after a commit" width="760">

> [!NOTE]
> Sip makes no AI calls of its own apart from the scheduled "hi", and sends nothing anywhere except the usage request to Anthropic, signed in as you.

## Requirements

- macOS 14 or later on Apple Silicon
- Xcode Command Line Tools: `xcode-select --install`
- Claude Code installed and signed in with a Claude subscription (Pro or Max)

## Install

```sh
git clone https://github.com/jafranonline/velocity.git ~/Tools/sip
cd ~/Tools/sip
scripts/install.sh
```

The first run creates your config and stops. Edit it, then install for real:

```sh
open -e ~/Library/Application\ Support/Sip/config.json
scripts/install.sh
```

The second run builds `Sip.app`, loads the background jobs, and adds the hooks and statusline to each account's Claude Code settings. Sip appears in the menu bar within a few seconds.

> [!TIP]
> Keep the clone where it is. `Sip.app` finds its scripts relative to the repo, so moving the folder means running `scripts/install.sh` again.

> [!IMPORTANT]
> Install edits each account's `settings.json` and keeps a backup next to it as `settings.json.sip-backup`. Your existing hooks stay. The statusline is added only if you don't already have one.

## Configure

Config lives at `~/Library/Application Support/Sip/config.json`. **Settings → Edit config** in the menu opens it.

```json
{
  "accounts": [
    { "name": "personal", "claude_config_dir": "~/.claude",
      "start_times": ["06:00", "11:00", "16:00"],
      "credits_allowed": false, "alert_percent": 90, "alert_min_remaining_minutes": 60 },
    { "name": "office", "claude_config_dir": "~/.claude-office", "start_times": ["09:00"] }
  ],
  "check_interval_minutes": 5,
  "token_assist": {
    "context_warn_tokens": 120000,
    "clear_hint_tokens": 80000,
    "subagent_model": "sonnet"
  }
}
```

### When changes apply

| You changed | What to do |
|---|---|
| Limits, alerts, `credits_allowed` | Nothing. Picked up on the next check. |
| Start times | Use **Schedule** in the menu: it saves and reloads at once. After a hand edit, run `python3 core/sip.py schedule`. |
| Added or removed an account | Run `scripts/install.sh`. |
| `subagent_model`, `auto_compact_window` | Run `scripts/install.sh`. |

> [!TIP]
> **Add time…** accepts everyday formats: `6am`, `6:30 pm`, `18:45`, `noon`.

<details>
<summary><b>All config keys</b></summary>

<br>

| Key | Meaning |
|---|---|
| `name` | Lowercase letters, digits and dashes. Unique per account. Names its state folder. |
| `claude_config_dir` | The account's Claude Code config dir (its `CLAUDE_CONFIG_DIR`). `~/.claude` is the default one. |
| `start_times` | `HH:MM` times to start a session. Empty for none. |
| `credits_allowed` | `false` turns the credit guard on. The menu toggles it. |
| `schedule_paused` | `true` skips scheduled starts but keeps the times. The menu toggles it. |
| `alert_percent` | Session usage that triggers the high-usage alert. |
| `alert_min_remaining_minutes` | Alert only if at least this much of the window is left. |
| `auto_compact_window` | Optional, per account, 150000 or more. Written as `autoCompactWindow` in that account's `settings.json`. |
| `check_interval_minutes` | Normal check interval. Drops to 1 minute at 90%+ and while paused. |
| `context_warn_tokens` | Where the statusline turns yellow and the `/compact` hint starts. |
| `clear_hint_tokens` | From this size, a `/clear` hint follows a `git commit` or `git push`. Default 80000. |
| `subagent_model` | `sonnet` (default), `haiku`, `opus`, `fable` or `null`. Sets `CLAUDE_CODE_SUBAGENT_MODEL` for each account. An agent's own `model` still wins. |

Uninstall removes `subagent_model` and `auto_compact_window` settings only if you haven't changed them since. An old single-account config is converted automatically the first time Sip reads it.

</details>

## How the credit guard works

```mermaid
flowchart TD
    A[Check every 1 to 5 min] --> B{Limit reached<br>or credits in use?}
    B -- no --> A
    B -- yes --> C[Freeze Claude Code<br>for that account]
    C --> D[Refuse new prompts]
    D --> E{Reset passed or<br>credits allowed?}
    E -- no --> E
    E -- yes --> F[Resume everything]
    F --> A
```

> [!WARNING]
> The freeze is a real `SIGSTOP`. A frozen terminal won't respond until the reset, and a reply that was mid-stream will error and need a retry. To get out early, turn on **Settings → Allow usage credits** (that spends credits).

## Commands

Everything runs from the repo root. The menu covers the daily use; these are for scripting and debugging.

| Command | What it does |
|---|---|
| `scripts/install.sh` | Build the app, load jobs, add hooks and statusline. Safe to re-run. |
| `scripts/uninstall.sh` | Remove all of the above and unfreeze anything paused. |
| `scripts/build.sh` | Rebuild `build/Sip.app` only. |
| `python3 core/sip.py refresh` | Fetch usage for every account now (same as **Refresh now**, `⌘R`). |
| `python3 core/sip.py start <account> --now` | Start a session now (same as **Start session now**). |
| `python3 core/sip.py schedule` | Reload start times after editing them by hand. |
| `python3 core/sip.py check` | Run one check by hand. The background job does this every minute. |

## Where things live

| What | Where |
|---|---|
| Config | `~/Library/Application Support/Sip/config.json` |
| Per-account state | `~/Library/Application Support/Sip/state/<account>/` |
| Log | `~/Library/Logs/Sip/sip.log` (**Settings → Open log**) |
| Background jobs | `~/Library/LaunchAgents/dev.sip.*.plist` |

## Troubleshooting

<details>
<summary><b>The menu says "Last check failed"</b></summary>

<br>

Sip reads usage from the same endpoint as Claude Code's `/usage`, using each account's login from the Keychain. Make sure that account is signed in (`claude` then `/login`), then **Refresh now**. The reason is in `~/Library/Logs/Sip/sip.log`; every line carries `account=` so you can filter it.

The endpoint is undocumented and can change. If it breaks for everyone, check the issues on this repo.

</details>

<details>
<summary><b>The menu bar shows "Sip ?"</b></summary>

<br>

Sip couldn't read `config.json` or it has no accounts. Open the menu: the first row says what's wrong. Fix the file and the menu updates by itself.

</details>

<details>
<summary><b>A scheduled session didn't start</b></summary>

<br>

- The Mac must be awake and you must be logged in at that time.
- Sip skips the start if a session is already running for that account.
- Check that the schedule isn't paused (the **Schedule** row says `paused`).
- After editing `start_times` by hand, run `python3 core/sip.py schedule`.

</details>

<details>
<summary><b>My terminal froze</b></summary>

<br>

That's the credit guard. The menu shows `Paused:` with the reason. It resumes on its own at the reset. To continue now, allow usage credits for that account in **Settings**.

</details>

<details>
<summary><b>The statusline doesn't show up</b></summary>

<br>

Sip doesn't replace a statusline you already have. Remove yours from that account's `settings.json` and run `scripts/install.sh` again if you want Sip's.

</details>

<details>
<summary><b>Sip doesn't see one of my accounts' processes</b></summary>

<br>

Sip matches a Claude Code process to an account by its `CLAUDE_CONFIG_DIR`. A process started without it belongs to the account whose `claude_config_dir` is `~/.claude`. Start each account's Claude Code with the right `CLAUDE_CONFIG_DIR` (an alias per account works well).

</details>

## Uninstall

```sh
scripts/uninstall.sh
```

This removes the background jobs, hooks and statusline, and unfreezes anything paused. Your config and logs stay in `~/Library` in case you come back; delete `~/Library/Application Support/Sip` and `~/Library/Logs/Sip` to remove them too.
