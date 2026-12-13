"""The reaper fixture leaves no process behind, even a trap-TERM busy loop."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import procgroup

TESTS = Path(__file__).parent

# The inner test spawns a loop that ignores TERM (so only SIGKILL stops it),
# a grandchild sleeper, and records the group id. It ends WITHOUT cleaning up:
# the autouse fixture's finalizer is the only thing that can reap them.
_INNER = textwrap.dedent("""
    import os, time
    from pathlib import Path
    import procgroup

    def test_leaves_a_trap_term_loop_running():
        marker, pgid_file = Path(os.environ['PG_MARKER']), Path(os.environ['PG_PGID'])
        p = procgroup.spawn(
            ["bash", "-c", 'trap "" TERM; touch ' + str(marker) + '; while :; do sleep 0.2; done'],
            stdout=procgroup.subprocess.DEVNULL,
        )
        pgid_file.write_text(str(p.pid))
        for _ in range(100):
            if marker.exists():
                break
            time.sleep(0.1)
        assert marker.exists()
        assert procgroup.group_members(p.pid), "loop must be alive before teardown"
""")


def test_fixture_teardown_kills_the_whole_group(tmp_path):
    inner = tmp_path / "test_inner.py"
    inner.write_text(_INNER)
    marker, pgid_file = tmp_path / "up", tmp_path / "pgid"
    env = {**os.environ, "PG_MARKER": str(marker), "PG_PGID": str(pgid_file), "PYTHONPATH": os.pathsep.join([str(TESTS), os.environ.get("PYTHONPATH", "")])}
    conftest = tmp_path / "conftest.py"
    conftest.write_text("from procgroup import _reap_spawned_groups  # noqa: F401\n")
    try:
        done = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-c", "/dev/null",
             "--rootdir", str(tmp_path), str(inner)],
            env=env, capture_output=True, text=True, timeout=60, cwd=tmp_path, check=False,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        pgid = int(pgid_file.read_text())
        assert marker.exists(), "the trap loop never started"
        assert procgroup.group_members(pgid) == [], "a process in the group outlived teardown"
    finally:
        if pgid_file.exists():  # safety net so a failing assert cannot leak the loop
            import signal
            try:
                os.killpg(int(pgid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_run_reaps_a_background_child_that_outlives_its_leader():
    cp = procgroup.run(
        ["bash", "-c", 'trap "" TERM; (trap "" TERM; while :; do sleep 0.2; done) >/dev/null 2>&1 & echo $!'],
        capture_output=True, text=True, timeout=30,
    )
    child = int(cp.stdout)
    time.sleep(0.2)
    assert subprocess.run(["kill", "-0", str(child)], check=False, capture_output=True).returncode != 0
