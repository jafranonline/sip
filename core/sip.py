#!/usr/bin/python3
"""Sip: watch Claude plan usage per account, start sessions on schedule,
and keep Claude Code off usage credits.

sip.py start <account> [--now]  send "hi" if the account's 5-hour session is empty;
                                        skipped while schedule_paused unless --now (menu "Start session now")
sip.py check            scheduled every minute; per account fetches usage when due, alerts, pauses, resumes
sip.py refresh          fetch usage now for every account (menu "Refresh now")
sip.py schedule         rewrite the session-start agents from config.json (run by the menu after a schedule edit)
sip.py install          write and load all agents, hooks and statusline from config.json
sip.py uninstall        remove agents, hooks and statusline, resume anything paused
"""
import datetime as dt
import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import List, Optional

CORE_DIR = Path(__file__).resolve().parent
ROOT_DIR = CORE_DIR.parent
DATA_DIR = Path.home() / "Library" / "Application Support" / "Sip"
LOG_DIR = Path.home() / "Library" / "Logs" / "Sip"
LOG_FILE = LOG_DIR / "sip.log"
STATE_ROOT = DATA_DIR / "state"
CONFIG_FILE = DATA_DIR / "config.json"
EXAMPLE_CONFIG = CORE_DIR / "config.example.json"
HOOK_SCRIPT = CORE_DIR / "hooks" / "pause_gate.sh"
CONTEXT_HOOK_SCRIPT = CORE_DIR / "hooks" / "context.py"
STATUSLINE_SCRIPT = CORE_DIR / "statusline.py"
OWN_SCRIPT_SUFFIXES = ("core/hooks/pause_gate.sh", "core/hooks/context.py", "core/statusline.py",
                       "claude-usage/hook.sh", "claude-usage/context_hook.py", "claude-usage/subagent_guard.py",
                       "claude-usage/statusline.py")
LEGACY_DIR = ROOT_DIR / "claude-usage"
LEGACY_LOG_NAMES = {"guard.log": "sip.log"}
PYTHON_CANDIDATES = ("/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3")
APP_BINARY = ROOT_DIR / "build" / "Sip.app" / "Contents" / "MacOS" / "Sip"
AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
LABEL_PREFIX = "dev.sip"
LEGACY_LABEL_PREFIX = "dev.velocity"
DEFAULT_CLAUDE_DIR = Path.home() / ".claude"
LEGACY_STATE_FILES = ("usage.json", "pause.json", "state.json")

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
FAST_INTERVAL = dt.timedelta(minutes=3)
MAX_BACKOFF = dt.timedelta(minutes=30)
FAST_FROM_PERCENT = 90.0

ACCOUNT_DEFAULTS = {
    "start_times": [],
    "schedule_paused": False,
    "credits_allowed": False,
    "alert_percent": 90,
    "alert_min_remaining_minutes": 60,
}
DEFAULT_CHECK_INTERVAL = 5
DEFAULT_CONTEXT_WARN_TOKENS = 120000
DEFAULT_CLEAR_HINT_TOKENS = 80000
DEFAULT_SUBAGENT_MODEL = "sonnet"
SUBAGENT_MODELS = ("sonnet", "haiku", "opus", "fable")
MIN_AUTO_COMPACT_WINDOW = 150000
SUBAGENT_MODEL_ENV = "CLAUDE_CODE_SUBAGENT_MODEL"
ACCOUNT_NAME = re.compile(r"[a-z0-9-]+")
START_TIME = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
MAX_SAMPLES = 120




class UsageError(Exception):
    def __init__(self, message: str, retry_after: Optional[int] = None):
        super().__init__(message)
        self.retry_after = retry_after


def log(event: str, **fields) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    parts = " ".join(f"{k}={json.dumps(v)}" for k, v in fields.items())
    with LOG_FILE.open("a") as fh:
        fh.write(f"{stamp} {event} {parts}".rstrip() + "\n")


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        log("json_unreadable", file=str(path), error=repr(exc))
        return {}


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def state_dir(account: dict) -> Path:
    return STATE_ROOT / account["name"]


def state_file(account: dict, filename: str) -> Path:
    return state_dir(account) / filename


def account_name_for(config_dir: str) -> str:
    base = Path(config_dir).expanduser().name.lstrip(".").lower()
    return re.sub(r"[^a-z0-9-]+", "-", base).strip("-") or "default"


def move_missing(source: Path, target: Path) -> List[str]:
    """Move source (a file, or the entries of a directory) to target without overwriting anything there."""
    if source.is_dir():
        return [name for entry in sorted(source.iterdir()) for name in move_missing(entry, target / entry.name)]
    if target.exists():
        return []
    target.parent.mkdir(parents=True, exist_ok=True)
    source.replace(target)
    return [source.name]


def migrate_repo_data() -> None:
    """Move config, state and logs from the old <repo>/claude-usage folder into ~/Library; runs once."""
    old_config = LEGACY_DIR / "config.json"
    if CONFIG_FILE.exists() or not old_config.exists():
        return
    moved = move_missing(old_config, CONFIG_FILE)
    moved += move_missing(LEGACY_DIR / "state", STATE_ROOT)
    old_logs = LEGACY_DIR / "logs"
    for entry in sorted(old_logs.iterdir()) if old_logs.is_dir() else []:
        moved += move_missing(entry, LOG_DIR / LEGACY_LOG_NAMES.get(entry.name, entry.name))
    shutil.rmtree(LEGACY_DIR / "__pycache__", ignore_errors=True)
    for leftover in sorted(LEGACY_DIR.rglob("*"), reverse=True) + [LEGACY_DIR]:
        if leftover.is_dir():
            try:
                leftover.rmdir()
            except OSError:
                pass
    log("data_migrated", source=str(LEGACY_DIR), data=str(DATA_DIR), logs=str(LOG_DIR), moved=moved)


def migrate_legacy(raw: dict) -> dict:
    """Wrap the old single-account config into accounts[0], drop Telegram keys, move state files per account."""
    config_dir = raw["claude_config_dir"]
    name = account_name_for(config_dir)
    account = {"name": name, "claude_config_dir": config_dir,
               **{key: raw.get(key, default) for key, default in ACCOUNT_DEFAULTS.items()}}
    config = {
        "accounts": [account],
        "check_interval_minutes": raw.get("check_interval_minutes", DEFAULT_CHECK_INTERVAL),
        "token_assist": {"context_warn_tokens": DEFAULT_CONTEXT_WARN_TOKENS},
    }
    write_json(CONFIG_FILE, config)
    moved = []
    for filename in LEGACY_STATE_FILES:
        old = LEGACY_DIR / filename
        if old.exists():
            target = STATE_ROOT / name / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            old.replace(target)
            moved.append(filename)
    log("config_migrated", account=name, claude_config_dir=config_dir, moved_state=moved)
    return config


def validate_account(index: int, entry: object) -> dict:
    where = f"config.json: accounts[{index}]"
    if not isinstance(entry, dict):
        sys.exit(f"{where} must be an object")
    account = {**ACCOUNT_DEFAULTS, **entry}
    name = account.get("name")
    if not isinstance(name, str) or not ACCOUNT_NAME.fullmatch(name):
        sys.exit(f"{where}: name must be lowercase letters, digits and dashes, got {name!r}")
    if not isinstance(account.get("claude_config_dir"), str):
        sys.exit(f"{where} ({name}): claude_config_dir is required")
    times = account["start_times"]
    bad = [t for t in times if not START_TIME.fullmatch(str(t))] if isinstance(times, list) else [times]
    if bad:
        sys.exit(f"{where} ({name}): start_times must be a list of HH:MM, got {bad}")
    for key in ("credits_allowed", "schedule_paused"):
        if not isinstance(account[key], bool):
            sys.exit(f"{where} ({name}): {key} must be true or false")
    for key in ("alert_percent", "alert_min_remaining_minutes"):
        if not isinstance(account[key], (int, float)) or isinstance(account[key], bool) or account[key] < 0:
            sys.exit(f"{where} ({name}): {key} must be a non-negative number")
    window = account.get("auto_compact_window")
    if window is not None and (not isinstance(window, int) or isinstance(window, bool)
                               or window < MIN_AUTO_COMPACT_WINDOW):
        sys.exit(f"{where} ({name}): auto_compact_window must be an integer >= {MIN_AUTO_COMPACT_WINDOW} or absent")
    shared = account.get("shared_config_dirs", [])
    if not isinstance(shared, list) or not all(isinstance(d, str) for d in shared):
        sys.exit(f"{where} ({name}): shared_config_dirs must be a list of paths or absent")
    account["claude_config_dir"] = str(Path(account["claude_config_dir"]).expanduser())
    account["shared_config_dirs"] = [str(Path(d).expanduser()) for d in shared]
    return account


def guarded_dirs(account: dict) -> List[str]:
    """The account's own config dir plus dirs signed in to the same login, which share its limits."""
    return list(dict.fromkeys([account["claude_config_dir"], *account["shared_config_dirs"]]))


def validate_token_assist(raw: object) -> dict:
    if not isinstance(raw, dict):
        sys.exit("config.json: token_assist must be an object")
    assist = {"context_warn_tokens": DEFAULT_CONTEXT_WARN_TOKENS, "clear_hint_tokens": DEFAULT_CLEAR_HINT_TOKENS,
              "subagent_model": DEFAULT_SUBAGENT_MODEL, **raw}
    for key in ("context_warn_tokens", "clear_hint_tokens"):
        if not isinstance(assist[key], int) or isinstance(assist[key], bool) or assist[key] < 1:
            sys.exit(f"config.json: token_assist.{key} must be a positive integer")
    if assist["subagent_model"] is not None and assist["subagent_model"] not in SUBAGENT_MODELS:
        sys.exit(f"config.json: token_assist.subagent_model must be one of {', '.join(SUBAGENT_MODELS)} or null")
    return assist


def load_config() -> dict:
    migrate_repo_data()
    if not CONFIG_FILE.exists():
        sys.exit(f"{CONFIG_FILE} not found; run scripts/install.sh to create it from the example")
    raw = read_json(CONFIG_FILE)
    if "accounts" not in raw and "claude_config_dir" in raw:
        raw = migrate_legacy(raw)
    entries = raw.get("accounts")
    if not isinstance(entries, list) or not entries:
        sys.exit("config.json: accounts must be a non-empty list")
    accounts = [validate_account(i, entry) for i, entry in enumerate(entries)]
    for key in ("name", "claude_config_dir"):
        values = [a[key] for a in accounts]
        dupes = sorted({v for v in values if values.count(v) > 1})
        if dupes:
            sys.exit(f"config.json: duplicate account {key}: {dupes}")
    interval = raw.get("check_interval_minutes", DEFAULT_CHECK_INTERVAL)
    if not isinstance(interval, int) or isinstance(interval, bool) or interval < 1:
        sys.exit("config.json: check_interval_minutes must be a positive integer")
    return {"accounts": accounts, "check_interval_minutes": interval,
            "token_assist": validate_token_assist(raw.get("token_assist") or {})}


def find_account(config: dict, name: str) -> dict:
    for account in config["accounts"]:
        if account["name"] == name:
            return account
    sys.exit(f"no account named {name!r} in config.json (have: {', '.join(a['name'] for a in config['accounts'])})")


def is_default_dir(config_dir: str) -> bool:
    return Path(config_dir) == DEFAULT_CLAUDE_DIR


def keychain(service: str) -> Optional[str]:
    result = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", service, "-w"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def access_token(account: dict) -> str:
    """Claude Code keeps its login under a service name suffixed with a hash of a non-default config dir.
    When both entries exist (one login used from two config dirs), the one that expires last is the live one."""
    config_dir = account["claude_config_dir"]
    plain = "Claude Code-credentials"
    suffixed = f"{plain}-{hashlib.sha256(config_dir.encode()).hexdigest()[:8]}"
    services = [plain] if is_default_dir(config_dir) else [suffixed, plain]
    logins = []
    for service in services:
        raw = keychain(service)
        if raw is None:
            continue
        try:
            oauth = json.loads(raw)["claudeAiOauth"]
            logins.append((oauth.get("expiresAt") or 0, oauth["accessToken"]))
        except (ValueError, KeyError, TypeError) as exc:
            raise UsageError(f"unexpected credential format in {service}: {exc!r}")
    if not logins:
        raise UsageError(f"no readable Claude Code login in keychain (tried {services})")
    return max(logins)[1]


def fetch_usage(account: dict) -> dict:
    request = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {access_token(account)}",
        "anthropic-beta": "oauth-2025-04-20",
    })
    try:
        with urllib.request.urlopen(request, timeout=20) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise UsageError("login expired (HTTP 401), open Claude Code on this account to renew it")
        retry_after = exc.headers.get("Retry-After")
        raise UsageError(f"usage endpoint returned HTTP {exc.code}",
                         int(retry_after) if retry_after and retry_after.isdigit() else None)
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise UsageError(f"usage endpoint unreachable: {exc!r}")
    if not isinstance(body.get("five_hour"), dict):
        raise UsageError("response has no five_hour block")
    return body


def parse_time(value: Optional[str]) -> Optional[dt.datetime]:
    return dt.datetime.fromisoformat(value) if value else None


def limit_view(block: Optional[dict]) -> Optional[dict]:
    """Utilization plus reset time trimmed to whole seconds, the shape usage.json and the app use."""
    if not isinstance(block, dict):
        return None
    resets = parse_time(block.get("resets_at"))
    return {
        "utilization": block.get("utilization"),
        "resets_at": resets.isoformat(timespec="seconds") if resets else None,
    }


def all_limits(body: dict) -> List[dict]:
    """Every limit as {name, percent, resets_at}; prefers the `limits` list, which includes scoped weekly limits."""
    limits = []
    for entry in body.get("limits") or []:
        scope = ((entry.get("scope") or {}).get("model") or {}).get("display_name")
        name = f"{entry.get('kind')} ({scope})" if scope else str(entry.get("kind"))
        limits.append({"name": name, "percent": entry.get("percent_precise", entry.get("percent")) or 0,
                       "resets_at": entry.get("resets_at")})
    if not limits:
        for name in ("five_hour", "seven_day"):
            block = body.get(name) or {}
            limits.append({"name": name, "percent": block.get("utilization") or 0, "resets_at": block.get("resets_at")})
    return limits


def session_is_empty(session: dict, now: dt.datetime) -> bool:
    resets = parse_time(session.get("resets_at"))
    return resets is None or resets <= now or not session.get("utilization")


def needs_alert(session: dict, now: dt.datetime, account: dict) -> bool:
    resets = parse_time(session.get("resets_at"))
    if resets is None:
        return False
    remaining = dt.timedelta(minutes=account["alert_min_remaining_minutes"])
    return (session.get("utilization") or 0) >= account["alert_percent"] and resets - now > remaining


def notify(account: dict, title: str, message: str) -> None:
    text = f"[{account['name']}] {message}"
    script = f"display notification {json.dumps(text)} with title {json.dumps(title)} sound name \"Sosumi\""
    result = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True)
    if result.returncode != 0:
        log("mac_notify_failed", account=account["name"], error=result.stderr.strip())


def claude_processes(account: dict) -> List[int]:
    """PIDs of Claude Code processes signed in to the watched account, matched on CLAUDE_CONFIG_DIR."""
    dirs = {Path(d) for d in guarded_dirs(account)}
    found = subprocess.run(["/usr/bin/pgrep", "-x", "claude"], capture_output=True, text=True)
    pids = [int(p) for p in found.stdout.split()]
    if not pids:
        return []
    listing = subprocess.run(["/bin/ps", "eww", "-o", "pid=,command=", "-p", ",".join(map(str, pids))],
                             capture_output=True, text=True)
    matched = []
    for line in listing.stdout.splitlines():
        pid, _, command = line.strip().partition(" ")
        env_dir = re.search(r"(?:^|\s)CLAUDE_CONFIG_DIR=(\S+)", command)
        process_dir = env_dir.group(1) if env_dir else str(DEFAULT_CLAUDE_DIR)
        if Path(process_dir).expanduser() in dirs:
            matched.append(int(pid))
    return matched


def signal_all(account: dict, pids: List[int], sig: int) -> List[int]:
    reached = []
    for pid in pids:
        try:
            os.kill(pid, sig)
            reached.append(pid)
        except ProcessLookupError:
            continue
        except PermissionError as exc:
            log("signal_denied", account=account["name"], pid=pid, signal=sig, error=repr(exc))
    return reached


def pause(account: dict, reason: str, until: dt.datetime) -> None:
    frozen = signal_all(account, claude_processes(account), signal.SIGSTOP)
    local_until = until.astimezone().strftime("%a %H:%M")
    write_json(state_file(account, "pause.json"), {"reason": reason, "until": until.isoformat(timespec="seconds"),
                                                   "until_local": local_until, "pids": frozen})
    log("paused", account=account["name"], reason=reason, until=until.isoformat(timespec="seconds"), frozen=frozen)
    notify(account, "Claude Code paused",
           f"{reason}. {len(frozen)} session(s) frozen until {local_until} to avoid usage credits.")


def resume(account: dict, why: str) -> None:
    pause_path = state_file(account, "pause.json")
    pids = set(read_json(pause_path).get("pids", [])) | set(claude_processes(account))
    resumed = signal_all(account, sorted(pids), signal.SIGCONT)
    pause_path.unlink(missing_ok=True)
    log("resumed", account=account["name"], why=why, processes=resumed)
    notify(account, "Claude Code resumed", f"{why}. {len(resumed)} session(s) unfrozen.")


def enforce(account: dict, body: dict, previous: dict, now: dt.datetime) -> None:
    """Pause on a reached limit or on credits being spent; freeze sessions started while paused."""
    pause_path = state_file(account, "pause.json")
    if account["credits_allowed"]:
        if pause_path.exists():
            resume(account, "usage credits allowed")
        return
    limits = all_limits(body)
    hit = [l for l in limits if l["percent"] >= 100]
    credits_now = (body.get("extra_usage") or {}).get("used_credits")
    credits_before = previous.get("used_credits")
    credits_rising = credits_now is not None and credits_before is not None and credits_now > credits_before

    if pause_path.exists():
        late = signal_all(account, claude_processes(account), signal.SIGSTOP)
        state = read_json(pause_path)
        known = set(state.get("pids", []))
        if set(late) - known:
            write_json(pause_path, {**state, "pids": sorted(known | set(late))})
            log("froze_new_sessions", account=account["name"], pids=sorted(set(late) - known))
        return
    if not hit and not credits_rising:
        return
    resets = [parse_time(l["resets_at"]) for l in hit if l["resets_at"]]
    session_reset = parse_time((body.get("five_hour") or {}).get("resets_at"))
    until = max(resets) if resets else (session_reset or now + dt.timedelta(minutes=30))
    if hit:
        reason = "Limit reached: " + ", ".join(l["name"] for l in hit)
    else:
        reason = f"Usage credits being spent ({credits_before} -> {credits_now})"
    pause(account, reason, until)


def record_sample(account: dict, session: dict, now: dt.datetime) -> None:
    """Appends the session percent to samples.json for the app's pace chart; a new reset time starts a new series.
    Past the cap every other older point is dropped, so the series still spans the whole window."""
    resets_at = limit_view(session)["resets_at"]
    if resets_at is None:
        return
    path = state_file(account, "samples.json")
    series = read_json(path)
    points = series.get("points", []) if series.get("resets_at") == resets_at else []
    points.append([now.isoformat(timespec="seconds"), session.get("utilization") or 0])
    if len(points) > MAX_SAMPLES:
        points = points[:-1:2] + points[-1:]
        log("samples_thinned", account=account["name"], kept=len(points))
    write_json(path, {"resets_at": resets_at, "points": points})


def is_due(previous: dict, now: dt.datetime, account: dict, interval_minutes: int) -> bool:
    if previous.get("error"):
        retry_at = parse_time(previous.get("retry_at"))
        return retry_at is None or now >= retry_at
    fetched = parse_time(previous.get("fetched_at"))
    if fetched is None:
        return True
    fast = state_file(account, "pause.json").exists() or max(
        [(previous.get(k) or {}).get("utilization") or 0 for k in ("session", "weekly")] + [0]
    ) >= FAST_FROM_PERCENT
    interval = FAST_INTERVAL if fast else dt.timedelta(minutes=interval_minutes)
    return now - fetched >= interval - dt.timedelta(seconds=5)


def check_account(account: dict, interval_minutes: int, force: bool) -> Optional[str]:
    """Fetches when due and returns the error text of a failed fetch."""
    name = account["name"]
    pause_path = state_file(account, "pause.json")
    cache_path = state_file(account, "usage.json")
    now = dt.datetime.now(dt.timezone.utc)
    if pause_path.exists():
        until = parse_time(read_json(pause_path).get("until"))
        if until is None or now >= until:
            resume(account, "limit reset")
    previous = read_json(cache_path)
    if not force and not is_due(previous, now, account, interval_minutes):
        return
    try:
        body = fetch_usage(account)
    except UsageError as exc:
        failures = (previous.get("failures") or 0) + 1 if previous.get("error") else 1
        wait = (dt.timedelta(seconds=exc.retry_after) if exc.retry_after
                else min(dt.timedelta(minutes=2 ** failures), MAX_BACKOFF))
        retry_at = now + wait
        error = f"{exc}, next try {retry_at.astimezone():%H:%M}"
        log("check_failed", account=name, error=str(exc), failures=failures,
            retry_at=retry_at.isoformat(timespec="seconds"))
        write_json(cache_path, {**previous, "error": error, "failures": failures,
                                "failed_at": now.isoformat(timespec="seconds"),
                                "retry_at": retry_at.isoformat(timespec="seconds")})
        return error
    session = body["five_hour"]
    write_json(cache_path, {
        "fetched_at": now.isoformat(timespec="seconds"),
        "session": limit_view(session),
        "weekly": limit_view(body.get("seven_day")),
        "used_credits": (body.get("extra_usage") or {}).get("used_credits"),
        "error": None,
    })
    percent = session.get("utilization")
    old_percent = (previous.get("session") or {}).get("utilization")
    if old_percent is None or int(old_percent) != int(percent or 0) or previous.get("error"):
        log("check", account=name, utilization=percent, resets_at=session.get("resets_at"))
    record_sample(account, session, now)

    enforce(account, body, previous, now)

    if pause_path.exists() or not needs_alert(session, now, account):
        return
    reset = parse_time(session["resets_at"])
    window = reset.strftime("%Y-%m-%dT%H:%M")
    state_path = state_file(account, "state.json")
    if read_json(state_path).get("alerted_window") == window:
        return
    minutes_left = int((reset - now).total_seconds() // 60)
    notify(account, "Claude usage high",
           f"Session at {percent:.0f}% with {minutes_left} min left (resets {reset.astimezone():%H:%M}). "
           "Avoid long-running tasks until then.")
    write_json(state_path, {"alerted_window": window})
    log("alert_sent", account=name, utilization=percent, minutes_left=minutes_left)


def check(force: bool = False) -> List[str]:
    config = load_config()
    failures = []
    for account in config["accounts"]:
        try:
            error = check_account(account, config["check_interval_minutes"], force)
        except Exception as exc:
            log("check_error", account=account["name"], error=repr(exc))
            error = repr(exc)
        if error:
            failures.append(f"{account['name']}: {error}")
    return failures


def refresh() -> None:
    """Fetches every account now; failures go to stderr with exit 1 so the menu shows them."""
    failures = check(force=True)
    if failures:
        sys.exit("; ".join(failures))
    print("Usage updated")


def claude_binary() -> str:
    found = shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")
    if not Path(found).exists():
        sys.exit("claude not found on PATH; install Claude Code first")
    return found


def start(name: str, manual: bool = False) -> None:
    """Send "hi" when no session window is running; prints a one-line result for the menu app."""
    account = find_account(load_config(), name)
    if account["schedule_paused"] and not manual:
        log("start_skipped", account=name, reason="schedule_paused")
        print("Schedule paused, start skipped")
        return
    now = dt.datetime.now(dt.timezone.utc)
    try:
        session = fetch_usage(account)["five_hour"]
    except UsageError as exc:
        log("start_usage_unknown", account=name, error=str(exc), action="sending hi anyway")
        print(send_hi(account))
        return
    if session_is_empty(session, now):
        log("start_session_empty", account=name, utilization=session.get("utilization"))
        print(send_hi(account))
    else:
        log("start_session_active", account=name, utilization=session.get("utilization"),
            resets_at=session.get("resets_at"))
        print(f"Session already running, resets {parse_time(session['resets_at']).astimezone():%H:%M}")


def send_hi(account: dict) -> str:
    """Starts the session and returns the result line; a failure is logged, notified and exits non-zero."""
    name = account["name"]
    if state_file(account, "pause.json").exists():
        log("hi_skipped", account=name, reason="paused")
        return "Claude Code is paused at a limit, session not started"
    env = {**os.environ}
    if is_default_dir(account["claude_config_dir"]):
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = account["claude_config_dir"]
    try:
        result = subprocess.run([claude_binary(), "-p", "hi", "--model", "haiku", "--safe-mode", "--tools", "",
                                 "--system-prompt", "Reply with one word.", "--no-session-persistence"],
                                cwd=CORE_DIR, env=env, capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log("hi_failed", account=name, error=repr(exc))
        notify(account, "Sip", f"Session start failed: {exc}")
        sys.exit(f"session start failed: {exc}")
    if result.returncode != 0:
        log("hi_failed", account=name, code=result.returncode, stderr=result.stderr.strip()[-300:])
        notify(account, "Sip", f"Session start failed, see {LOG_FILE}")
        sys.exit(f"session start failed (exit {result.returncode}), see {LOG_FILE}")
    log("hi_sent", account=name)
    return "Session started"


def is_ours(command: object) -> bool:
    """True for a hook or statusLine command that runs one of this repo's scripts, from any clone location."""
    if not isinstance(command, str):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    return any(token.endswith(OWN_SCRIPT_SUFFIXES) for token in tokens)


def load_settings(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        settings = json.loads(path.read_text())
    except ValueError as exc:
        sys.exit(f"{path} is not valid JSON, not touching it: {exc}")
    if not isinstance(settings, dict):
        sys.exit(f"{path} is not a JSON object, not touching it")
    return settings


def hook_group(command: str, matcher: Optional[str] = None) -> dict:
    group = {"hooks": [{"type": "command", "command": command}]}
    if matcher:
        group["matcher"] = matcher
    return group


def apply_auto_compact_window(account: dict, settings: dict, enabled: bool) -> None:
    """Write autoCompactWindow when configured; remove it only while the value is still the one Sip wrote."""
    ours_path = state_file(account, "auto_compact.json")
    wrote = read_json(ours_path).get("value")
    window = account.get("auto_compact_window") if enabled else None
    if window is not None:
        settings["autoCompactWindow"] = window
        write_json(ours_path, {"value": window})
        log("auto_compact_window_set", account=account["name"], value=window)
    elif wrote is not None:
        if settings.get("autoCompactWindow") == wrote:
            del settings["autoCompactWindow"]
            log("auto_compact_window_removed", account=account["name"], value=wrote)
        ours_path.unlink()


def apply_subagent_model(account: dict, settings: dict, model: Optional[str]) -> None:
    """Set env.CLAUDE_CODE_SUBAGENT_MODEL when configured; remove it only while the value is still the one Sip wrote."""
    ours_path = state_file(account, "subagent_model.json")
    wrote = read_json(ours_path).get("value")
    env = settings.get("env")
    if env is not None and not isinstance(env, dict):
        sys.exit(f"{account['name']}: settings.json env is not an object, not touching it")
    if model is not None:
        settings.setdefault("env", {})[SUBAGENT_MODEL_ENV] = model
        write_json(ours_path, {"value": model})
        log("subagent_model_set", account=account["name"], value=model)
        return
    if wrote is None:
        return
    if env is not None and env.get(SUBAGENT_MODEL_ENV) == wrote:
        del env[SUBAGENT_MODEL_ENV]
        if not env:
            del settings["env"]
        log("subagent_model_removed", account=account["name"], value=wrote)
    ours_path.unlink()


def apply_settings(account: dict, enabled: bool, assist: dict) -> None:
    for config_dir in guarded_dirs(account):
        apply_dir_settings(account, config_dir, enabled, assist)


def apply_dir_settings(account: dict, config_dir: str, enabled: bool, assist: dict) -> None:
    """Add or remove this repo's hooks and statusline in one settings.json, leaving everything else alone.
    A shared dir gets the hooks only; its statusline, env and compact settings stay its owner's."""
    path = Path(config_dir) / "settings.json"
    if not enabled and not path.exists():
        return
    settings = load_settings(path)
    hooks = settings.get("hooks") or {}
    for event in list(hooks):
        groups = [g for g in hooks[event] if not any(is_ours(h.get("command")) for h in g.get("hooks", []))]
        if groups:
            hooks[event] = groups
        else:
            del hooks[event]
    if enabled:
        pause_command = f"{shlex.quote(str(HOOK_SCRIPT))} {account['name']}"
        context_command = f"{python_binary()} {shlex.quote(str(CONTEXT_HOOK_SCRIPT))} {account['name']}"
        hooks.setdefault("UserPromptSubmit", []).extend([hook_group(pause_command), hook_group(context_command)])
        hooks.setdefault("PreToolUse", []).append(hook_group(pause_command, "*"))
    if hooks:
        settings["hooks"] = hooks
    else:
        settings.pop("hooks", None)

    if config_dir == account["claude_config_dir"]:
        apply_owner_settings(account, settings, enabled, assist)
    if path.exists():
        shutil.copy2(path, path.with_name("settings.json.sip-backup"))
    write_json(path, settings)
    log("settings_installed" if enabled else "settings_cleaned", account=account["name"], settings=str(path))


def apply_owner_settings(account: dict, settings: dict, enabled: bool, assist: dict) -> None:
    apply_auto_compact_window(account, settings, enabled)
    apply_subagent_model(account, settings, assist["subagent_model"] if enabled else None)

    statusline = settings.get("statusLine")
    if enabled and (statusline is None or is_ours(statusline.get("command"))):
        settings["statusLine"] = {"type": "command",
                                  "command": f"{python_binary()} {shlex.quote(str(STATUSLINE_SCRIPT))}"}
        log("statusline_installed", account=account["name"])
    elif enabled and not is_ours(statusline.get("command")):
        log("statusline_kept_existing", account=account["name"], command=statusline.get("command"))
        print(f"[{account['name']}] kept your existing statusLine; Sip's statusline was not installed")
    elif not enabled and statusline is not None and is_ours(statusline.get("command")):
        del settings["statusLine"]
        log("statusline_removed", account=account["name"])


def python_binary() -> str:
    """Prefers a python3 outside Xcode: the /usr/bin/python3 shim exits 69 after an Xcode update until its license is accepted."""
    return next(p for p in PYTHON_CANDIDATES if os.access(p, os.X_OK))


def agent_plist(label: str, args: list, schedule: dict) -> dict:
    return {
        "Label": label,
        "ProgramArguments": args,
        "EnvironmentVariables": {"PATH": f"{Path(claude_binary()).parent}:/usr/bin:/bin:/usr/sbin:/sbin"},
        "StandardOutPath": str(LOG_DIR / "launchd.log"),
        "StandardErrorPath": str(LOG_DIR / "launchd.log"),
        **schedule,
    }


def start_agents(config: dict) -> dict:
    script = [python_binary(), str(Path(__file__).resolve())]
    agents = {}
    for account in config["accounts"]:
        if account["start_times"]:
            label = f"{LABEL_PREFIX}.start.{account['name']}"
            agents[label] = agent_plist(label, script + ["start", account["name"]], {
                "StartCalendarInterval": [{"Hour": int(t[:2]), "Minute": int(t[3:])} for t in account["start_times"]],
            })
    return agents


def unload_agents(prefix: str) -> None:
    domain = f"gui/{os.getuid()}"
    for plist in AGENTS_DIR.glob(f"{prefix}*.plist"):
        subprocess.run(["/bin/launchctl", "bootout", f"{domain}/{plist.stem}"], capture_output=True)
        plist.unlink()


def load_agents(agents: dict) -> None:
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    for label, data in agents.items():
        path = AGENTS_DIR / f"{label}.plist"
        with path.open("wb") as fh:
            plistlib.dump(data, fh)
        result = subprocess.run(["/bin/launchctl", "bootstrap", domain, str(path)], capture_output=True, text=True)
        if result.returncode != 0:
            sys.exit(f"launchctl bootstrap {label} failed: {result.stderr.strip()}")


def schedule() -> None:
    config = load_config()
    agents = start_agents(config)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    unload_agents(f"{LABEL_PREFIX}.start.")
    load_agents(agents)
    log("scheduled", agents=sorted(agents))
    print(f"scheduled: {', '.join(sorted(agents)) or 'no start times'}")


def install() -> None:
    migrate_repo_data()
    if not CONFIG_FILE.exists():
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(EXAMPLE_CONFIG, CONFIG_FILE)
        sys.exit(f"created {CONFIG_FILE} from the example; edit it, then run install again")
    config = load_config()
    for account in config["accounts"]:
        missing = [d for d in guarded_dirs(account) if not Path(d).is_dir()]
        if missing:
            sys.exit(f"account {account['name']}: config dir does not exist: {', '.join(missing)}")
    script = [python_binary(), str(Path(__file__).resolve())]
    check_label = f"{LABEL_PREFIX}.check"
    agents = {check_label: agent_plist(check_label, script + ["check"], {"StartInterval": 60, "RunAtLoad": True})}
    agents.update(start_agents(config))
    if APP_BINARY.exists():
        agents[f"{LABEL_PREFIX}.app"] = {"Label": f"{LABEL_PREFIX}.app",
                                         "ProgramArguments": [str(APP_BINARY)], "RunAtLoad": True}

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    unload_agents(LEGACY_LABEL_PREFIX)
    unload_agents(LABEL_PREFIX)
    for account in config["accounts"]:
        apply_settings(account, True, config["token_assist"])
    load_agents(agents)
    log("installed", agents=sorted(agents), accounts=[a["name"] for a in config["accounts"]])
    print(f"loaded: {', '.join(sorted(agents))}")
    for account in config["accounts"]:
        print(f"watching {account['name']}: {', '.join(guarded_dirs(account))}; start times: "
              f"{', '.join(account['start_times']) or 'none'}; credits allowed: {account['credits_allowed']}")


def uninstall() -> None:
    config = load_config()
    unload_agents(LEGACY_LABEL_PREFIX)
    unload_agents(LABEL_PREFIX)
    for account in config["accounts"]:
        if state_file(account, "pause.json").exists():
            resume(account, "Sip uninstalled")
        apply_settings(account, False, config["token_assist"])
    log("uninstalled", accounts=[a["name"] for a in config["accounts"]])
    print("Sip agents, hooks and statusline removed")


COMMANDS = {"check": check, "refresh": refresh, "schedule": schedule,
            "install": install, "uninstall": uninstall}
USAGE = "usage: sip.py start <account> [--now]|check|refresh|schedule|install|uninstall"


if __name__ == "__main__":
    if len(sys.argv) in (3, 4) and sys.argv[1] == "start" and sys.argv[3:] in ([], ["--now"]):
        start(sys.argv[2], manual=len(sys.argv) == 4)
    elif len(sys.argv) == 2 and sys.argv[1] in COMMANDS:
        COMMANDS[sys.argv[1]]()
    else:
        sys.exit(USAGE)
