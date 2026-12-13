"""Spawn test helpers in their own process group and reap the whole group.

Helpers that trap TERM, busy-loop or sleep outlive a test that only kills its
direct child (subprocess.run's timeout, child.kill(), terminate()). Everything
spawned through here gets start_new_session=True, so the child leads a group
that holds all its descendants, and the autouse fixture below kills that group
(SIGTERM, short wait, SIGKILL) when the test ends, pass or fail.

Limit: a descendant that calls setpgid itself (GNU `timeout` does) leaves the
group and is not reaped here.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import pytest

_live: list[subprocess.Popen] = []
# Captured at import: some tests monkeypatch subprocess.Popen, and teardown must still work.
_Popen = subprocess.Popen


def spawn(*args, **kwargs) -> subprocess.Popen:
    """subprocess.Popen, but leading its own process group; reaped at test end."""
    kwargs["start_new_session"] = True
    p = _Popen(*args, **kwargs)
    _live.append(p)
    return p


def run(*args, timeout=None, input=None, check=False, capture_output=False, **kwargs):
    """subprocess.run, but the whole group is reaped on timeout and on exit."""
    if capture_output:
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    p = spawn(*args, **kwargs)
    try:
        out, err = p.communicate(input, timeout=timeout)
    except BaseException:
        reap(p)
        raise
    reap(p)  # the leader exited; its background children may not have
    cp = subprocess.CompletedProcess(p.args, p.returncode, out, err)
    if check:
        cp.check_returncode()
    return cp


def group_members(pgid: int) -> list[int]:
    """Live (non-zombie) pids in process group pgid."""
    out = _Popen(
        ["ps", "-A", "-o", "pid=,pgid=,stat="], stdout=subprocess.PIPE, text=True
    ).communicate()[0]
    pids = []
    for line in out.splitlines():
        f = line.split()
        if len(f) == 3 and f[1] == str(pgid) and not f[2].startswith("Z"):
            pids.append(int(f[0]))
    return pids


def reap(p: subprocess.Popen, grace: float = 2.0) -> None:
    """Kill p's whole process group: SIGTERM, wait up to grace, then SIGKILL."""
    pgid = p.pid
    if sys.platform != "win32":
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline and group_members(pgid):
            time.sleep(0.05)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        p.wait(timeout=10)
    finally:
        for f in (p.stdin, p.stdout, p.stderr):
            if f:
                f.close()


def reap_all() -> None:
    while _live:
        reap(_live.pop())


@pytest.fixture(autouse=True)
def _reap_spawned_groups():
    yield
    reap_all()
