#!/usr/bin/env python3
"""The HUD must never share its port with another HUD (Windows SO_REUSEADDR bug)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402
from ringer import (  # noqa: E402
    AppConfig,
    ArtifactConfig,
    Dashboard,
    EvalConfig,
    PersistentHudServer,
    ReusableThreadingHTTPServer,
)
from open_engine_isolation import setUpModule  # noqa: E402,F401


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class ExclusiveBindTests(unittest.TestCase):
    def test_second_server_cannot_bind_a_port_already_listening(self) -> None:
        port = free_port()
        first = ReusableThreadingHTTPServer(("127.0.0.1", port), ringer.BaseHTTPRequestHandler)
        self.addCleanup(first.server_close)
        with self.assertRaises(OSError):
            second = ReusableThreadingHTTPServer(("127.0.0.1", port), ringer.BaseHTTPRequestHandler)
            second.server_close()

    def test_persistent_hud_start_fails_loudly_when_port_is_held(self) -> None:
        port = free_port()
        holder = ReusableThreadingHTTPServer(("127.0.0.1", port), ringer.BaseHTTPRequestHandler)
        self.addCleanup(holder.server_close)
        with tempfile.TemporaryDirectory() as temp:
            hud = PersistentHudServer(Path(temp), preferred_port=port, open_viewer=False)
            with self.assertRaisesRegex(RuntimeError, "already in use"):
                hud.start()
        self.assertIsNone(hud.httpd)

    def test_restart_after_close_can_rebind_same_port(self) -> None:
        port = free_port()
        first = ReusableThreadingHTTPServer(("127.0.0.1", port), ringer.BaseHTTPRequestHandler)
        first.server_close()
        again = ReusableThreadingHTTPServer(("127.0.0.1", port), ringer.BaseHTTPRequestHandler)
        again.server_close()

    def test_bind_does_no_reverse_dns_lookup(self) -> None:
        # HTTPServer.server_bind calls socket.getfqdn() on the bound address. On
        # a macOS host whose resolver is slow or offline that blocks for tens of
        # seconds, and every run starts a Dashboard, so `ask` hung on CI.
        with mock.patch.object(socket, "getfqdn", side_effect=AssertionError("reverse DNS lookup")):
            server = ReusableThreadingHTTPServer(("127.0.0.1", 0), ringer.BaseHTTPRequestHandler)
        self.addCleanup(server.server_close)
        self.assertEqual("127.0.0.1", server.server_name)
        self.assertEqual(server.server_address[1], server.server_port)
        self.assertNotEqual(0, server.server_port)

    def test_a_burst_of_connections_is_not_refused(self) -> None:
        # Nothing accepts here, so every connection stays in the listen queue. A
        # full one refuses the next or lets it time out.
        server = ReusableThreadingHTTPServer(("127.0.0.1", 0), ringer.BaseHTTPRequestHandler)
        self.addCleanup(server.server_close)
        for number in range(1, 61):
            try:
                conn = socket.create_connection(server.server_address, timeout=2)
            except OSError as exc:
                self.fail(f"connection {number} of 60: {exc!r}")
            self.addCleanup(conn.close)

    @unittest.skipUnless(sys.platform == "win32", "SO_REUSEADDR double-bind is Windows-specific")
    def test_windows_uses_exclusive_addr_not_reuse_addr(self) -> None:
        self.assertFalse(ReusableThreadingHTTPServer.allow_reuse_address)

    @unittest.skipIf(sys.platform == "win32", "POSIX keeps SO_REUSEADDR for TIME_WAIT")
    def test_posix_keeps_reuse_addr(self) -> None:
        self.assertTrue(ReusableThreadingHTTPServer.allow_reuse_address)


class LoserOfBindRaceTests(unittest.TestCase):
    """Two spawns that both probed 'dead' race to bind; the loser must exit cleanly."""

    def make_config(self, root: Path, port: int) -> AppConfig:
        return AppConfig(
            path=None,
            identity_default=None,
            state_dir=root / "state",
            dashboard_port_base=8787,
            hud_port=port,
            hud_app_path=None,
            allow_full_access=False,
            eval=EvalConfig(backend="jsonl", jsonl_path=root / "eval.jsonl"),
            engines={},
            artifact=ArtifactConfig(
                enabled=False,
                out_template=str(root / "live.html"),
                report_template=str(root / "report.html"),
                index_out=root / "index.html",
            ),
        )

    def test_bind_failure_with_live_hud_is_reported_as_already_running(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cfg = self.make_config(Path(temp), free_port())
            probes = iter([False, True])  # pre-bind probe misses, post-failure probe hits
            out = io.StringIO()
            with (
                mock.patch.object(ringer, "hud_is_alive", side_effect=lambda _p: next(probes)),
                mock.patch.object(PersistentHudServer, "start", side_effect=RuntimeError("port in use")),
                contextlib.redirect_stdout(out),
            ):
                code = ringer.run_persistent_hud(cfg, port=None, open_viewer=False)
            self.assertEqual(0, code)
            self.assertIn("already running", out.getvalue())

    def test_bind_failure_without_live_hud_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cfg = self.make_config(Path(temp), free_port())
            err = io.StringIO()
            with (
                mock.patch.object(ringer, "hud_is_alive", return_value=False),
                mock.patch.object(PersistentHudServer, "start", side_effect=RuntimeError("port in use")),
                contextlib.redirect_stderr(err),
            ):
                code = ringer.run_persistent_hud(cfg, port=None, open_viewer=False)
            self.assertEqual(1, code)
            self.assertIn("port in use", err.getvalue())

    def test_open_viewer_is_honoured_when_the_race_is_lost(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cfg = self.make_config(Path(temp), free_port())
            probes = iter([False, True])
            opened: list[str] = []
            with (
                mock.patch.object(ringer, "hud_is_alive", side_effect=lambda _p: next(probes)),
                mock.patch.object(PersistentHudServer, "start", side_effect=RuntimeError("port in use")),
                mock.patch.object(ringer, "open_in_browser", side_effect=opened.append),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                code = ringer.run_persistent_hud(cfg, port=None, open_viewer=True)
            self.assertEqual(0, code)
            self.assertEqual([f"http://127.0.0.1:{cfg.hud_port}"], opened)


class DashboardBindTests(unittest.TestCase):
    """Concurrent runs must not share a dashboard port (Windows SO_REUSEADDR double-bind)."""

    def test_two_dashboards_get_distinct_ports_and_serve_their_own_state(self) -> None:
        preferred = free_port()
        dashboards: list[Dashboard] = []
        with tempfile.TemporaryDirectory() as temp:
            for name in ("a", "b"):
                state = Path(temp) / name / "runs"
                state.mkdir(parents=True)
                (state / "state.json").write_text(json.dumps({"run": name}), encoding="utf-8")
                dash = Dashboard(state / "state.json", preferred, open_viewer=False)
                dash.start()
                assert dash.httpd is not None
                self.addCleanup(dash.httpd.server_close)
                self.addCleanup(dash.httpd.shutdown)
                dashboards.append(dash)
            self.assertNotEqual(dashboards[0].port, dashboards[1].port)
            for dash, name in zip(dashboards, ("a", "b")):
                with urllib.request.urlopen(f"http://127.0.0.1:{dash.port}/state.json", timeout=5) as resp:
                    self.assertEqual(name, json.load(resp)["run"])


class NoHudEnvTests(unittest.TestCase):
    def test_ringer_no_hud_skips_probe_and_spawn(self) -> None:
        cfg = LoserOfBindRaceTests().make_config(Path(tempfile.gettempdir()), free_port())
        with (
            mock.patch.dict(os.environ, {"RINGER_NO_HUD": "1"}),
            mock.patch.object(ringer, "hud_is_alive", side_effect=AssertionError("probed")),
            mock.patch.object(ringer.subprocess, "Popen", side_effect=AssertionError("spawned")),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            ringer.ensure_hud_running(cfg, open_browser=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
