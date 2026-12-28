#!/usr/bin/env python3
"""Both HUD servers answer only requests addressed to a loopback Host."""
from __future__ import annotations

import http.client
import socket
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ringer import Dashboard, PersistentHudServer, hud_is_alive  # noqa: E402
from open_engine_isolation import setUpModule  # noqa: E402,F401

ALLOWED = ("127.0.0.1", "127.0.0.1:{port}", "localhost", "localhost:{port}", "LocalHost:{port}", "[::1]", "[::1]:{port}")
REFUSED = (
    ("evil.test",),
    ("evil.test:{port}",),
    ("127.0.0.1.evil.test",),
    ("localhost.evil.test:{port}",),
    ("evil-localhost",),
    ("127.0.0.1.",),
    ("localhost.:{port}",),
    ("127.0.0.1@evil.test",),
    ("evil.test@127.0.0.1",),
    ("127.0.0.1:{port}@evil.test",),
    ("127.0.0.1:",),
    ("127x0x0x1",),
    ("0.0.0.0:{port}",),
    ("::1",),
    ("",),
    (),  # no Host header at all
    ("127.0.0.1", "evil.test"),  # two Host headers
)


class HudHostCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_dir = Path(tmp.name)
        (state_dir / "runs").mkdir()
        (state_dir / "artifacts").mkdir()
        (state_dir / "artifacts" / "live.html").write_text("artifact", encoding="utf-8")
        self.hud = PersistentHudServer(state_dir, preferred_port=0, open_viewer=False)
        dashboard = Dashboard(state_dir / "runs" / "run.json", preferred_port=0, open_viewer=False)
        self.servers = {}
        for name, server, paths in (
            ("hud", self.hud, ("/", "/api/runs", "/api/viewer-ping", "/ringside.css", "/artifacts/live.html")),
            ("dashboard", dashboard, ("/", "/state.json", "/artifacts/live.html")),
        ):
            self.servers[name] = (server.start(), paths)
            self.addCleanup(server.stop)

    def request(self, port: int, path: str, hosts: tuple[str, ...], method: str = "GET") -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.putrequest(method, path, skip_host=True)
            for host in hosts:
                conn.putheader("Host", host.format(port=port))
            conn.putheader("Origin", "tauri://localhost")
            conn.endheaders()
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def test_loopback_hosts_are_served(self) -> None:
        for name, (port, paths) in self.servers.items():
            for path in paths:
                for host in ALLOWED:
                    with self.subTest(server=name, path=path, host=host):
                        self.assertIn(self.request(port, path, (host,))[0], (200, 204))

    def test_other_hosts_are_refused_before_any_route(self) -> None:
        for name, (port, paths) in self.servers.items():
            for path in (*paths, "/no-such-route"):
                for hosts in REFUSED:
                    with self.subTest(server=name, path=path, hosts=hosts):
                        status, headers, body = self.request(port, path, hosts)
                        self.assertEqual((403, b"Forbidden\n"), (status, body))
                        self.assertEqual("text/plain; charset=utf-8", headers["Content-Type"])
                        self.assertNotIn("Access-Control-Allow-Origin", headers)
            with self.subTest(server=name, method="POST"):
                self.assertEqual(403, self.request(port, "/", ("evil.test",), "POST")[0])
        self.assertIsNone(self.hud.last_viewer_ping)

    def test_http_0_9_requests_are_refused_without_an_error(self) -> None:
        # Python 3.14 leaves headers as a plain dict for HTTP/0.9; do the same on
        # every version, so this fails on older ones too if that breaks the check.
        parse_request = BaseHTTPRequestHandler.parse_request

        def parse_like_3_14(handler: BaseHTTPRequestHandler) -> bool:
            parsed = parse_request(handler)
            handler.headers = {}
            return parsed

        for name, (port, _paths) in self.servers.items():
            with self.subTest(server=name), mock.patch.object(BaseHTTPRequestHandler, "parse_request", parse_like_3_14):
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock, sock.makefile("rb") as reply:
                    sock.sendall(b"GET /\r\n\r\n")
                    # HTTP/0.9 has no status line or headers, only the body.
                    self.assertEqual(b"Forbidden\n", reply.read())

    def test_ringers_own_liveness_probe_is_served(self) -> None:
        self.assertTrue(hud_is_alive(self.servers["hud"][0]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
