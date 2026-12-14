#!/usr/bin/python3
"""Claude Code PreToolUse hook (matcher Agent): route subagents that name no model to a cheaper one.

Usage: subagent_guard.py <account>   (hook JSON on stdin). Prints updatedInput only when it changes the model;
an explicit model or an unlisted agent type is never touched. Never blocks: failures are logged and ignored.
"""
import json
import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from usage_guard import CONFIG_FILE, DEFAULT_SUBAGENT_ROUTE, log, read_json

DEFAULT_TYPE = "general-purpose"


def run(account_name: str, payload: dict) -> None:
    tool_input = payload["tool_input"]
    if tool_input.get("model"):
        return
    route = (read_json(CONFIG_FILE).get("token_assist") or {}).get("subagent_route", DEFAULT_SUBAGENT_ROUTE)
    agent_type = tool_input.get("subagent_type") or DEFAULT_TYPE
    model = route.get(agent_type)
    if not model:
        return
    log("subagent_routed", account=account_name, type=agent_type, model=model)
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                             "updatedInput": {**tool_input, "model": model}}}))


def main() -> None:
    if len(sys.argv) != 2:
        log("subagent_guard_failed", error="missing account argument")
        return
    account_name = sys.argv[1]
    try:
        run(account_name, json.load(sys.stdin))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        log("subagent_guard_failed", account=account_name, error=repr(exc))


if __name__ == "__main__":
    main()
