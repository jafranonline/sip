#!/usr/bin/python3
"""Claude Code UserPromptSubmit hook: one non-blocking nudge to /compact when the session context gets large.

Usage: context_hook.py <account>   (hook JSON on stdin). Never blocks a prompt: failures are logged and ignored.
"""
import json
import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from usage_guard import CONFIG_FILE, DEFAULT_CONTEXT_WARN_TOKENS, log, read_json, state_file, write_json

TAIL_BYTES = 256 * 1024
BAND_TOKENS = 40000
KEEP_SESSIONS = 50


def last_context_tokens(transcript: str):
    """Prompt tokens of the newest assistant message in the transcript tail, or None."""
    with open(transcript, "rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - TAIL_BYTES))
        lines = fh.read().decode("utf-8", errors="replace").splitlines()
    for line in reversed(lines):
        try:
            usage = (json.loads(line).get("message") or {}).get("usage")
        except (ValueError, AttributeError):
            continue
        if isinstance(usage, dict):
            return sum(usage.get(key) or 0 for key in
                       ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return None


def run(account_name: str, payload: dict) -> None:
    account = {"name": account_name}
    threshold = int((read_json(CONFIG_FILE).get("token_assist") or {}).get("context_warn_tokens",
                                                                          DEFAULT_CONTEXT_WARN_TOKENS))
    tokens = last_context_tokens(payload["transcript_path"])
    if tokens is None or tokens < threshold:
        return
    band = (tokens - threshold) // BAND_TOKENS
    seen_path = state_file(account, "context.json")
    seen = read_json(seen_path)
    session = payload["session_id"]
    if seen.get(session, -1) >= band:
        return
    seen.pop(session, None)
    seen[session] = band
    write_json(seen_path, dict(list(seen.items())[-KEEP_SESSIONS:]))
    log("context_warned", account=account_name, session=session, tokens=tokens)
    print(json.dumps({"systemMessage": f"Sip: context at {tokens // 1000}k tokens. "
                                       "/compact or /clear keeps later prompts cheaper."}))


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
