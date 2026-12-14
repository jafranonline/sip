#!/usr/bin/python3
"""Velocity claude-usage module: watch a Claude plan's usage, start sessions on schedule,
and keep Claude Code off usage credits.

usage_guard.py start      send "Hi" if the 5-hour session is empty
usage_guard.py check      scheduled every minute; fetches usage when due, alerts, pauses, resumes
usage_guard.py refresh    fetch usage now (menu "Refresh now")
usage_guard.py install    write and load the LaunchAgents and the pause hook from config.json
usage_guard.py uninstall  remove agents and hook, resume anything paused
"""
import datetime as dt
import hashlib
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import List, Optional

MODULE_DIR = Path(__file__).resolve().parent
ROOT_DIR = MODULE_DIR.parent
LOG_FILE = MODULE_DIR / "logs" / "guard.log"
STATE_FILE = MODULE_DIR / "state.json"
CACHE_FILE = MODULE_DIR / "usage.json"
PAUSE_FILE = MODULE_DIR / "pause.json"
CONFIG_FILE = MODULE_DIR / "config.json"
EXAMPLE_CONFIG = MODULE_DIR / "config.example.json"
HOOK_SCRIPT = MODULE_DIR / "hook.sh"
APP_BINARY = ROOT_DIR / "build" / "Velocity.app" / "Contents" / "MacOS" / "Velocity"
AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
LABEL_PREFIX = "dev.velocity"
OWNED_LABELS = [f"{LABEL_PREFIX}.{name}" for name in ("app", "claude-start", "claude-check")]
DEFAULT_CLAUDE_DIR = Path.home() / ".claude"

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
FAST_INTERVAL = dt.timedelta(minutes=1)
FAST_FROM_PERCENT = 90.0

DEFAULTS = {
    "claude_config_dir": "~/.claude",
    "start_times": [],
    "credits_allowed": False,
    "check_interval_minutes": 5,
    "alert_percent": 90,
    "alert_min_remaining_minutes": 60,
    "telegram_token_keychain_item": "",
    "telegram_chat_keychain_item": "",
}


class UsageError(Exception):
    pass


def log(event: str, **fields) -> None:
    LOG_FILE.parent.mkdir(exist_ok=True)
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
        log("json_unreadable", file=path.name, error=repr(exc))
        return {}


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def load_config() -> dict:
    config = {**DEFAULTS, **read_json(CONFIG_FILE)}
    bad = [t for t in config["start_times"] if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(t))]
    if bad:
        sys.exit(f"config.json: start_times must be HH:MM, got {bad}")
    if not isinstance(config["check_interval_minutes"], int) or config["check_interval_minutes"] < 1:
        sys.exit("config.json: check_interval_minutes must be a positive integer")
    config["claude_config_dir"] = str(Path(config["claude_config_dir"]).expanduser())
    return config


def is_default_dir(config_dir: str) -> bool:
    return Path(config_dir) == DEFAULT_CLAUDE_DIR


def keychain(service: str) -> Optional[str]:
    if not service:
        return None
    result = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", service, "-w"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def access_token(config: dict) -> str:
    """Claude Code keeps its login under a service name suffixed with a hash of a non-default config dir."""
    config_dir = config["claude_config_dir"]
    plain = "Claude Code-credentials"
    suffixed = f"{plain}-{hashlib.sha256(config_dir.encode()).hexdigest()[:8]}"
    services = [plain] if is_default_dir(config_dir) else [suffixed, plain]
    for service in services:
        raw = keychain(service)
        if raw is None:
            continue
        try:
            return json.loads(raw)["claudeAiOauth"]["accessToken"]
        except (ValueError, KeyError) as exc:
            raise UsageError(f"unexpected credential format in {service}: {exc!r}")
    raise UsageError(f"no readable Claude Code login in keychain (tried {services})")


def fetch_usage(config: dict) -> dict:
    request = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {access_token(config)}",
        "anthropic-beta": "oauth-2025-04-20",
    })
    try:
        with urllib.request.urlopen(request, timeout=20) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as exc:
        raise UsageError(f"usage endpoint returned HTTP {exc.code}")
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


def needs_alert(session: dict, now: dt.datetime, config: dict) -> bool:
    resets = parse_time(session.get("resets_at"))
    if resets is None:
        return False
    remaining = dt.timedelta(minutes=config["alert_min_remaining_minutes"])
    return (session.get("utilization") or 0) >= config["alert_percent"] and resets - now > remaining


def notify(config: dict, title: str, message: str) -> None:
    script = f"display notification {json.dumps(message)} with title {json.dumps(title)} sound name \"Sosumi\""
    result = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True)
    if result.returncode != 0:
        log("mac_notify_failed", error=result.stderr.strip())

    token = keychain(config["telegram_token_keychain_item"])
    chat = keychain(config["telegram_chat_keychain_item"])
    if not token or not chat:
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": f"{title}: {message}"}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20).close()
    except (urllib.error.URLError, TimeoutError) as exc:
        log("telegram_failed", http=getattr(exc, "code", None), error=type(exc).__name__)


def claude_processes(config_dir: str) -> List[int]:
    """PIDs of Claude Code processes signed in to the watched account, matched on CLAUDE_CONFIG_DIR."""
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
        if Path(process_dir).expanduser() == Path(config_dir):
            matched.append(int(pid))
    return matched


def signal_all(pids: List[int], sig: int) -> List[int]:
    reached = []
    for pid in pids:
        try:
            os.kill(pid, sig)
            reached.append(pid)
        except ProcessLookupError:
            continue
        except PermissionError as exc:
            log("signal_denied", pid=pid, signal=sig, error=repr(exc))
    return reached


def pause(config: dict, reason: str, until: dt.datetime) -> None:
    frozen = signal_all(claude_processes(config["claude_config_dir"]), signal.SIGSTOP)
    local_until = until.astimezone().strftime("%a %H:%M")
    write_json(PAUSE_FILE, {"reason": reason, "until": until.isoformat(timespec="seconds"),
                            "until_local": local_until, "pids": frozen})
    log("paused", reason=reason, until=until.isoformat(timespec="seconds"), frozen=frozen)
    notify(config, "Claude Code paused",
           f"{reason}. {len(frozen)} session(s) frozen until {local_until} to avoid usage credits.")


def resume(config: dict, why: str) -> None:
    state = read_json(PAUSE_FILE)
    pids = set(state.get("pids", [])) | set(claude_processes(config["claude_config_dir"]))
    resumed = signal_all(sorted(pids), signal.SIGCONT)
    PAUSE_FILE.unlink(missing_ok=True)
    log("resumed", why=why, processes=resumed)
    notify(config, "Claude Code resumed", f"{why}. {len(resumed)} session(s) unfrozen.")


def enforce(config: dict, body: dict, previous: dict, now: dt.datetime) -> None:
    """Pause on a reached limit or on credits being spent; freeze sessions started while paused."""
    if config["credits_allowed"]:
        if PAUSE_FILE.exists():
            resume(config, "usage credits allowed")
        return
    limits = all_limits(body)
    hit = [l for l in limits if l["percent"] >= 100]
    credits_now = (body.get("extra_usage") or {}).get("used_credits")
    credits_before = previous.get("used_credits")
    credits_rising = credits_now is not None and credits_before is not None and credits_now > credits_before

    if PAUSE_FILE.exists():
        late = signal_all(claude_processes(config["claude_config_dir"]), signal.SIGSTOP)
        known = set(read_json(PAUSE_FILE).get("pids", []))
        if set(late) - known:
            state = read_json(PAUSE_FILE)
            write_json(PAUSE_FILE, {**state, "pids": sorted(known | set(late))})
            log("froze_new_sessions", pids=sorted(set(late) - known))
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
    pause(config, reason, until)


def is_due(previous: dict, now: dt.datetime, config: dict) -> bool:
    fetched = parse_time(previous.get("fetched_at"))
    if fetched is None or previous.get("error"):
        return True
    fast = PAUSE_FILE.exists() or max(
        [(previous.get(k) or {}).get("utilization") or 0 for k in ("session", "weekly")] + [0]
    ) >= FAST_FROM_PERCENT
    interval = FAST_INTERVAL if fast else dt.timedelta(minutes=config["check_interval_minutes"])
    return now - fetched >= interval - dt.timedelta(seconds=5)


def check(force: bool = False) -> None:
    config = load_config()
    now = dt.datetime.now(dt.timezone.utc)
    if PAUSE_FILE.exists():
        until = parse_time(read_json(PAUSE_FILE).get("until"))
        if until is None or now >= until:
            resume(config, "limit reset")
    previous = read_json(CACHE_FILE)
    if not force and not is_due(previous, now, config):
        return
    try:
        body = fetch_usage(config)
    except UsageError as exc:
        log("check_failed", error=str(exc))
        write_json(CACHE_FILE, {**previous, "error": str(exc), "failed_at": now.isoformat(timespec="seconds")})
        return
    session = body["five_hour"]
    write_json(CACHE_FILE, {
        "fetched_at": now.isoformat(timespec="seconds"),
        "session": limit_view(session),
        "weekly": limit_view(body.get("seven_day")),
        "used_credits": (body.get("extra_usage") or {}).get("used_credits"),
        "error": None,
    })
    percent = session.get("utilization")
    old_percent = (previous.get("session") or {}).get("utilization")
    if old_percent is None or int(old_percent) != int(percent or 0) or previous.get("error"):
        log("check", utilization=percent, resets_at=session.get("resets_at"))

    enforce(config, body, previous, now)

    if PAUSE_FILE.exists() or not needs_alert(session, now, config):
        return
    reset = parse_time(session["resets_at"])
    window = reset.strftime("%Y-%m-%dT%H:%M")
    if read_json(STATE_FILE).get("alerted_window") == window:
        return
    minutes_left = int((reset - now).total_seconds() // 60)
    notify(config, "Claude usage high",
           f"Session at {percent:.0f}% with {minutes_left} min left (resets {reset.astimezone():%H:%M}). "
           "Avoid long-running tasks until then.")
    write_json(STATE_FILE, {"alerted_window": window})
    log("alert_sent", utilization=percent, minutes_left=minutes_left)


def claude_binary() -> str:
    found = shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")
    if not Path(found).exists():
        sys.exit("claude not found on PATH; install Claude Code first")
    return found


def start() -> None:
    config = load_config()
    now = dt.datetime.now(dt.timezone.utc)
    try:
        session = fetch_usage(config)["five_hour"]
    except UsageError as exc:
        log("start_usage_unknown", error=str(exc), action="sending hi anyway")
        send_hi(config)
        return
    if session_is_empty(session, now):
        log("start_session_empty", utilization=session.get("utilization"))
        send_hi(config)
    else:
        log("start_session_active", utilization=session.get("utilization"), resets_at=session.get("resets_at"))


def send_hi(config: dict) -> None:
    if PAUSE_FILE.exists():
        log("hi_skipped", reason="paused")
        return
    env = {**os.environ}
    if is_default_dir(config["claude_config_dir"]):
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = config["claude_config_dir"]
    try:
        result = subprocess.run([claude_binary(), "-p", "Hi", "--model", "haiku"],
                                cwd=MODULE_DIR, env=env, capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log("hi_failed", error=repr(exc))
        notify(config, "Velocity", f"Session start failed: {exc}")
        return
    if result.returncode != 0:
        log("hi_failed", code=result.returncode, stderr=result.stderr.strip()[-300:])
        notify(config, "Velocity", "Session start failed, see claude-usage/logs/guard.log")
        return
    log("hi_sent")


def settings_path(config: dict) -> Path:
    return Path(config["claude_config_dir"]) / "settings.json"


def set_pause_hook(config: dict, enabled: bool) -> None:
    """Add or remove the pause gate in the watched account's settings.json, leaving other hooks alone."""
    path = settings_path(config)
    settings = read_json(path) if path.exists() else {}
    hooks = settings.setdefault("hooks", {})
    command = str(HOOK_SCRIPT)
    for event in ("UserPromptSubmit", "PreToolUse"):
        groups = [g for g in hooks.get(event, [])
                  if not any(h.get("command") == command for h in g.get("hooks", []))]
        if enabled:
            group = {"hooks": [{"type": "command", "command": command}]}
            if event == "PreToolUse":
                group["matcher"] = "*"
            groups.append(group)
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    if not hooks:
        settings.pop("hooks")
    if path.exists():
        shutil.copy2(path, path.with_name("settings.json.velocity-backup"))
    write_json(path, settings)
    log("hook_" + ("installed" if enabled else "removed"), settings=str(path))


def agent_plist(label: str, args: list, schedule: dict, claude_dir: str) -> dict:
    env = {"PATH": f"{Path(claude_binary()).parent}:/usr/bin:/bin:/usr/sbin:/sbin"}
    if not is_default_dir(claude_dir):
        env["CLAUDE_CONFIG_DIR"] = claude_dir
    return {
        "Label": label,
        "ProgramArguments": args,
        "EnvironmentVariables": env,
        "StandardOutPath": str(MODULE_DIR / "logs" / "launchd.log"),
        "StandardErrorPath": str(MODULE_DIR / "logs" / "launchd.log"),
        **schedule,
    }


def unload_agents() -> None:
    domain = f"gui/{os.getuid()}"
    for label in OWNED_LABELS:
        subprocess.run(["/bin/launchctl", "bootout", f"{domain}/{label}"], capture_output=True)
        (AGENTS_DIR / f"{label}.plist").unlink(missing_ok=True)


def install() -> None:
    if not CONFIG_FILE.exists():
        shutil.copy2(EXAMPLE_CONFIG, CONFIG_FILE)
        print(f"created {CONFIG_FILE} from the example; edit it, then run install again")
    config = load_config()
    if not Path(config["claude_config_dir"]).is_dir():
        sys.exit(f"claude_config_dir does not exist: {config['claude_config_dir']}")
    script = ["/usr/bin/python3", str(Path(__file__).resolve())]
    claude_dir = config["claude_config_dir"]
    agents = {
        f"{LABEL_PREFIX}.claude-check": agent_plist(f"{LABEL_PREFIX}.claude-check", script + ["check"],
                                                    {"StartInterval": 60, "RunAtLoad": True}, claude_dir),
    }
    if config["start_times"]:
        agents[f"{LABEL_PREFIX}.claude-start"] = agent_plist(f"{LABEL_PREFIX}.claude-start", script + ["start"], {
            "StartCalendarInterval": [{"Hour": int(t[:2]), "Minute": int(t[3:])} for t in config["start_times"]],
        }, claude_dir)
    if APP_BINARY.exists():
        agents[f"{LABEL_PREFIX}.app"] = {"Label": f"{LABEL_PREFIX}.app",
                                         "ProgramArguments": [str(APP_BINARY)], "RunAtLoad": True}

    LOG_FILE.parent.mkdir(exist_ok=True)
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    unload_agents()
    set_pause_hook(config, True)
    domain = f"gui/{os.getuid()}"
    for label, data in agents.items():
        path = AGENTS_DIR / f"{label}.plist"
        with path.open("wb") as fh:
            plistlib.dump(data, fh)
        result = subprocess.run(["/bin/launchctl", "bootstrap", domain, str(path)], capture_output=True, text=True)
        if result.returncode != 0:
            sys.exit(f"launchctl bootstrap {label} failed: {result.stderr.strip()}")
    log("installed", agents=sorted(agents), claude_config_dir=claude_dir, start_times=config["start_times"])
    print(f"loaded: {', '.join(sorted(agents))}")
    print(f"watching: {claude_dir}; start times: {', '.join(config['start_times']) or 'none'}; "
          f"credits allowed: {config['credits_allowed']}")


def uninstall() -> None:
    config = load_config()
    unload_agents()
    if PAUSE_FILE.exists():
        resume(config, "Velocity uninstalled")
    set_pause_hook(config, False)
    log("uninstalled")
    print("Velocity claude-usage agents and hook removed")


if __name__ == "__main__":
    commands = {"start": start, "check": check, "refresh": lambda: check(force=True),
                "install": install, "uninstall": uninstall}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit("usage: usage_guard.py start|check|refresh|install|uninstall")
    commands[sys.argv[1]]()
