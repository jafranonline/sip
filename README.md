# Sip

A small macOS menu bar app for developers using Claude Code on a Claude subscription. It shows usage for each of your accounts, starts your 5-hour sessions at times you choose, stops Claude Code at the plan limit so you don't spend usage credits, and helps you notice when a session's context gets expensive.

## What it does

- **Menu bar**: per account, a small ring that fills with session usage, then muted text with usage and time to reset. One account: `36% · 1h20`. Several: `P 36% · 1h20  O 5% · 2h10`. Turns red at 90% or when paused. The menu adds weekly usage, pace (`Pace 7%/h · limit at 18:10`), the last context tip, the next auto-start, usage bars, a chart of session usage over the window, a Schedule submenu (add or remove times, pause, start a session now) and a credits switch per account. It redraws as soon as new usage arrives and refreshes on wake.
- **Session start**: at each of an account's `start_times` it sends "Hi" to Claude Code (Haiku) if no session is running, so the 5-hour window starts when you want it to.
- **High-usage alert**: a macOS notification once per window when the session passes `alert_percent` with enough time left.
- **Credit guard**: with "Allow usage credits" off, as soon as the 5-hour, weekly or a model-specific limit is reached, or credits start being spent, every Claude Code process on that account is frozen and new prompts are refused. Everything resumes on its own at the reset.
- **Token assist**: a Claude Code statusline (`ctx 84k/200k 42% · 5h 21% 2h49 · wk 71%`) and a one-line `/compact` suggestion once a session's context passes `context_warn_tokens`. No AI calls, nothing sent anywhere.
- **Gateway** (optional): a localhost REST + SSE server so your own web apps, browser extensions, desktop apps and scripts can send a prompt and get Claude Code's answer back, on your subscription. See [Gateway](#gateway).

## Requirements

- macOS 14 or later, Apple Silicon
- Xcode Command Line Tools (`xcode-select --install`)
- Claude Code installed and signed in with a Claude subscription

## Install

```sh
git clone https://github.com/jafranonline/sip.git ~/Tools/sip
cd ~/Tools/sip
./install.sh            # first run creates claude-usage/config.json
$EDITOR claude-usage/config.json
./install.sh            # builds the app, loads the jobs, adds hooks and statusline
```

`./uninstall.sh` removes the jobs, hooks and statusline and unfreezes anything paused.

After editing `config.json` later: changes to limits, alerts and `credits_allowed` apply on the next check. Start times are easiest to change from the Schedule submenu, which saves and reloads the schedule at once; after editing `start_times` by hand, add or remove any time in the menu or run `usage_guard.py schedule`. Adding or removing an account needs `./install.sh`.

## Config (`claude-usage/config.json`)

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

## Gateway

Turn it on with the `gateway` block in `config.json` (`"enabled": true`), then run `./install.sh` again. It runs as the `dev.sip.gateway` agent on `127.0.0.1:17600`. Every request starts the official `claude` CLI headless (`claude -p`) on the chosen account, so it uses your Claude Code login exactly as the terminal does.

| Key | Meaning |
|---|---|
| `port` | Local port, default 17600. Bound to 127.0.0.1 only. |
| `allowed_origins` | Exact `Origin` values allowed to call it, e.g. `http://localhost:5173` or `chrome-extension://<id>`. Requests without an `Origin` (curl, desktop apps) only need the token. |
| `allowed_roots` | Folders a request may use as `cwd` when it asks for tools. |
| `max_concurrent` | Runs at once per account; more get `429`. |
| `timeout_seconds` | A run is killed after this, `504`. |

Every `/v1` call needs `Authorization: Bearer <token>`. Get the token from the menu (More, Copy gateway token) or `gateway/gateway.py token`.

```sh
curl -s http://127.0.0.1:17600/v1/messages \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"prompt": "Summarise this in one line: ...", "model": "haiku"}'
```

`POST /v1/messages` body:

| Field | Default | |
|---|---|---|
| `prompt` | required | Sent on stdin. |
| `account` | first account | Account `name` from config. |
| `model` | account default | `haiku`, `sonnet`, `opus`, `fable` or a full model name. |
| `system` | Claude Code's prompt | Replaces the system prompt. |
| `session_id` | new session | Continue a conversation. Use the same `cwd` as before. |
| `tools` | `[]` (none) | Built-in tool names to allow, e.g. `["Read", "Grep"]`. Needs `cwd`. Anything else that would ask for permission is denied. |
| `cwd` | empty scratch folder | Must be inside `allowed_roots`. |
| `stream` | `false` | `true` returns server-sent events: `start`, `delta` (text), `tool`, `done`, or `error`. |

The reply (or the `done` event) is `{"text", "session_id", "is_error", "duration_ms", "usage"}`. `GET /v1/usage` returns each account's usage and pause state, `GET /health` needs no token.

Runs use `--safe-mode`: your CLAUDE.md, hooks, plugins and MCP servers are not loaded, so your tools get a clean model and a small baseline (about 3k tokens). A paused account gets `503` until its reset. Requests are logged to `gateway/logs/gateway.log` without the prompt.

Keep it personal. Anthropic's terms allow scripting Claude Code on your own machine, but not using a Pro or Max login in other products or sharing it. The gateway never reads or exposes your OAuth token. Do not forward the port to a network, put it behind a tunnel, or let other people use it; that can get the account banned.

## Things to know

- Usage comes from the endpoint behind Claude Code's `/usage` command, signed in with each account's own Claude Code login from the Keychain. It is undocumented and can change; failures show as "Last check failed" in the menu and in `claude-usage/logs/guard.log`.
- A freeze is a real `SIGSTOP`: a paused terminal doesn't respond until the reset, and a reply that was streaming errors and needs a retry.
- Session starts and checks need the Mac awake and you logged in.
- Install edits each account's `settings.json` (backup kept as `settings.json.sip-backup`): the pause and context hooks are added, other hooks are left alone. The statusline is installed only if you don't already have one.
