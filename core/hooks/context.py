#!/usr/bin/python3
"""Claude Code UserPromptSubmit hook: non-blocking nudges to /clear or /compact when the session context gets large.

Usage: context.py <account>   (hook JSON on stdin). Never blocks a prompt: failures are logged and ignored.
"""
import datetime as dt
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sip import (CONFIG_FILE, DEFAULT_CLEAR_HINT_TOKENS, DEFAULT_CONTEXT_WARN_TOKENS, log, read_json, state_file,
                 write_json)

TAIL_BYTES = 256 * 1024
BAND_TOKENS = 40000
KEEP_SESSIONS = 50
LAST_TIP_KEY = "last"
GIT_COMMIT = re.compile(r"\bgit (commit|push)\b")


def tail_entries(transcript: str) -> list:
    """Parsed JSON lines from the last TAIL_BYTES of the transcript, oldest first."""
    with open(transcript, "rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - TAIL_BYTES))
        lines = fh.read().decode("utf-8", errors="replace").splitlines()
    entries = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def last_context_tokens(entries: list):
    """Prompt tokens of the newest assistant message in the transcript tail, or None."""
    for entry in reversed(entries):
        usage = (entry.get("message") or {}).get("usage")
        if isinstance(usage, dict):
            return sum(usage.get(key) or 0 for key in
                       ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return None


def prompt_text(entry: dict):
    """Text of a real user prompt (not a tool result or injected meta message), else None."""
    if entry.get("type") != "user" or entry.get("isMeta"):
        return None
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list) and not any(b.get("type") == "tool_result" for b in content if isinstance(b, dict)):
        return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return None


def last_turn_commit(entries: list, current_prompt: str):
    """Id of the newest Bash git commit/push tool_use in the last finished turn, or None.

    The current prompt may already be in the transcript; it is skipped so the turn before it is searched.
    """
    skipped_current = False
    for entry in reversed(entries):
        text = prompt_text(entry)
        if text is not None:
            if not skipped_current and text.strip() == current_prompt.strip():
                skipped_current = True
                continue
            return None
        content = (entry.get("message") or {}).get("content")
        for block in reversed(content) if isinstance(content, list) else []:
            if (isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Bash"
                    and GIT_COMMIT.search((block.get("input") or {}).get("command") or "")):
                return block.get("id")
    return None


def run(account_name: str, payload: dict) -> None:
    account = {"name": account_name}
    assist = read_json(CONFIG_FILE).get("token_assist") or {}
    warn_tokens = int(assist.get("context_warn_tokens", DEFAULT_CONTEXT_WARN_TOKENS))
    clear_tokens = int(assist.get("clear_hint_tokens", DEFAULT_CLEAR_HINT_TOKENS))
    entries = tail_entries(payload["transcript_path"])
    tokens = last_context_tokens(entries)
    if tokens is None:
        return
    session = payload["session_id"]
    seen_path = state_file(account, "context.json")
    seen = read_json(seen_path)

    def remember(key: str, value, kind: str) -> None:
        seen.pop(key, None)
        seen[key] = value
        last = {"at": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "tokens": tokens, "kind": kind}
        seen.pop(LAST_TIP_KEY, None)
        write_json(seen_path, {**dict(list(seen.items())[-KEEP_SESSIONS:]), LAST_TIP_KEY: last})

    commit_key = f"{session}:commit"
    commit = last_turn_commit(entries, payload.get("prompt") or "") if tokens >= clear_tokens else None
    if commit and seen.get(commit_key) != commit:
        remember(commit_key, commit, "clear")
        log("clear_hinted", account=account_name, session=session, tokens=tokens, tool_use=commit)
        print(json.dumps({"systemMessage": f"Sip: work committed and context at {tokens // 1000}k. "
                                           "/clear now starts the next task cheap."}))
        return
    if tokens < warn_tokens:
        return
    band = (tokens - warn_tokens) // BAND_TOKENS
    if seen.get(session, -1) >= band:
        return
    remember(session, band, "compact")
    log("context_warned", account=account_name, session=session, tokens=tokens)
    print(json.dumps({"systemMessage": f"Sip: context {tokens // 1000}k. Every request re-reads it. "
                                       "/clear if the task is done, else /compact."}))


def main() -> None:
    if len(sys.argv) != 2:
        log("context_hook_failed", error="missing account argument")
        return
    account_name = sys.argv[1]
    try:
        run(account_name, json.load(sys.stdin))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log("context_hook_failed", account=account_name, error=repr(exc))


if __name__ == "__main__":
    main()
