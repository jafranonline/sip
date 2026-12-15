#!/usr/bin/python3
"""Claude Code statusLine command: context size of this session plus 5-hour and weekly usage.

Reads the statusline JSON on stdin and prints one line, e.g. `ctx 84k/200k 42% · 5h 21% 2h49 · wk 71%`.
"""
import json
import sys
import time

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from usage_guard import DEFAULT_CONTEXT_WARN_TOKENS, CONFIG_FILE, log

YELLOW = "\033[33m"
RESET = "\033[0m"


def tokens_label(count: float) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:g}M"
    return f"{count / 1000:.0f}k" if count >= 1000 else str(int(count))


def reset_label(epoch: float) -> str:
    minutes = max(0, int((epoch - time.time()) // 60))
    return f"{minutes // 60}h{minutes % 60:02d}" if minutes >= 60 else f"{minutes}m"


def warn_tokens() -> int:
    try:
        config = json.loads(CONFIG_FILE.read_text())
        return int((config.get("token_assist") or {}).get("context_warn_tokens", DEFAULT_CONTEXT_WARN_TOKENS))
    except (OSError, ValueError, TypeError) as exc:
        log("statusline_config_unreadable", error=repr(exc))
        return DEFAULT_CONTEXT_WARN_TOKENS


def context_part(window: dict) -> str:
    used, size = window.get("total_input_tokens"), window.get("context_window_size")
    if not isinstance(used, (int, float)) or not isinstance(size, (int, float)) or size <= 0:
        return ""
    text = f"ctx {tokens_label(used)}/{tokens_label(size)} {used / size:.0%}"
    return f"{YELLOW}{text}{RESET}" if used >= warn_tokens() else text


def limit_parts(limits: dict) -> list:
    parts = []
    five = limits.get("five_hour") or {}
    if isinstance(five.get("used_percentage"), (int, float)):
        text = f"5h {five['used_percentage']:.0f}%"
        if isinstance(five.get("resets_at"), (int, float)):
            text += f" {reset_label(five['resets_at'])}"
        parts.append(text)
    week = limits.get("seven_day") or {}
    if isinstance(week.get("used_percentage"), (int, float)):
        parts.append(f"wk {week['used_percentage']:.0f}%")
    return parts


def main() -> None:
    try:
        data = json.load(sys.stdin)
        parts = [context_part(data.get("context_window") or {}), *limit_parts(data.get("rate_limits") or {})]
    except (ValueError, AttributeError) as exc:
        log("statusline_failed", error=repr(exc))
        return
    print(" · ".join(p for p in parts if p))


if __name__ == "__main__":
    main()
