"""Run a recall for at most so long, and at the limit end all it started.

Standard library only. It sits beside recall.py so that every hook that runs
recall has it, whatever layout the plugin was installed in.
"""

from __future__ import annotations

import os
import signal
import subprocess


def _processes_under() -> dict[int, list[int]]:
    """{parent: children} of every process; {} where `ps` cannot be run."""
    try:
        table = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True,
                               timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    under: dict[int, list[int]] = {}
    for row in table.split("\n"):
        if len(row.split()) == 2:
            child, parent = map(int, row.split())
            under.setdefault(parent, []).append(child)
    return under


def _signal(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _windows_job(proc: subprocess.Popen) -> tuple | None:
    """A job object holding `proc` and all it starts from now on (called right after
    the launch, before it can have started anything); None if Windows refuses one."""
    try:
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        job = kernel.CreateJobObjectW(None, None)
        if job and kernel.AssignProcessToJobObject(job, int(proc._handle)):
            return kernel, job
    except OSError:
        pass
    return None


def _end_tree(proc: subprocess.Popen, job: tuple | None = None) -> None:
    """Kill `proc` and every process under it. They stay in the hook's process group,
    so that whoever cancels the hook still ends them; hence no group kill here."""
    if os.name == "nt":  # the job ends all at once, also what is starting right now
        if not (job and job[0].TerminateJobObject(job[1], 1)):
            proc.kill()
        return
    # Freeze before listing: a frozen process starts nothing, so none is missed.
    tree: set[int] = set()
    found = {proc.pid}
    while found:
        for pid in found:
            _signal(pid, signal.SIGSTOP)
        tree |= found
        under = _processes_under()
        found = {child for pid in tree for child in under.get(pid, [])} - tree
    for pid in tree:
        _signal(pid, signal.SIGKILL)


def run_to_limit(cmd: list[str], limit: float) -> subprocess.CompletedProcess:
    """Run `cmd` for at most `limit` seconds; at the limit end all it started, then raise."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    job = _windows_job(proc) if os.name == "nt" else None
    try:
        out, err = proc.communicate(timeout=limit)
    except BaseException:
        _end_tree(proc, job)
        try:
            proc.communicate(timeout=5)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
