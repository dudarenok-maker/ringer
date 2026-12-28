"""Keeps a test that starts a Ringside server away from this machine's Open Engine.

A server runs oe-api.ps1 and oe-doctor.ps1 from OPEN_ENGINE_HOME and reads the files
beside OPEN_ENGINE_LANE_STATUS_PATH; both default to the operator's own. A test module
that starts one imports setUpModule from here."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import ringer


def isolate_open_engine(add_cleanup: Any) -> None:
    temp = tempfile.TemporaryDirectory()
    add_cleanup(temp.cleanup)
    home = Path(temp.name) / "open-engine"
    lanes = Path(temp.name) / ".open-engine" / "lane-status.json"
    for patch in (
        mock.patch.object(ringer, "OPEN_ENGINE_HOME", home),
        mock.patch.object(ringer, "OPEN_ENGINE_LANE_STATUS_PATH", lanes),
        # For a server that a test starts as its own process.
        mock.patch.dict(os.environ, {"RINGER_OPEN_ENGINE_HOME": str(home), "RINGER_OPEN_ENGINE_LANE_STATUS": str(lanes)}),
    ):
        patch.start()
        add_cleanup(patch.stop)


def setUpModule() -> None:
    isolate_open_engine(unittest.addModuleCleanup)
