"""How a launcher tells that a dashboard is already running on its port."""
from __future__ import annotations

import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402
from open_engine_isolation import setUpModule  # noqa: E402,F401


class HudLivenessTests(unittest.TestCase):
    def serve(self, server: ThreadingHTTPServer) -> int:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def test_answer_does_not_wait_for_the_run_history(self) -> None:
        # /api/runs takes about a second with thousands of runs recorded.
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_scan(*_args: object, **_kwargs: object) -> list:
            release.wait(5)
            return []

        with tempfile.TemporaryDirectory() as temp, mock.patch.object(ringer, "scan_hud_run_states", slow_scan):
            server = ringer.PersistentHudServer(Path(temp), preferred_port=0, open_viewer=False)
            port = server.start()
            self.addCleanup(server.stop)
            self.assertTrue(ringer.hud_is_alive(port))

    def test_another_program_on_the_port_is_not_a_dashboard(self) -> None:
        class Anything(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                body = b"<title>Some other app</title>"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: object) -> None:
                pass

        self.assertFalse(ringer.hud_is_alive(self.serve(ThreadingHTTPServer(("127.0.0.1", 0), Anything))))

    def test_a_runs_own_dashboard_is_not_the_persistent_one(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            dashboard = ringer.Dashboard(Path(temp) / "runs" / "r.json", preferred_port=0, open_viewer=False)
            port = dashboard.start()
            self.addCleanup(dashboard.stop)
            self.assertFalse(ringer.hud_is_alive(port))

    def test_nothing_listening(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.assertFalse(ringer.hud_is_alive(sock.getsockname()[1]))


if __name__ == "__main__":
    unittest.main()
