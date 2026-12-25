"""Shared plugin test config: reap every process group a test spawned."""

import os
import stat
from pathlib import Path

import pytest

from procgroup import _reap_spawned_groups  # noqa: F401  (autouse fixture, see tests/procgroup.py)


@pytest.fixture(autouse=True)
def _drain_engine(tmp_path_factory, monkeypatch):
    """The drain checks the engine (`reflect add --help` lists --porcelain) before it handles any entry.
    Tests that drive the drain script get one that passes unless they bring their own."""
    if "REFLECT_DRAIN_REFLECT_BIN" not in os.environ:
        stub = tmp_path_factory.mktemp("engine") / "reflect"
        stub.write_text('#!/bin/sh\n[ "$2" = "--help" ] && echo "  --porcelain"\nexit 0\n')
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv("REFLECT_DRAIN_REFLECT_BIN", str(stub))
