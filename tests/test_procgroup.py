"""The reaper fixture leaves no process behind, even a trap-TERM busy loop."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import procgroup
import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")

TESTS = Path(__file__).parent
CONFTESTS = [TESTS / "conftest.py", TESTS.parent / "plugin" / "tests" / "conftest.py"]

# The inner test spawns a loop that ignores TERM (so only SIGKILL stops it),
# which also forks a sleeper, and records the group id. It ends WITHOUT
# cleaning up: the autouse fixture's finalizer is the only thing that can reap.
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


def _wait_group_gone(pgid: int, timeout: float = 10.0) -> list[int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not procgroup.group_members(pgid):
            return []
        time.sleep(0.05)
    return procgroup.group_members(pgid)


@pytest.mark.parametrize("conftest", CONFTESTS, ids=["tests", "plugin-tests"])
def test_real_conftest_fixture_kills_the_whole_group(tmp_path, conftest):
    """Copy the repo's own conftest next to a throwaway test: if its fixture
    registration is removed or broken, the loop survives and this fails."""
    shutil.copy(conftest, tmp_path / "conftest.py")
    (tmp_path / "test_inner.py").write_text(_INNER)
    marker, pgid_file = tmp_path / "up", tmp_path / "pgid"
    env = {
        **os.environ,
        "PG_MARKER": str(marker),
        "PG_PGID": str(pgid_file),
        "PYTHONPATH": os.pathsep.join([str(TESTS), os.environ.get("PYTHONPATH", "")]),
    }
    done = procgroup.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-c", "/dev/null",
         "--rootdir", str(tmp_path), str(tmp_path / "test_inner.py")],
        env=env, capture_output=True, text=True, timeout=60, cwd=tmp_path, check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    pgid = int(pgid_file.read_text())
    assert marker.exists(), "the trap loop never started"
    assert _wait_group_gone(pgid) == [], "a process in the group outlived teardown"


def test_run_timeout_reaps_a_trap_term_group(tmp_path):
    """On timeout the leader is still unreaped, so the group is signalled:
    TERM is ignored by both loops, so only the SIGKILL stage can end them."""
    pid_file = tmp_path / "leader"
    loop = 'trap "" TERM; (trap "" TERM; while :; do sleep 0.2; done) & wait'
    with pytest.raises(subprocess.TimeoutExpired):
        procgroup.run(["bash", "-c", f"echo $$ > {pid_file}; {loop}"], timeout=1.5)
    assert _wait_group_gone(int(pid_file.read_text())) == []


def test_reap_never_signals_after_the_leader_was_reaped(monkeypatch):
    """pid reuse: once the leader is reaped its id may belong to an unrelated
    process, so nothing may be signalled, even if the group still has a member
    (here a 2 s sleeper that ends by itself)."""
    p = procgroup.spawn(["bash", "-c", "sleep 2 >/dev/null 2>&1 & echo $!"], stdout=subprocess.PIPE)
    p.wait()
    assert procgroup.group_members(p.pid), "sleeper should still be in the group"

    def boom(*_a):
        raise AssertionError("killpg after the leader was reaped")

    monkeypatch.setattr(procgroup.os, "killpg", boom)
    procgroup.reap(p)


def test_reap_runs_once_and_unregisters(monkeypatch):
    p = procgroup.spawn(["sleep", "30"])
    procgroup.reap(p)
    assert p not in procgroup._live and p.returncode is not None

    def boom(*_a):
        raise AssertionError("second reap signalled the group")

    monkeypatch.setattr(procgroup.os, "killpg", boom)
    procgroup.reap_all()  # the fixture's teardown path: nothing left to reap
    procgroup.reap(p)


def test_run_reraises_the_timeout_not_a_cleanup_error(monkeypatch):
    def broken(*_a, **_k):
        raise OSError("cleanup exploded")

    monkeypatch.setattr(procgroup, "reap", broken)
    with pytest.raises(subprocess.TimeoutExpired):
        procgroup.run(["sleep", "30"], timeout=0.2)
    monkeypatch.undo()
    procgroup.reap_all()
