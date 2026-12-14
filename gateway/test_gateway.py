"""Gateway tests against a fake `claude`; no model is called.

Run from the repo root: /usr/bin/python3 -m unittest gateway/test_gateway.py -v
"""
import http.client
import importlib.util
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

def load_gateway():
    """Loaded by path: run from the repo root, the name `gateway` is the folder, not gateway.py."""
    spec = importlib.util.spec_from_file_location("sip_gateway", Path(__file__).resolve().parent / "gateway.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gateway = load_gateway()

FAKE_CLAUDE = """#!{python}
import json, os, sys, time

prompt = sys.stdin.read()
record = os.environ["FAKE_RECORD"]
with open(record, "w") as fh:
    json.dump({{"argv": sys.argv[1:], "cwd": os.getcwd(), "pid": os.getpid(), "prompt": prompt,
               "config_dir": os.environ.get("CLAUDE_CONFIG_DIR")}}, fh)

def emit(message):
    print(json.dumps(message), flush=True)

if prompt.startswith("hang"):
    time.sleep(60)
if prompt.startswith("fail"):
    sys.stderr.write("fake failure\\n")
    sys.exit(3)
if prompt.startswith("silent"):
    sys.exit(0)

emit({{"type": "system", "subtype": "init", "session_id": "s-1", "model": "fake-model"}})
sys.stdout.write("not json\\n")
for text in ("Hel", "lo"):
    emit({{"type": "stream_event", "event": {{"type": "content_block_delta",
                                           "delta": {{"type": "text_delta", "text": text}}}}}})
if prompt.startswith("tool"):
    emit({{"type": "assistant", "message": {{"content": [
        {{"type": "text", "text": "using a tool"}},
        {{"type": "tool_use", "name": "Read", "input": {{"file_path": "a.txt"}}}}]}}}})
emit({{"type": "result", "subtype": "success", "is_error": False, "result": "Hello", "session_id": "s-1",
      "duration_ms": 12, "usage": {{"input_tokens": 3, "output_tokens": 2}}}})
"""

ORIGIN = "https://app.test"


class GatewayCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(self.rmtree, self.tmp)
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        self.record = self.tmp / "record.json"
        fake = self.tmp / "claude"
        fake.write_text(FAKE_CLAUDE.format(python=sys.executable))
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        self.fake = str(fake)
        env = mock.patch.dict(os.environ, {"FAKE_RECORD": str(self.record)})
        env.start()
        self.addCleanup(env.stop)
        usage_state = tempfile.mkdtemp(dir=self.tmp)
        patch = mock.patch.object(gateway.usage_guard, "STATE_ROOT", Path(usage_state))
        patch.start()
        self.addCleanup(patch.stop)
        self.usage_state = Path(usage_state)
        self.start_server()

    @staticmethod
    def rmtree(path):
        import shutil
        shutil.rmtree(path, ignore_errors=True)

    def start_server(self, **overrides):
        accounts = [
            {"name": "main", "claude_config_dir": str(self.tmp / "main-config")},
            {"name": "home", "claude_config_dir": str(gateway.usage_guard.DEFAULT_CLAUDE_DIR)},
            {"name": "frozen", "claude_config_dir": str(self.tmp / "frozen-config")},
        ]
        settings = {**gateway.SETTINGS_DEFAULTS, "enabled": True, "allowed_origins": [ORIGIN],
                    "allowed_roots": [self.work], "max_concurrent": 2, "timeout_seconds": 30, **overrides}
        state = self.tmp / "gateway-state"
        self.gw = gateway.Gateway({"accounts": accounts}, settings, self.fake, state, self.tmp / "gateway.log")
        self.server = gateway.GatewayServer(self.gw, 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.stop_server, self.server)

    @staticmethod
    def stop_server(server):
        server.shutdown()
        server.server_close()

    def call(self, method, path, body=None, token=True, headers=None, raw=None):
        sent = {"Content-Type": "application/json", **(headers or {})}
        if token:
            sent["Authorization"] = f"Bearer {self.gw.token}"
        payload = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        conn.request(method, path, body=payload, headers=sent)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response, data

    def message(self, prompt="hi", **fields):
        return self.call("POST", "/v1/messages", {"prompt": prompt, **fields})

    def json_of(self, data):
        return json.loads(data)

    def log_text(self, expected):
        """The request line is logged just after the reply goes out, so wait for it."""
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if self.gw.log_file.exists() and expected in self.gw.log_file.read_text():
                break
            time.sleep(0.02)
        return self.gw.log_file.read_text()

    def recorded(self):
        return json.loads(self.record.read_text())

    def events(self, data):
        parsed = []
        for block in data.decode().strip().split("\n\n"):
            event, payload = block.split("\n")
            parsed.append((event.removeprefix("event: "), json.loads(payload.removeprefix("data: "))))
        return parsed

    def assertDead(self, pid):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail(f"process {pid} is still running")


class AuthTests(GatewayCase):
    def test_missing_token_is_401(self):
        response, _ = self.call("POST", "/v1/messages", {"prompt": "hi"}, token=False)
        self.assertEqual(response.status, 401)

    def test_wrong_token_is_401(self):
        response, _ = self.call("GET", "/v1/usage", token=False, headers={"Authorization": "Bearer nope"})
        self.assertEqual(response.status, 401)

    def test_origin_not_allowed_is_403(self):
        response, data = self.call("GET", "/health", headers={"Origin": "https://evil.test"})
        self.assertEqual(response.status, 403)
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
        self.assertIn("origin", self.json_of(data)["error"])

    def test_host_not_allowed_is_403(self):
        response, data = self.call("GET", "/health", headers={"Host": "rebind.test"})
        self.assertEqual(response.status, 403)
        self.assertIn("host", self.json_of(data)["error"])

    def test_localhost_host_is_allowed(self):
        response, _ = self.call("GET", "/health", headers={"Host": f"localhost:{self.port}"})
        self.assertEqual(response.status, 200)

    def test_allowed_origin_gets_cors_headers(self):
        response, _ = self.call("GET", "/health", headers={"Origin": ORIGIN})
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Access-Control-Allow-Origin"), ORIGIN)

    def test_preflight_for_allowed_origin(self):
        response, _ = self.call("OPTIONS", "/v1/messages", token=False, headers={"Origin": ORIGIN})
        self.assertEqual(response.status, 204)
        self.assertEqual(response.getheader("Access-Control-Allow-Origin"), ORIGIN)
        self.assertIn("Authorization", response.getheader("Access-Control-Allow-Headers"))

    def test_preflight_for_other_origin_is_403(self):
        response, _ = self.call("OPTIONS", "/v1/messages", token=False, headers={"Origin": "https://evil.test"})
        self.assertEqual(response.status, 403)

    def test_health_needs_no_token(self):
        response, data = self.call("GET", "/health", token=False)
        self.assertEqual((response.status, self.json_of(data)), (200, {"ok": True}))

    def test_unknown_route_is_404(self):
        response, _ = self.call("GET", "/v1/nothing")
        self.assertEqual(response.status, 404)


class RequestValidationTests(GatewayCase):
    def test_invalid_json_is_400(self):
        response, _ = self.call("POST", "/v1/messages", raw=b"{nope")
        self.assertEqual(response.status, 400)

    def test_missing_prompt_is_400(self):
        response, _ = self.call("POST", "/v1/messages", {"model": "haiku"})
        self.assertEqual(response.status, 400)

    def test_body_over_limit_is_413(self):
        with mock.patch.object(gateway, "MAX_BODY_BYTES", 10):
            response, _ = self.message("this body is longer than ten bytes")
        self.assertEqual(response.status, 413)

    def test_tools_without_cwd_is_400(self):
        response, data = self.message(tools=["Read"])
        self.assertEqual(response.status, 400)
        self.assertIn("cwd", self.json_of(data)["error"])

    def test_cwd_outside_roots_is_403(self):
        response, _ = self.message(tools=["Read"], cwd=str(self.outside))
        self.assertEqual(response.status, 403)

    def test_symlink_out_of_root_is_403(self):
        link = self.work / "escape"
        link.symlink_to(self.outside)
        response, _ = self.message(tools=["Read"], cwd=str(link))
        self.assertEqual(response.status, 403)

    def test_unknown_account_is_404(self):
        response, _ = self.message(account="nobody")
        self.assertEqual(response.status, 404)

    def test_paused_account_is_503_with_until(self):
        pause = self.usage_state / "frozen" / "pause.json"
        gateway.usage_guard.write_json(pause, {"reason": "limit", "until": "2026-12-15T08:00:00+00:00"})
        response, data = self.message(account="frozen")
        self.assertEqual(response.status, 503)
        self.assertEqual(self.json_of(data)["until"], "2026-12-15T08:00:00+00:00")
        self.assertFalse(self.record.exists())


class RunTests(GatewayCase):
    def test_non_stream_reply(self):
        response, data = self.message("hello")
        self.assertEqual(response.status, 200)
        self.assertEqual(self.json_of(data), {"text": "Hello", "session_id": "s-1", "is_error": False,
                                              "duration_ms": 12, "usage": {"input_tokens": 3, "output_tokens": 2}})

    def test_flags_prompt_cwd_and_account_env(self):
        self.message("hello there", account="main", model="haiku", system="be brief", session_id="old-1")
        seen = self.recorded()
        self.assertEqual(seen["prompt"], "hello there")
        self.assertEqual(seen["config_dir"], str(self.tmp / "main-config"))
        self.assertEqual(Path(seen["cwd"]).resolve(), self.gw.scratch.resolve())
        argv = seen["argv"]
        for expected in (["-p"], ["--safe-mode"], ["--permission-prompts", "none"], ["--tools", ""],
                         ["--model", "haiku"], ["--system-prompt", "be brief"], ["--resume", "old-1"],
                         ["--output-format", "stream-json"]):
            index = argv.index(expected[0])
            self.assertEqual(argv[index:index + len(expected)], expected)
        self.assertNotIn("--include-partial-messages", argv)
        self.assertNotIn("--allowedTools", argv)

    def test_default_dir_account_unsets_config_dir(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/elsewhere"}):
            self.message("hello", account="home")
        self.assertIsNone(self.recorded()["config_dir"])

    def test_tools_run_in_allowed_cwd(self):
        project = self.work / "project"
        project.mkdir()
        response, _ = self.message("hello", tools=["Read", "Grep"], cwd=str(project))
        self.assertEqual(response.status, 200)
        seen = self.recorded()
        self.assertEqual(Path(seen["cwd"]).resolve(), project)
        self.assertEqual(seen["argv"][seen["argv"].index("--tools") + 1], "Read,Grep")
        self.assertEqual(seen["argv"][seen["argv"].index("--allowedTools") + 1], "Read,Grep")

    def test_stream_events_in_order(self):
        response, data = self.message("tool please", stream=True)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "text/event-stream")
        self.assertEqual(self.events(data), [
            ("start", {"session_id": "s-1", "model": "fake-model"}),
            ("delta", {"text": "Hel"}),
            ("delta", {"text": "lo"}),
            ("tool", {"name": "Read", "input": {"file_path": "a.txt"}}),
            ("done", {"text": "Hello", "session_id": "s-1", "is_error": False, "duration_ms": 12,
                      "usage": {"input_tokens": 3, "output_tokens": 2}}),
        ])
        self.assertIn("--include-partial-messages", self.recorded()["argv"])

    def test_non_zero_exit_is_502(self):
        response, data = self.message("fail")
        self.assertEqual(response.status, 502)
        self.assertNotIn("fake failure", data.decode())
        self.assertIn("fake failure", self.log_text("status=502"))

    def test_exit_without_result_is_502(self):
        response, _ = self.message("silent")
        self.assertEqual(response.status, 502)

    def test_stream_failure_sends_error_event(self):
        response, data = self.message("fail", stream=True)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.events(data), [("error", {"error": "claude exited with code 3"})])

    def test_missing_binary_is_502(self):
        self.gw.claude = str(self.tmp / "does-not-exist")
        response, _ = self.message("hello")
        self.assertEqual(response.status, 502)

    def test_timeout_is_504_and_kills_child(self):
        self.start_server(timeout_seconds=1)
        response, _ = self.message("hang")
        self.assertEqual(response.status, 504)
        self.assertDead(self.recorded()["pid"])

    def test_stream_timeout_sends_error_event(self):
        self.start_server(timeout_seconds=1)
        _, data = self.message("hang", stream=True)
        self.assertEqual(self.events(data)[-1][0], "error")
        self.assertDead(self.recorded()["pid"])

    def test_busy_account_is_429(self):
        self.start_server(max_concurrent=1, timeout_seconds=20)
        first = threading.Thread(target=self.message, args=("hang",), daemon=True)
        first.start()
        deadline = time.monotonic() + 5
        while not self.record.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        response, _ = self.message("hello")
        self.assertEqual(response.status, 429)
        pid = self.recorded()["pid"]
        os.kill(pid, 15)
        first.join(timeout=10)
        self.assertDead(pid)

    def test_request_log_has_no_prompt(self):
        self.message("a secret prompt")
        log = self.log_text("status=200")
        self.assertIn("status=200", log)
        self.assertIn('session_id="s-1"', log)
        self.assertNotIn("a secret prompt", log)
        self.assertNotIn(self.gw.token, log)


class UsageTests(GatewayCase):
    def test_usage_lists_accounts(self):
        gateway.usage_guard.write_json(self.usage_state / "main" / "usage.json", {
            "fetched_at": "2026-12-14T16:00:00+00:00",
            "session": {"utilization": 4.0, "resets_at": "2026-12-14T20:00:00+00:00"},
            "weekly": {"utilization": 77.0, "resets_at": "2026-12-16T20:00:00+00:00"}})
        gateway.usage_guard.write_json(self.usage_state / "frozen" / "pause.json", {"until": "x"})
        response, data = self.call("GET", "/v1/usage")
        self.assertEqual(response.status, 200)
        accounts = {entry["name"]: entry for entry in self.json_of(data)["accounts"]}
        self.assertEqual(accounts["main"]["session"]["utilization"], 4.0)
        self.assertEqual(accounts["main"]["fetched_at"], "2026-12-14T16:00:00+00:00")
        self.assertFalse(accounts["main"]["paused"])
        self.assertTrue(accounts["frozen"]["paused"])
        self.assertIsNone(accounts["home"]["session"])


class TokenTests(unittest.TestCase):
    def test_token_is_created_once_with_private_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state" / "token"
            first = gateway.load_token(path)
            self.assertEqual(gateway.load_token(path), first)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertGreaterEqual(len(first), 32)


class SettingsTests(unittest.TestCase):
    def test_defaults_and_expanded_roots(self):
        settings = gateway.load_settings({"gateway": {"enabled": True, "allowed_roots": ["~/code"]}})
        self.assertEqual(settings["port"], 17600)
        self.assertEqual(settings["allowed_roots"], [(Path.home() / "code").resolve()])

    def test_invalid_settings_exit(self):
        for block in ({"enabled": False}, {"enabled": True, "port": 0}, {"enabled": True, "allowed_roots": ["rel"]},
                      {"enabled": True, "allowed_origins": "x"}, {"enabled": True, "timeout_seconds": 0}):
            with self.subTest(block=block), self.assertRaises(SystemExit):
                gateway.load_settings({"gateway": block})
        with self.assertRaises(SystemExit):
            gateway.load_settings({})


if __name__ == "__main__":
    unittest.main()
