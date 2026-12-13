"""Spawn test helpers in their own process group and reap the whole group.

Helpers that trap TERM, busy-loop or sleep outlive a test that only kills its
direct child (subprocess.run's timeout, child.kill(), terminate()). On POSIX
everything spawned through here gets start_new_session=True, so the child
leads a group that holds all its descendants, and the autouse fixture below
kills that group (SIGTERM, short wait, SIGKILL) when the test ends, pass or
fail. On Windows there are no process groups to signal: the direct child is
terminated, then killed.

Safety: a pgid is signalled only while its leader is unreaped (even as a
zombie the leader pins the id): signal, wait for the group to empty, then reap
the leader. Once the leader has been reaped the id may be recycled by an
unrelated process, so nothing is ever signalled after that.

Limits: a descendant that calls setpgid itself (GNU `timeout` does) leaves the
group and is not reaped here; and children that outlive a leader somebody
already waited on (run() returning normally, child.wait()) are not reaped.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import pytest

_POSIX = sys.platform != "win32"
_live: list[subprocess.Popen] = []
# Captured at import: some tests monkeypatch subprocess.Popen, and teardown must still work.
_Popen = subprocess.Popen


def spawn(*args, **kwargs) -> subprocess.Popen:
    """subprocess.Popen, but leading its own process group; reaped at test end."""
    if _POSIX:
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
        try:
            reap(p)
        except Exception:
            pass  # never mask the timeout / interrupt that got us here
        raise
    reap(p)  # leader already reaped by communicate(): unregisters, closes pipes
    cp = subprocess.CompletedProcess(p.args, p.returncode, out, err)
    if check:
        cp.check_returncode()
    return cp


def group_members(pgid: int) -> list[int]:
    """Live (non-zombie) pids in process group pgid. POSIX only."""
    out = _Popen(
        ["ps", "-A", "-o", "pid=,pgid=,stat="], stdout=subprocess.PIPE, text=True
    ).communicate()[0]
    pids = []
    for line in out.splitlines():
        f = line.split()
        if len(f) == 3 and f[1] == str(pgid) and not f[2].startswith("Z"):
            pids.append(int(f[0]))
    return pids


def _signal_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _reap_group(p: subprocess.Popen, grace: float) -> None:
    if p.returncode is not None:
        return  # leader reaped: its pgid may be recycled, never signal it
    pgid = p.pid  # unreaped leader (even a zombie) pins the id
    _signal_group(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and group_members(pgid):
        time.sleep(0.05)
    if group_members(pgid):
        _signal_group(pgid, signal.SIGKILL)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline and group_members(pgid):
            time.sleep(0.05)


def _reap_direct(p: subprocess.Popen, grace: float) -> None:
    if p.poll() is not None:
        return
    p.terminate()
    try:
        p.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        p.kill()


def reap(p: subprocess.Popen, grace: float = 2.0) -> None:
    """Kill p's whole process group: SIGTERM, wait up to grace, then SIGKILL.
    The leader is reaped last. Runs once per process: it unregisters p."""
    if p in _live:
        _live.remove(p)
    try:
        (_reap_group if _POSIX else _reap_direct)(p, grace)
    finally:
        try:
            p.wait(timeout=10)
        finally:
            for f in (p.stdin, p.stdout, p.stderr):
                if f:
                    f.close()


def reap_all() -> None:
    first: BaseException | None = None
    while _live:
        try:
            reap(_live[0])
        except Exception as e:  # keep reaping the rest; report the first at the end
            first = first or e
    if first:
        raise first


@pytest.fixture(autouse=True)
def _reap_spawned_groups():
    yield
    reap_all()
