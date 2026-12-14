#!/usr/bin/python3
"""Sip gateway: a localhost REST + SSE server that runs the official `claude` CLI headless on one of your
own accounts, so your own tools can use your Claude Code login. Binds 127.0.0.1 only; needs a bearer token.

gateway.py serve    run the server (the dev.sip.gateway LaunchAgent runs this; needs gateway.enabled in config.json)
gateway.py token    print the bearer token, creating gateway/state/token on first use

POST /v1/messages   prompt in, answer out (JSON, or SSE with "stream": true)
GET  /v1/usage      per-account usage and pause state
GET  /health        liveness, no token
"""
import hmac
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "claude-usage"))
import usage_guard  # noqa: E402

GATEWAY_DIR = Path(__file__).resolve().parent
STATE_DIR = GATEWAY_DIR / "state"
LOG_FILE = GATEWAY_DIR / "logs" / "gateway.log"

HOST = "127.0.0.1"
MAX_BODY_BYTES = 8 * 1024 * 1024
KILL_GRACE_SECONDS = 5
STDERR_TAIL_BYTES = 2048
SETTINGS_DEFAULTS = {
    "enabled": False,
    "port": 17600,
    "allowed_origins": [],
    "allowed_roots": [],
    "max_concurrent": 2,
    "timeout_seconds": 600,
}


class ApiError(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status = status
        self.payload = {"error": message, **extra}


class ClientGone(Exception):
    pass


def positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def string_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def load_settings(raw_config: dict) -> dict:
    """The validated `gateway` block of config.json with defaults filled in; exits with a message when it is wrong."""
    raw = raw_config.get("gateway")
    if raw is None:
        sys.exit("config.json: no gateway block; copy it from config.example.json and set enabled to true")
    if not isinstance(raw, dict):
        sys.exit("config.json: gateway must be an object")
    settings = {**SETTINGS_DEFAULTS, **raw}
    if settings["enabled"] is not True:
        sys.exit("config.json: gateway.enabled is not true, the gateway is off")
    if not positive_int(settings["port"]) or settings["port"] > 65535:
        sys.exit("config.json: gateway.port must be an integer between 1 and 65535")
    for key in ("allowed_origins", "allowed_roots"):
        if not string_list(settings[key]):
            sys.exit(f"config.json: gateway.{key} must be a list of non-empty strings")
    for key in ("max_concurrent", "timeout_seconds"):
        if not positive_int(settings[key]):
            sys.exit(f"config.json: gateway.{key} must be a positive integer")
    roots = []
    for entry in settings["allowed_roots"]:
        root = Path(entry).expanduser()
        if not root.is_absolute():
            sys.exit(f"config.json: gateway.allowed_roots entry must be an absolute path or start with ~, got {entry!r}")
        roots.append(root.resolve())
    settings["allowed_roots"] = roots
    return settings


def load_token(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        token = path.read_text().strip()
        if not token:
            sys.exit(f"{path} is empty; delete it to generate a new token")
        return token
    token = secrets.token_urlsafe(32)
    with os.fdopen(fd, "w") as fh:
        fh.write(token + "\n")
    return token


def parse_request(raw: bytes) -> dict:
    try:
        body = json.loads(raw)
    except ValueError:
        raise ApiError(400, "body is not valid JSON")
    if not isinstance(body, dict):
        raise ApiError(400, "body must be a JSON object")
    request = {"prompt": body.get("prompt"), "account": body.get("account"), "model": body.get("model"),
               "system": body.get("system"), "session_id": body.get("session_id"),
               "tools": body.get("tools", []), "cwd": body.get("cwd"), "stream": body.get("stream", False)}
    if not isinstance(request["prompt"], str) or not request["prompt"]:
        raise ApiError(400, "prompt is required and must be a non-empty string")
    for key in ("account", "model", "system", "session_id", "cwd"):
        if request[key] is not None and (not isinstance(request[key], str) or not request[key]):
            raise ApiError(400, f"{key} must be a non-empty string")
    if not string_list(request["tools"]):
        raise ApiError(400, "tools must be a list of tool names")
    if not isinstance(request["stream"], bool):
        raise ApiError(400, "stream must be true or false")
    return request


def translate(message: dict) -> List[Tuple[str, dict]]:
    """Maps one stream-json line from claude to the gateway's SSE events."""
    kind = message.get("type")
    if kind == "system" and message.get("subtype") == "init":
        return [("start", {"session_id": message.get("session_id"), "model": message.get("model")})]
    if kind == "stream_event":
        delta = (message.get("event") or {}).get("delta") or {}
        if delta.get("type") == "text_delta":
            return [("delta", {"text": delta.get("text", "")})]
    if kind == "assistant":
        blocks = (message.get("message") or {}).get("content") or []
        return [("tool", {"name": block.get("name"), "input": block.get("input")})
                for block in blocks if isinstance(block, dict) and block.get("type") == "tool_use"]
    if kind == "result":
        return [("done", reply_from_result(message))]
    return []


def reply_from_result(result: dict) -> dict:
    return {"text": result.get("result", ""), "session_id": result.get("session_id"),
            "is_error": bool(result.get("is_error")), "duration_ms": result.get("duration_ms"),
            "usage": result.get("usage")}


class ClaudeRun:
    """One headless claude process in its own process group, killed on timeout or when the caller gives up."""

    def __init__(self, command: List[str], cwd: Path, env: dict, timeout: float):
        self.command = command
        self.cwd = cwd
        self.env = env
        self.timeout = timeout
        self.timed_out = False
        self.proc = None
        self._stderr_tail = ""
        self._stderr_thread = None
        self._timer = None
        self._terminating = threading.Lock()

    @property
    def stderr_tail(self) -> str:
        return self._stderr_tail.strip()

    def __enter__(self) -> "ClaudeRun":
        try:
            self.proc = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, cwd=str(self.cwd), env=self.env, text=True,
                                         encoding="utf-8", errors="replace", start_new_session=True)
        except OSError as exc:
            raise ApiError(502, f"cannot start claude: {exc}")
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()
        self._timer = threading.Timer(self.timeout, self._on_timeout)
        self._timer.daemon = True
        self._timer.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self._timer.cancel()
        if self.proc.poll() is None:
            self.terminate()
        self.proc.wait()
        self._stderr_thread.join(timeout=KILL_GRACE_SECONDS)
        self.proc.stdout.close()

    def _drain_stderr(self) -> None:
        for chunk in iter(lambda: self.proc.stderr.read(4096), ""):
            self._stderr_tail = (self._stderr_tail + chunk)[-STDERR_TAIL_BYTES:]
        self.proc.stderr.close()

    def _on_timeout(self) -> None:
        self.timed_out = True
        self.terminate()

    def _signal_group(self, sig: int) -> None:
        try:
            os.killpg(self.proc.pid, sig)
        except ProcessLookupError:
            pass

    def terminate(self) -> None:
        if not self._terminating.acquire(blocking=False):
            return
        self._signal_group(signal.SIGTERM)
        try:
            self.proc.wait(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        self._signal_group(signal.SIGKILL)

    def send_prompt(self, prompt: str) -> Optional[str]:
        """Writes the prompt to stdin and closes it; returns a reason when claude is already gone."""
        try:
            self.proc.stdin.write(prompt)
            self.proc.stdin.close()
        except (BrokenPipeError, ValueError) as exc:
            return f"stdin closed early: {exc!r}"
        return None

    def messages(self, bad_line_log) -> Iterator[dict]:
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                bad_line_log(len(line))
                continue
            if isinstance(message, dict):
                yield message

    def exit_code(self) -> int:
        code = self.proc.wait()
        self._stderr_thread.join(timeout=KILL_GRACE_SECONDS)
        return code


class Gateway:
    def __init__(self, config: dict, settings: dict, claude: str, state_dir: Path, log_file: Path):
        self.accounts = {account["name"]: account for account in config["accounts"]}
        self.default_account = config["accounts"][0]["name"]
        self.settings = settings
        self.claude = claude
        self.log_file = log_file
        self.scratch = state_dir / "scratch"
        self.scratch.mkdir(parents=True, exist_ok=True)
        self.token = load_token(state_dir / "token")
        self.slots = {name: threading.BoundedSemaphore(settings["max_concurrent"]) for name in self.accounts}
        self.log_lock = threading.Lock()

    def log(self, event: str, **fields) -> None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        parts = " ".join(f"{k}={json.dumps(v)}" for k, v in fields.items())
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        with self.log_lock, self.log_file.open("a") as fh:
            fh.write(f"{stamp} {event} {parts}".rstrip() + "\n")

    def account(self, name: Optional[str]) -> dict:
        account = self.accounts.get(name or self.default_account)
        if account is None:
            raise ApiError(404, f"no account named {name!r}")
        return account

    def working_dir(self, request: dict) -> Path:
        if request["cwd"] is None:
            if request["tools"]:
                raise ApiError(400, "tools require cwd")
            return self.scratch
        requested = Path(request["cwd"])
        if not requested.is_absolute():
            raise ApiError(400, "cwd must be an absolute path")
        resolved = requested.resolve()
        if not any(resolved.is_relative_to(root) for root in self.settings["allowed_roots"]):
            raise ApiError(403, "cwd is outside gateway.allowed_roots")
        if not resolved.is_dir():
            raise ApiError(400, "cwd is not a directory")
        return resolved

    def check_not_paused(self, account: dict) -> None:
        pause = usage_guard.state_file(account, "pause.json")
        if pause.exists():
            raise ApiError(503, f"account {account['name']} is paused at a usage limit",
                           until=usage_guard.read_json(pause).get("until"))

    def command(self, request: dict) -> List[str]:
        command = [self.claude, "-p", "--output-format", "stream-json", "--verbose", "--safe-mode",
                   "--permission-prompts", "none", "--tools", ",".join(request["tools"])]
        if request["tools"]:
            command += ["--allowedTools", ",".join(request["tools"])]
        if request["stream"]:
            command.append("--include-partial-messages")
        for flag, key in (("--model", "model"), ("--system-prompt", "system"), ("--resume", "session_id")):
            if request[key]:
                command += [flag, request[key]]
        return command

    @staticmethod
    def environment(account: dict) -> dict:
        env = dict(os.environ)
        if usage_guard.is_default_dir(account["claude_config_dir"]):
            env.pop("CLAUDE_CONFIG_DIR", None)
        else:
            env["CLAUDE_CONFIG_DIR"] = account["claude_config_dir"]
        return env

    def start_run(self, request: dict, account: dict, cwd: Path) -> ClaudeRun:
        return ClaudeRun(self.command(request), cwd, self.environment(account), self.settings["timeout_seconds"])

    def usage(self) -> List[dict]:
        entries = []
        for name, account in self.accounts.items():
            cache = usage_guard.read_json(usage_guard.state_file(account, "usage.json"))
            entries.append({"name": name, "paused": usage_guard.state_file(account, "pause.json").exists(),
                            "session": cache.get("session"), "weekly": cache.get("weekly"),
                            "fetched_at": cache.get("fetched_at")})
        return entries


class Handler(BaseHTTPRequestHandler):
    server_version = "SipGateway"

    def log_message(self, format, *args) -> None:
        pass

    def do_GET(self) -> None:
        self._dispatch()

    do_POST = do_OPTIONS = do_GET

    @property
    def gateway(self) -> Gateway:
        return self.server.gateway

    def _dispatch(self) -> None:
        started = time.monotonic()
        self.record = {"account": None, "origin": self.headers.get("Origin"), "status": None,
                       "session_id": None, "tools": None}
        self.headers_sent = False
        try:
            self._route()
        except ApiError as exc:
            self.record["error"] = str(exc)
            self._send_json(exc.status, exc.payload)
        except ClientGone:
            self.record["error"] = "client disconnected"
        except Exception as exc:
            self.record["error"] = repr(exc)
            if not self.headers_sent:
                self._send_json(500, {"error": "internal error"})
        finally:
            self.record["duration_ms"] = int((time.monotonic() - started) * 1000)
            self.gateway.log("request", method=self.command, path=self.path.split("?")[0], **self.record)

    def _route(self) -> None:
        port = self.server.server_address[1]
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            raise ApiError(403, "host not allowed")
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.gateway.settings["allowed_origins"]:
            raise ApiError(403, "origin not allowed")
        path = self.path.split("?")[0]
        if self.command == "OPTIONS":
            return self._send_empty(204)
        if self.command == "GET" and path == "/health":
            return self._send_json(200, {"ok": True})
        if path.startswith("/v1/"):
            self._require_token()
            if self.command == "GET" and path == "/v1/usage":
                return self._send_json(200, {"accounts": self.gateway.usage()})
            if self.command == "POST" and path == "/v1/messages":
                return self._messages()
        raise ApiError(404, "not found")

    def _require_token(self) -> None:
        scheme, _, supplied = (self.headers.get("Authorization") or "").partition(" ")
        if scheme != "Bearer" or not hmac.compare_digest(supplied.encode(), self.gateway.token.encode()):
            raise ApiError(401, "missing or invalid bearer token")

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise ApiError(400, "Content-Length is required")
        if length < 0:
            raise ApiError(400, "Content-Length is invalid")
        if length > MAX_BODY_BYTES:
            raise ApiError(413, f"body exceeds {MAX_BODY_BYTES} bytes")
        body = self.rfile.read(length)
        if len(body) != length:
            raise ApiError(400, "body shorter than Content-Length")
        return body

    def _messages(self) -> None:
        gateway = self.gateway
        request = parse_request(self._read_body())
        account = gateway.account(request["account"])
        self.record.update(account=account["name"], tools=request["tools"])
        cwd = gateway.working_dir(request)
        gateway.check_not_paused(account)
        slot = gateway.slots[account["name"]]
        if not slot.acquire(blocking=False):
            raise ApiError(429, f"account {account['name']} has {gateway.settings['max_concurrent']} runs in flight")
        try:
            self._run(request, account, cwd)
        finally:
            slot.release()

    def _run(self, request: dict, account: dict, cwd: Path) -> None:
        with self.gateway.start_run(request, account, cwd) as run:
            note = run.send_prompt(request["prompt"])
            if note:
                self.gateway.log("prompt_not_delivered", account=account["name"], note=note)
            if request["stream"]:
                self._stream(run)
            else:
                self._collect(run)

    def _messages_from(self, run: ClaudeRun) -> Iterator[dict]:
        def bad_line(size: int) -> None:
            self.gateway.log("unparsable_line", bytes=size, path=self.path)
        return run.messages(bad_line)

    def _failure(self, run: ClaudeRun, saw_result: bool) -> Optional[Tuple[int, str]]:
        code = run.exit_code()
        if run.timed_out:
            return 504, f"claude timed out after {run.timeout} s"
        if code != 0 or not saw_result:
            self.record["stderr"] = run.stderr_tail
            return 502, f"claude exited with code {code}" if code != 0 else "claude produced no result"
        return None

    def _collect(self, run: ClaudeRun) -> None:
        result = None
        for message in self._messages_from(run):
            if message.get("type") == "system":
                self.record["session_id"] = message.get("session_id")
            if message.get("type") == "result":
                result = message
        failure = self._failure(run, result is not None)
        if failure:
            raise ApiError(*failure)
        reply = reply_from_result(result)
        self.record["session_id"] = reply["session_id"]
        self._send_json(200, reply)

    def _stream(self, run: ClaudeRun) -> None:
        self._begin(200, "text/event-stream", {"Cache-Control": "no-cache"})
        saw_result = False
        for message in self._messages_from(run):
            for event, data in translate(message):
                saw_result = saw_result or event == "done"
                if event in ("start", "done"):
                    self.record["session_id"] = data["session_id"]
                self._send_event(event, data)
        failure = self._failure(run, saw_result)
        if failure:
            self.record["error"] = failure[1]
            self._send_event("error", {"error": failure[1]})

    def _begin(self, status: int, content_type: str, headers: Optional[dict] = None) -> None:
        self.record["status"] = status
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Connection", "close")
        origin = self.headers.get("Origin")
        if origin is not None and origin in self.gateway.settings["allowed_origins"]:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            if self.command == "OPTIONS":
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.send_header("Access-Control-Max-Age", "600")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self._guarded(self.end_headers)
        self.headers_sent = True

    def _guarded(self, action, *args) -> None:
        try:
            action(*args)
        except (BrokenPipeError, ConnectionResetError):
            raise ClientGone()

    def _send_empty(self, status: int) -> None:
        self._begin(status, "text/plain", {"Content-Length": "0"})

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self._begin(status, "application/json", {"Content-Length": str(len(body))})
        self._guarded(self.wfile.write, body)

    def _send_event(self, event: str, data: dict) -> None:
        self._guarded(self.wfile.write, f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
        self._guarded(self.wfile.flush)


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, gateway: Gateway, port: int):
        super().__init__((HOST, port), Handler)
        self.gateway = gateway


def serve() -> None:
    settings = load_settings(usage_guard.read_json(usage_guard.CONFIG_FILE))
    gateway = Gateway(usage_guard.load_config(), settings, usage_guard.claude_binary(), STATE_DIR, LOG_FILE)
    try:
        server = GatewayServer(gateway, settings["port"])
    except OSError as exc:
        sys.exit(f"cannot listen on {HOST}:{settings['port']}: {exc}")
    gateway.log("started", port=settings["port"], accounts=sorted(gateway.accounts),
                origins=settings["allowed_origins"], roots=[str(r) for r in settings["allowed_roots"]])
    server.serve_forever()


def token() -> None:
    print(load_token(STATE_DIR / "token"))


COMMANDS = {"serve": serve, "token": token}


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] in COMMANDS:
        COMMANDS[sys.argv[1]]()
    else:
        sys.exit("usage: gateway.py serve|token")
