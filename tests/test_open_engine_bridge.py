"""What Ringer passes to Open Engine when it runs one of its commands."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402


class OpenEngineEnvironmentTests(unittest.TestCase):
    def test_environment_is_clean(self) -> None:
        env = ringer.open_engine_env({"Path": "p", "PSModulePath": "x", "psmodulepath": "y", "OE_IN_LANE": "1",
                                      "oe_claim_issue": "5", "OE_HOME": "h", "USERPROFILE": "u"})
        self.assertEqual({"Path": "p", "OE_HOME": "h", "USERPROFILE": "u"}, env)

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
                    self.assertEqual(snapshot, json.load(response))

    def test_checkout_path_can_be_set_in_the_environment(self) -> None:
        code = "import ringer; print(ringer.OPEN_ENGINE_HOME.as_posix())"
        for value, expected in (("D:/somewhere/oe", "D:/somewhere/oe"), ("", "C:/Claude/open-engine")):
            with self.subTest(value=value):
                result = subprocess.run(
                    [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60,
                    env={**os.environ, "RINGER_OPEN_ENGINE_HOME": value},
                )
                self.assertEqual(expected, result.stdout.strip(), result.stderr)


if __name__ == "__main__":
    unittest.main()
