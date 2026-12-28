"""What Ringer passes to Open Engine when it runs one of its commands."""
from __future__ import annotations

import http.client
import io
import itertools
import json
import os
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402
import ringer_pid  # noqa: E402
import ringside_preview  # noqa: E402
from open_engine_isolation import isolate_open_engine  # noqa: E402


class OpenEngineEnvironmentTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_open_engine(self.addCleanup)

    def test_environment_is_clean(self) -> None:
        env = ringer.open_engine_env({"Path": "p", "PSModulePath": "x", "psmodulepath": "y", "OE_IN_LANE": "1",
                                      "oe_claim_issue": "5", "OE_HOME": "h", "USERPROFILE": "u"})
        # Names first and no dict comparison: were the argument ignored, a failure
        # would print the values of this machine's environment.
        self.assertEqual(["OE_HOME", "Path", "USERPROFILE"], sorted(env))
        self.assertTrue(env == {"Path": "p", "OE_HOME": "h", "USERPROFILE": "u"}, "a value was changed")

    def test_doctor_runs_with_it(self) -> None:
        seen: dict = {}

        def fake_runner(args, **kwargs):
            seen.update(kwargs)
            return subprocess.CompletedProcess(args=args, returncode=0, stdout='{"tickets": []}', stderr="")

        with mock.patch.dict(os.environ, {"OE_IN_LANE": "1", "PSModulePath": "pwsh7", "OE_HOME": "h"}):
            ringer.read_open_engine_doctor_health(Path("oe"), "owner/repo", runner=fake_runner)
        names = {name.upper() for name in seen["env"]}
        self.assertNotIn("OE_IN_LANE", names)
        self.assertNotIn("PSMODULEPATH", names)
        self.assertIn("OE_HOME", names)
        self.assertIn("PATH", names)

    def test_health_route_checks_the_configured_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            server = ringer.PersistentHudServer(Path(temp), preferred_port=0, open_viewer=False)
            port = server.start()
            self.addCleanup(server.stop)
            with mock.patch.object(ringer, "OPEN_ENGINE_HOME", Path("elsewhere")), mock.patch.object(
                ringer, "read_open_engine_doctor_health", return_value={"tickets": []}
            ) as doctor:
                with urlopen(f"http://127.0.0.1:{port}/api/oe-health", timeout=5) as response:
                    self.assertEqual({"tickets": []}, json.load(response))
            doctor.assert_called_once_with(oe_home=Path("elsewhere"), repo="dudarenok-maker/Castwright")

    def test_lane_snapshot_is_served_with_its_flag_kind(self) -> None:
        snapshot = {"lanes": [{"engine": "claude-opus", "state": "failing", "flag_kind": "handoff"}]}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "lane-status.json"
            path.write_text(json.dumps(snapshot), encoding="utf-8")
            server = ringer.PersistentHudServer(Path(temp), preferred_port=0, open_viewer=False)
            port = server.start()
            self.addCleanup(server.stop)
            with mock.patch.object(ringer, "OPEN_ENGINE_LANE_STATUS_PATH", path):
                with urlopen(f"http://127.0.0.1:{port}/api/lanes", timeout=5) as response:
                    served = json.load(response)
            self.assertEqual(snapshot, {name: served[name] for name in snapshot})

    def test_checkout_path_can_be_set_in_the_environment(self) -> None:
        code = "import ringer; print(ringer.OPEN_ENGINE_HOME.as_posix())"
        for value, expected in (("D:/somewhere/oe", "D:/somewhere/oe"), ("", "C:/Claude/open-engine")):
            with self.subTest(value=value):
                result = subprocess.run(
                    [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60,
                    env={**os.environ, "RINGER_OPEN_ENGINE_HOME": value},
                )
                self.assertEqual(expected, result.stdout.strip(), result.stderr)


OK = b'{"action":"queue.resume","args":{}}'
STATE_REPLY = {"v": 1, "ok": True, "state": {"queue": {"paused": True}}}


class FakeRunner:
    """Stands in for subprocess.run: records the call and writes a reply to stdout."""

    def __init__(self, reply: object = STATE_REPLY) -> None:
        self.reply = reply
        self.calls: list[tuple[list[str], dict]] = []
        self.hold: threading.Event | None = None
        self.entered = threading.Event()

    def __call__(self, argv, **kwargs):
        # Never the environment itself: a failed assertion prints what is kept
        # here, and the CI logs of this repo are public.
        self.calls.append((argv, {
            "sent": kwargs["stdin"].read(),
            "timeout": kwargs["timeout"],
            "creationflags": kwargs["creationflags"],
            "oe_in_lane": "OE_IN_LANE" in kwargs["env"],
        }))
        reply = self.reply  # what the command read, before any wait
        self.entered.set()
        if self.hold is not None:
            hold, self.hold = self.hold, None
            hold.wait(10)
        if isinstance(reply, BaseException):
            raise reply
        kwargs["stdout"].write(reply if isinstance(reply, bytes) else json.dumps(reply).encode("utf-8"))
        return subprocess.CompletedProcess(args=argv, returncode=0)

    def requests(self) -> list[dict]:
        return [json.loads(kwargs["sent"]) for _, kwargs in self.calls]


class OpenEngineActionTests(unittest.TestCase):
    def test_command_line_and_request(self) -> None:
        runner = FakeRunner()
        with mock.patch.object(ringer, "OPEN_ENGINE_HOME", Path("oe")), mock.patch.dict(os.environ, {"OE_IN_LANE": "1"}):
            answer = ringer.run_open_engine_action("lane.pause", {"lane": "claude", "reason": "caf\u00e9 \ud800"}, runner=runner)
        self.assertEqual(STATE_REPLY, answer)
        argv, kwargs = runner.calls[0]
        self.assertEqual(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(Path("oe") / "bin" / "oe-api.ps1")],
            argv,
        )
        self.assertTrue(kwargs["sent"].isascii())
        self.assertEqual(
            {"v": 1, "action": "lane.pause", "by": "ringside", "args": {"lane": "claude", "reason": "caf\u00e9 \ud800"}},
            runner.requests()[0],
        )
        self.assertEqual(20.0, kwargs["timeout"])
        self.assertFalse(kwargs["oe_in_lane"])
        self.assertEqual(getattr(subprocess, "CREATE_NO_WINDOW", 0), kwargs["creationflags"])

    def test_a_failure_about_the_calls_does_not_print_the_environment(self) -> None:
        secret = "fake-secret-7f3a"
        runner = FakeRunner()
        with mock.patch.dict(os.environ, {"FAKE_API_TOKEN": secret}):
            ringer.run_open_engine_action("state", {}, runner=runner)
        self.maxDiff = None  # a shortened diff could hide a leak
        with self.assertRaises(AssertionError) as failure:
            self.assertEqual([], runner.calls)
        # assertFalse, so that a failure here does not print the text either
        self.assertFalse(secret in str(failure.exception), "the recorded calls hold environment values")

    def test_refusal_from_open_engine_is_passed_on(self) -> None:
        reply = {"v": 1, "ok": False, "error": {"code": "unknown_lane", "message": "no such lane"}}
        self.assertEqual(reply, ringer.run_open_engine_action("lane.resume", {}, runner=FakeRunner(b"\xef\xbb\xbf" + json.dumps(reply).encode() + b"\r\n")))

    def test_timeout_is_an_unknown_result(self) -> None:
        answer = ringer.run_open_engine_action("queue.pause", {}, runner=FakeRunner(subprocess.TimeoutExpired(["C:/secret"], 20)))
        self.assertEqual((False, "unknown_result"), (answer["ok"], answer["error"]["code"]))
        self.assertNotIn("secret", json.dumps(answer))

    def test_unreadable_output_is_internal_without_local_paths(self) -> None:
        replies = (b"", b"At C:\\secret\\oe-api.ps1:3", b"[]", b'{"ok":"yes"}', b"[" * 100000, OSError("C:/secret"))
        for reply in replies:
            with self.subTest(reply=str(reply)[:40]):
                answer = ringer.run_open_engine_action("state", {}, runner=FakeRunner(reply))
                self.assertEqual((False, "internal"), (answer["ok"], answer["error"]["code"]))
                self.assertNotIn("secret", json.dumps(answer))

    def test_time_limit_holds_when_the_command_leaves_a_child_behind(self) -> None:
        grandchild = "import time; time.sleep(8)"
        child = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {grandchild!r}]); time.sleep(8)"

        def runner(_argv, **kwargs):
            return subprocess.run([sys.executable, "-c", child], **kwargs)

        began = time.monotonic()
        answer = ringer.run_open_engine_action("state", {}, timeout=1.0, runner=runner)
        self.assertEqual("unknown_result", answer["error"]["code"])
        self.assertLess(time.monotonic() - began, 6)

    def test_time_limit_holds_when_the_command_never_reads_the_request(self) -> None:
        # More than a pipe holds (about 4 KB on Windows), so writing it would block.
        args = {"reason": "\u00e9" * 20000}
        controls = ringer.OpenEngineControls()

        def never_reads(_argv, **kwargs):
            return subprocess.run([sys.executable, "-c", "import time; time.sleep(8)"], **{**kwargs, "timeout": 1.0})

        controls.runner = never_reads
        began = time.monotonic()
        answer = controls.act("queue.pause", args)
        self.assertLess(time.monotonic() - began, 6)
        self.assertEqual("unknown_result", answer["error"]["code"])
        controls.runner = FakeRunner()
        self.assertEqual(STATE_REPLY, controls.act("queue.resume", {}))

    def test_internal_error_from_the_script_keeps_its_text_in_the_log(self) -> None:
        reply = {"v": 1, "ok": False, "error": {"code": "internal", "message": "Cannot find C:\\secret\\x"}}
        with mock.patch.object(sys, "stderr", io.StringIO()) as log:
            answer = ringer.run_open_engine_action("state", {}, runner=FakeRunner(reply))
        self.assertEqual((False, "internal"), (answer["ok"], answer["error"]["code"]))
        self.assertNotIn("secret", json.dumps(answer))
        self.assertIn("Cannot find C:\\secret\\x", log.getvalue())

    def test_a_log_that_cannot_be_written_does_not_lose_the_answer(self) -> None:
        reply = {"v": 1, "ok": False, "error": {"code": "internal", "message": "x"}}
        closed = mock.Mock()
        closed.write.side_effect = OSError("the terminal is gone")
        with mock.patch.object(sys, "stderr", closed):
            answer = ringer.run_open_engine_action("state", {}, runner=FakeRunner(reply))
        self.assertEqual("internal", answer["error"]["code"])
        closed.write.assert_called()

    def test_state_that_keeps_changing_is_not_answered(self) -> None:
        controls = ringer.OpenEngineControls()
        reads = []

        def runner(_argv, **kwargs):
            if b'"state"' in kwargs["stdin"].read():
                reads.append(1)
                controls.act("queue.resume", {})  # an action finishes during every read
            kwargs["stdout"].write(json.dumps(STATE_REPLY).encode())
            return subprocess.CompletedProcess(args=[], returncode=0)

        controls.runner = runner
        answer = controls.state()
        self.assertEqual((False, "busy"), (answer["ok"], answer.get("error", {}).get("code")))
        self.assertNotIn("state", answer)
        self.assertEqual(3, len(reads))
        controls.state()
        self.assertEqual(6, len(reads))  # and nothing was kept

    def test_state_age_counts_from_the_start_of_the_read(self) -> None:
        controls = ringer.OpenEngineControls()
        clock = [100.0]
        fake = FakeRunner()

        def slow(argv, **kwargs):
            clock[0] += 12
            return fake(argv, **kwargs)

        controls.runner = slow
        with mock.patch.object(ringer.time, "monotonic", lambda: clock[0]):
            self.assertEqual(12, controls.state()["age_s"])
            clock[0] += 3.25
            # Kept for ten seconds from its end, or a slow read would never be.
            self.assertEqual(15.25, controls.state()["age_s"])
        self.assertEqual(1, len(fake.calls))

    def test_fresh_reads_that_waited_together_share_one_read(self) -> None:
        controls = ringer.OpenEngineControls()
        lock = controls._state_lock
        arrived = threading.Semaphore(0)

        class Seen:
            def __enter__(self):
                arrived.release()
                return lock.__enter__()

            def __exit__(self, *exc):
                return lock.__exit__(*exc)

        controls._state_lock = Seen()
        fake = controls.runner = FakeRunner()
        release = fake.hold = threading.Event()
        ticks = itertools.count()
        with mock.patch.object(ringer.time, "monotonic", lambda: float(next(ticks))):
            threads = [threading.Thread(target=controls.state)]
            threads[0].start()
            self.addCleanup(release.set)
            self.assertTrue(fake.entered.wait(5))
            threads += [threading.Thread(target=controls.state, kwargs={"fresh": True}) for _ in range(4)]
            for thread in threads[1:]:
                thread.start()
            for _ in threads:
                self.assertTrue(arrived.acquire(timeout=5))
            release.set()
            for thread in threads:
                thread.join(10)
        # Not the read already under way when they asked, but one for all four.
        self.assertEqual(2, len(fake.calls))

    @unittest.skipUnless(sys.platform == "win32", "needs Windows PowerShell")
    def test_real_powershell_reads_the_request_and_is_read_back(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            script = Path(temp) / "bin" / "oe-api.ps1"
            script.parent.mkdir()
            script.write_text(
                "$r = [Console]::In.ReadToEnd() | ConvertFrom-Json\n"
                "'{\"v\":1,\"ok\":true,\"message\":\"' + $r.action + ' ' + $r.by + ' ' + $r.args.lane + '\"}'\n",
                encoding="ascii",
            )
            with mock.patch.object(ringer, "OPEN_ENGINE_HOME", Path(temp)):
                answer = ringer.run_open_engine_action("lane.pause", {"lane": "claude"}, timeout=60)
        self.assertEqual({"v": 1, "ok": True, "message": "lane.pause ringside claude"}, answer)

    @unittest.skipUnless(sys.platform == "win32", "oe-api.ps1 needs Windows PowerShell")
    def test_real_open_engine_answers_state(self) -> None:
        script = ringer.OPEN_ENGINE_HOME / "bin" / "oe-api.ps1"
        if not script.is_file():
            self.skipTest(f"no oe-api.ps1 in {ringer.OPEN_ENGINE_HOME}")
        # A scratch profile: the command must not see the operator's control files.
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, {"USERPROFILE": temp, "HOME": temp}):
            os.environ.pop("OE_HOME", None)
            answer = ringer.run_open_engine_action("state", {}, timeout=60)
        self.assertTrue(answer["ok"], answer)
        self.assertIn("lanes", answer["state"])


class OpenEngineRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.oe_home = self.temp / "oe"
        self.lane_status = self.temp / "profile" / "lane-status.json"
        self.lane_status.parent.mkdir()
        for name, value in (("OPEN_ENGINE_HOME", self.oe_home), ("OPEN_ENGINE_LANE_STATUS_PATH", self.lane_status)):
            patch = mock.patch.object(ringer, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        server = ringer.PersistentHudServer(self.temp / "state", preferred_port=0, open_viewer=False)
        self.runner = FakeRunner()
        server.open_engine.runner = self.runner  # before any request can reach the real one
        self.port = server.start()
        self.addCleanup(server.stop)

    def request(self, method: str, path: str, headers: dict | None = None, body: bytes = b"") -> tuple[int, dict, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for name, value in (headers or {"Host": f"127.0.0.1:{self.port}"}).items():
                conn.putheader(name, value)
            conn.endheaders()
            if body:
                conn.send(body)
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def post(self, body: bytes = OK, changes: dict | None = None, send: bool = True) -> tuple[int, dict, bytes]:
        """A POST as the dashboard sends it, with headers changed or (None) left out."""
        headers = {
            "Host": "127.0.0.1:{port}",
            "Origin": "http://127.0.0.1:{port}",
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            **(changes or {}),
        }
        sent = {name: value.format(port=self.port) for name, value in headers.items() if value is not None}
        return self.request("POST", "/api/oe/action", sent, body if send else b"")

    def get(self, path: str) -> dict:
        status, _, body = self.request("GET", path)
        self.assertEqual(200, status, path)
        answer = json.loads(body)
        if path == "/api/oe/state":
            self.assertGreaterEqual(answer.pop("age_s"), 0)
        return answer

    def test_refused_requests_never_run_anything(self) -> None:
        refused = [  # (headers, body, status)
            ({"Origin": None}, OK, 403), ({"Origin": "null"}, OK, 403),
            ({"Origin": "http://127.0.0.1:9999"}, OK, 403), ({"Origin": "http://localhost:{port}"}, OK, 403),
            ({"Origin": "https://127.0.0.1:{port}"}, OK, 403), ({"Origin": "tauri://localhost"}, OK, 403),
            ({"Host": "evil.test"}, OK, 403), ({"Host": "evil.test", "Origin": "http://evil.test"}, OK, 403),
            ({"Content-Type": "text/plain"}, OK, 415), ({"Content-Type": None}, OK, 415),
            ({"Content-Length": None}, OK, 411), ({"Content-Length": "-1"}, OK, 400),
            ({"Content-Length": "abc"}, OK, 400), ({"Content-Length": "9" * 5000}, OK, 413),
            ({}, b"x" * 4097, 413), ({}, b"[]", 400), ({}, b"not json", 400), ({}, b"[" * 4000, 400),
            ({}, b'{"action":"state","args":{}}', 400), ({}, b'{"action":"nope","args":{}}', 400),
            ({}, b'{"action":["queue.resume"],"args":{}}', 400), ({}, b'{"action":"queue.resume","args":[]}', 400),
        ]
        for changes, body, expected in refused:
            with self.subTest(changes=str(changes)[:80], body=body[:40]):
                # A refused Host is answered without reading the body, and bytes left
                # unread can reset the connection on Windows: send none.
                status, headers, _ = self.post(body, changes, send="Host" not in changes)
                self.assertEqual(expected, status)
                if changes.get("Origin") != "tauri://localhost":  # the native window may read, not act
                    self.assertNotIn("Access-Control-Allow-Origin", headers)
                self.assertEqual([], self.runner.calls)

    def test_numbers_that_are_not_json_are_refused(self) -> None:
        for number in (b"NaN", b"Infinity", b"-Infinity", b"1e999", b"-1e999"):
            with self.subTest(number=number):
                body = b'{"action":"limits.set","args":{"max":' + number + b"}}"
                self.assertEqual(400, self.post(body)[0])
        self.assertEqual(0, len(self.runner.calls))
        self.assertEqual(200, self.post(b'{"action":"limits.set","args":{"max":1.5e3}}')[0])

    def test_a_dripped_body_is_given_up_on(self) -> None:
        head = (
            f"POST /api/oe/action HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            f"Origin: http://127.0.0.1:{self.port}\r\nContent-Type: application/json\r\n"
            "Content-Length: 40\r\n\r\n"
        )
        with mock.patch.object(ringer, "OPEN_ENGINE_BODY_TIMEOUT_S", 1.0), \
                socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(head.encode("ascii"))
            began = time.monotonic()
            # Each byte arrives well inside the limit; all 40 would take 12 s.
            while not select.select([sock], [], [], 0.3)[0] and time.monotonic() - began < 6:
                sock.sendall(b"x")
            self.assertLess(time.monotonic() - began, 4)
            self.assertIn(b" 400 ", sock.recv(100))
        self.assertEqual(0, len(self.runner.calls))

    def test_a_target_that_cannot_be_parsed_is_a_bad_request(self) -> None:
        status, _, _ = self.request("POST", "http://[/api/oe/action", {
            "Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}",
            "Content-Type": "application/json", "Content-Length": str(len(OK)),
        }, OK)
        self.assertEqual(400, status)
        self.assertEqual(400, self.request("GET", "http://[/api/oe/state")[0])
        self.assertEqual(0, len(self.runner.calls))
        dashboard = ringer.Dashboard(self.temp / "runs" / "r.json", preferred_port=0, open_viewer=False)
        self.port = dashboard.start()
        self.addCleanup(dashboard.stop)
        self.assertEqual(400, self.request("GET", "http://[/state.json")[0])

    def test_accepted_request(self) -> None:
        body = b'{"action":"lane.pause","by":"someone","args":{"lane":"claude","reason":"-Command calc; `$x"}}'
        status, headers, answer = self.post(body, {"Content-Type": "application/json; charset=utf-8"})
        self.assertEqual((200, STATE_REPLY), (status, json.loads(answer)))
        self.assertEqual("no-store", headers["Cache-Control"])
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertEqual("ringside", self.runner.requests()[0]["by"])
        self.assertEqual({"lane": "claude", "reason": "-Command calc; `$x"}, self.runner.requests()[0]["args"])
        self.assertNotIn("calc", " ".join(self.runner.calls[0][0]))

    def test_every_write_action_is_accepted(self) -> None:
        for action in ("queue.pause", "queue.resume", "lane.pause", "lane.resume", "controls.reset", "limits.set"):
            with self.subTest(action=action):
                self.assertEqual(200, self.post(json.dumps({"action": action}).encode())[0])
                self.assertEqual((action, {}), (self.runner.requests()[-1]["action"], self.runner.requests()[-1]["args"]))

    def test_localhost_page_is_accepted(self) -> None:
        changes = {"Host": "localhost:{port}", "Origin": "http://localhost:{port}"}
        self.assertEqual(200, self.post(changes=changes)[0])

    def test_no_cors_for_a_preflight(self) -> None:
        for origin, (path, method, header) in itertools.product(
            ("http://evil.test", "tauri://localhost", "null"),
            (("/api/oe/action", "POST", "content-type"), ("/api/oe/state", "GET", "x-ringside-fresh")),
        ):
            with self.subTest(origin=origin, path=path):
                status, headers, _ = self.request("OPTIONS", path, {
                    "Host": f"127.0.0.1:{self.port}", "Origin": origin,
                    "Access-Control-Request-Method": method, "Access-Control-Request-Headers": header,
                })
                self.assertGreaterEqual(status, 400)
                self.assertFalse([name for name in headers if name.lower().startswith("access-control-")])
        self.assertEqual([], self.runner.calls)

    def held(self, target) -> tuple[threading.Event, threading.Thread, list]:
        """Start a request and hold its command open until the event is set."""
        release = self.runner.hold = threading.Event()
        self.runner.entered.clear()
        result: list = []
        thread = threading.Thread(target=lambda: result.append(target()))
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(release.set)
        self.assertTrue(self.runner.entered.wait(5))
        return release, thread, result

    def test_one_action_at_a_time(self) -> None:
        release, thread, first = self.held(self.post)
        status, _, body = self.post()
        self.assertEqual((409, "busy"), (status, json.loads(body)["error"]["code"]))
        self.assertEqual(1, len(self.runner.calls))
        release.set()
        thread.join(10)
        self.assertEqual(200, first[0][0])
        self.assertEqual(200, self.post()[0])

    def test_state_is_cached_for_ten_seconds(self) -> None:
        self.assertEqual(STATE_REPLY, self.get("/api/oe/state"))
        self.assertEqual(STATE_REPLY, self.get("/api/oe/state"))
        self.assertEqual(["state"], [request["action"] for request in self.runner.requests()])
        with mock.patch.object(ringer.time, "monotonic", return_value=time.monotonic() + 11):
            self.get("/api/oe/state")
        self.assertEqual(2, len(self.runner.calls))

    def test_only_the_dashboards_own_header_skips_the_cache(self) -> None:
        self.get("/api/oe/state")
        # A browser adds the first two by itself for any page's cross-site GET.
        for name, value, reads in (
            ("Cache-Control", "max-age=0", 1), ("Cache-Control", "no-cache", 1), ("X-Ringside-Fresh", "1", 2),
        ):
            with self.subTest(header=name, value=value):
                headers = {"Host": f"127.0.0.1:{self.port}", name: value}
                self.assertEqual(200, self.request("GET", "/api/oe/state", headers)[0])
                self.assertEqual(reads, len(self.runner.calls))

    def test_a_slow_state_read_does_not_make_an_action_busy(self) -> None:
        release, thread, read = self.held(lambda: self.get("/api/oe/state"))
        self.assertEqual(200, self.post()[0])
        release.set()
        thread.join(10)
        self.assertEqual(STATE_REPLY, read[0])

    def test_an_action_clears_the_cached_state(self) -> None:
        resumed = {"v": 1, "ok": True, "state": {"queue": {"paused": False}}}
        self.assertEqual(STATE_REPLY, self.get("/api/oe/state"))
        self.runner.reply = resumed
        self.post()
        self.assertEqual(resumed, self.get("/api/oe/state"))

    def test_starting_an_action_drops_the_cached_state(self) -> None:
        self.get("/api/oe/state")
        release, thread, _ = self.held(self.post)
        self.get("/api/oe/state")
        self.assertEqual(["state", "queue.resume", "state"], [request["action"] for request in self.runner.requests()])
        release.set()
        thread.join(10)

    def test_state_read_during_an_action_is_not_kept(self) -> None:
        release, thread, _ = self.held(self.post)
        self.get("/api/oe/state")  # may still say paused
        resumed = self.runner.reply = {"v": 1, "ok": True, "state": {"queue": {"paused": False}}}
        release.set()
        thread.join(10)
        self.assertEqual(resumed, self.get("/api/oe/state"))

    def test_state_read_that_outlives_an_action_is_not_kept(self) -> None:
        release, thread, first = self.held(lambda: self.get("/api/oe/state"))
        resumed = self.runner.reply = {"v": 1, "ok": True, "state": {"queue": {"paused": False}}}
        self.post()
        release.set()
        thread.join(10)
        self.assertEqual(resumed, first[0])  # read again, not answered with the old state
        self.assertEqual(resumed, self.get("/api/oe/state"))

    def test_features_follow_what_is_installed(self) -> None:
        def features() -> list:
            return self.get("/api/runs")["features"]

        applied = self.lane_status.with_name("controls-applied.json")
        applied.write_text("{}", encoding="utf-8")
        self.assertEqual(["activity"], features())
        script = self.oe_home / "bin" / "oe-api.ps1"
        script.parent.mkdir(parents=True)
        script.write_text("", encoding="utf-8")
        self.assertEqual(["activity", "oe_queue", "oe_lanes"], features())
        applied.unlink()
        self.assertEqual(["activity", "oe_queue"], features())

    def test_lanes_carry_applied_controls_and_the_tick(self) -> None:
        idle = {"running": False, "pid": None, "started": None}
        served = self.get("/api/lanes")
        self.assertEqual((None, idle), (served["controls_applied"], served["tick"]))
        applied = self.lane_status.with_name("controls-applied.json")
        applied.write_text('{"total": 3}', encoding="utf-8-sig")
        self.lane_status.with_name("tick.lock").write_text("25968\n133801632000000000\n", encoding="utf-8")
        with mock.patch.object(ringer, "pid_is_alive", return_value=True):
            served = self.get("/api/lanes")
        self.assertEqual({"total": 3}, served["controls_applied"])
        self.assertEqual({"running": True, "pid": 25968, "started": "2025-01-01T00:00:00Z"}, served["tick"])
        self.assertEqual([], served["lanes"])
        applied.write_bytes(b"\0" * 20)
        self.assertIsNone(self.get("/api/lanes")["controls_applied"])


class RingsidePreviewTests(unittest.TestCase):
    def test_the_preview_buttons_cannot_reach_the_real_open_engine(self) -> None:
        seen: list = []

        def start(_server):
            seen.extend((ringer.OPEN_ENGINE_HOME, ringer.OPEN_ENGINE_LANE_STATUS_PATH))
            raise KeyboardInterrupt  # before anything is served

        # The preview sets these for good, so each is put back afterwards.
        real = Path("the-real-open-engine")
        with mock.patch.object(ringer, "OPEN_ENGINE_HOME", real), mock.patch.object(
            ringer, "OPEN_ENGINE_LANE_STATUS_PATH", real / "lane-status.json"
        ), mock.patch.object(ringer, "read_open_engine_doctor_health"), mock.patch.dict(os.environ), mock.patch.object(
            sys, "argv", ["ringside_preview.py", "--empty"]
        ), mock.patch.object(ringer.PersistentHudServer, "start", start):
            with self.assertRaises(KeyboardInterrupt):
                ringside_preview.main()
        home, lanes = seen
        self.assertEqual(lanes.parent / "open-engine", home)
        self.assertTrue(lanes.parent.name.startswith("ringside-preview-"), lanes)


class OpenEngineTickTests(unittest.TestCase):
    IDLE = {"running": False, "pid": None, "started": None}

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.lock = Path(temp.name) / "tick.lock"
        self.probed: list = []

    def tick(self, text: str | None, alive: bool = True) -> dict:
        if text is not None:
            self.lock.write_bytes(text.encode("utf-8"))

        def probe(pid, start):
            self.probed.append((pid, start))
            return alive

        return ringer.read_open_engine_tick(self.lock, probe=probe)

    def test_live_tick_reads_as_running(self) -> None:
        answer = self.tick("\ufeff25968\r\n133801632000000000\r\n")
        self.assertEqual({"running": True, "pid": 25968, "started": "2025-01-01T00:00:00Z"}, answer)
        self.assertEqual([(25968, 133801632000000000 / 1e7)], self.probed)

    def test_anything_else_is_not_running(self) -> None:
        self.assertEqual(self.IDLE, self.tick(None))
        self.assertEqual(self.IDLE, self.tick("25968\n133801632000000000\n", alive=False))
        for text in ("", "25968\n", "abc\n133801632000000000\n", "25968\nsoon\n", "0\n133801632000000000\n",
                     "4294967296\n133801632000000000\n", "25968\n" + "9" * 400 + "\n", "9" * 5000 + "\n1\n",
                     "25968\n999999999999999999999\n", "\0" * 30):
            with self.subTest(text=text[:40]):
                self.assertEqual(self.IDLE, self.tick(text))

    @unittest.skipUnless(sys.platform == "win32", "tick.lock holds a Windows FILETIME")
    def test_this_process_is_seen_as_running(self) -> None:
        filetime = round(ringer_pid.process_start_time(os.getpid()) * 1e7)
        self.lock.write_text(f"{os.getpid()}\n{filetime}\n", encoding="ascii")
        self.assertTrue(ringer.read_open_engine_tick(self.lock)["running"])
        self.lock.write_text(f"{os.getpid()}\n{filetime - 600_000_000}\n", encoding="ascii")
        self.assertFalse(ringer.read_open_engine_tick(self.lock)["running"])


if __name__ == "__main__":
    unittest.main()
