"""Backed-up adapter identity migration without moving memory or runtime state.

Inventory is read-only. Apply journals a recoverable snapshot before invoking an
adapter; rollback refuses to overwrite edits made since the completed migration.
Claude native plugin and launchd cutovers remain explicit operator actions.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path

import click

from reflect_kb import _filelock

_WINDOWS = os.name == "nt"
_log = logging.getLogger(__name__)
HARNESSES = ("codex", "copilot", "hermes")


def _plugin_root() -> Path:
    bundled = Path(__file__).parent / "_plugin"
    if bundled.is_dir():
        return bundled
    return Path(__file__).resolve().parents[2] / "plugin"


def _paths(home: Path, harness: str) -> list[Path]:
    paths = [home / f".{harness}" / "skills"]
    if harness == "codex":
        paths.append(home / ".codex" / "hooks.json")
    if harness == "copilot":
        paths.append(home / ".copilot" / "hooks")
    return paths


def _safe_tree(path: Path, home: Path) -> None:
    # The selected path and every parent up to home must be real directories or
    # files: a symlink there could redirect the snapshot or restore outside home.
    current = path
    while current != home:
        if current.is_symlink():
            raise click.ClickException(f"Refusing symlink path: {current}")
        current = current.parent
    if path.is_dir():
        # Links inside the tree (shared skill directories) are data to preserve,
        # snapshotted as links and never followed.
        for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
            for name in dirnames + filenames:
                mode = os.lstat(os.path.join(dirpath, name)).st_mode
                if not (stat.S_ISLNK(mode) or stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                    raise click.ClickException(f"Unsupported file type: {os.path.join(dirpath, name)}")


def _record(digest, *fields: bytes) -> None:
    # Length-delimited so adjacent fields can never run together into another tree.
    for field in fields:
        digest.update(len(field).to_bytes(8, "big"))
        digest.update(field)


def _digest(path: Path) -> str | None:
    """Digest of type, mode, link target and content for a path and its tree."""
    if not os.path.lexists(path):
        return None
    digest = hashlib.sha256()

    def add(entry: str, relative: str) -> None:
        info = os.lstat(entry)
        mode = f"{stat.S_IMODE(info.st_mode):o}".encode()
        if stat.S_ISLNK(info.st_mode):
            kind, payload = b"l", os.readlink(entry).encode()
        elif stat.S_ISDIR(info.st_mode):
            kind, payload = b"d", b""
        else:
            kind = b"f"
            with open(entry, "rb") as stream:
                payload = hashlib.file_digest(stream, "sha256").hexdigest().encode()
        _record(digest, kind, relative.encode(), mode, payload)

    add(str(path), "")
    if path.is_dir() and not path.is_symlink():
        found = []
        for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
            for name in dirnames + filenames:
                full = os.path.join(dirpath, name)
                found.append((os.path.relpath(full, path), full))
        for relative, full in sorted(found):
            add(full, relative)
    return digest.hexdigest()


def _digest_v1(path: Path) -> str | None:
    """Digest used by journal version 1 (kept only to verify and recover those transactions)."""
    if not path.exists():
        return None
    digest = hashlib.sha256()
    if path.is_file():
        digest.update(path.read_bytes())
    else:
        for entry in sorted(path.rglob("*")):
            digest.update(str(entry.relative_to(path)).encode())
            digest.update(b"d" if entry.is_dir() else b"f")
            if entry.is_file():
                digest.update(entry.read_bytes())
    return digest.hexdigest()


def _digest_for(journal: dict):
    return _digest_v1 if journal.get("version") == 1 else _digest


def _remove_path(path: Path) -> None:
    """Delete a file, a link (never its target) or a tree."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _fsync_chain(path: Path, stop: Path) -> None:
    """Sync a directory and every parent up to and including stop (new ancestors included)."""
    current = path
    while True:
        _fsync_dir(current)
        if current == stop or current == current.parent:
            return
        current = current.parent


def _fsync_dir(path: Path) -> None:
    if os.name != "posix":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_tree(path: Path, stop: Path) -> None:
    """Flush a path's file data and its directory entries, then every parent up to stop."""
    if path.is_dir() and not path.is_symlink():
        for dirpath, dirnames, filenames in os.walk(path, topdown=False, followlinks=False):
            for name in filenames:
                full = os.path.join(dirpath, name)
                if not os.path.islink(full):
                    descriptor = os.open(full, os.O_RDONLY)
                    try:
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
            _fsync_dir(Path(dirpath))
    elif path.is_file() and not path.is_symlink():
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    parent = path.parent
    while True:
        _fsync_dir(parent)
        if parent == stop or parent == parent.parent:
            break
        parent = parent.parent


def _write_journal(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        os.chmod(temporary, 0o600)
        json.dump(data, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    _fsync_dir(path.parent)


@contextmanager
def _locked(home: Path):
    root = home / ".reflect" / "rename-migrations"
    _safe_tree(root, home)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    with (root / "migration.lock").open("a") as lock:
        try:
            _filelock.lock(lock, blocking=False)
        except BlockingIOError:
            raise click.ClickException("Another identity migration is active") from None
        yield root


_CREATE_NEW_PROCESS_GROUP, _CREATE_SUSPENDED = 0x200, 0x4


def _popen_kwargs() -> dict:
    if _WINDOWS:
        # Suspended, so the adapter joins its Job Object before it can run or spawn anything.
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", _CREATE_NEW_PROCESS_GROUP)
                | _CREATE_SUSPENDED}
    return {"start_new_session": True}


def _kernel32():
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes, kernel32.CreateJobObjectW.restype = [wintypes.LPVOID, wintypes.LPCWSTR], wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes, kernel32.AssignProcessToJobObject.restype = [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL
    kernel32.TerminateJobObject.argtypes, kernel32.TerminateJobObject.restype = [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL
    kernel32.CloseHandle.argtypes, kernel32.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
    return kernel32


def _resume_process(process: subprocess.Popen) -> None:
    """Resume the suspended adapter; Popen exposes no thread handle, so use NtResumeProcess on the process handle."""
    import ctypes
    from ctypes import wintypes

    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtResumeProcess.argtypes, ntdll.NtResumeProcess.restype = [wintypes.HANDLE], ctypes.c_long
    if ntdll.NtResumeProcess(int(process._handle)) != 0:
        raise OSError("could not resume the adapter process")


def _job_for(process: subprocess.Popen):
    """Windows: put the (suspended) adapter in a Job Object that kills every member when closed.

    Raises OSError when the job cannot be built or joined: running the adapter outside
    a job would leave the rollback unable to stop its descendants.
    """
    import ctypes
    from ctypes import wintypes

    class _Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kernel32 = _kernel32()
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise OSError("could not create a Job Object for the adapter")
    try:
        info = _Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError("could not configure the adapter's Job Object")
        if not kernel32.AssignProcessToJobObject(job, int(process._handle)):
            raise OSError("could not assign the adapter to its Job Object")
    except BaseException:
        kernel32.CloseHandle(job)
        raise
    return job


def _warn(message: str, *args) -> None:
    """Log a warning; a failing log handler must never change how the adapter is cleaned up."""
    try:
        _log.warning(message, *args)
    except Exception:  # noqa: BLE001, S110
        pass


def _kill_tree(process: subprocess.Popen, job=None) -> None:
    """Kill the adapter and every descendant. POSIX: its process group; Windows: closing its Job Object."""
    if _WINDOWS:
        closed = False
        try:
            if job:
                terminated = False
                try:
                    kernel32 = _kernel32()
                    try:
                        terminated = bool(kernel32.TerminateJobObject(job, 1))   # ends every member now, even after the adapter exited
                    finally:
                        closed = bool(kernel32.CloseHandle(job))     # always attempted: KILL_ON_JOB_CLOSE is the backstop
                except (OSError, AttributeError):
                    pass                                             # whatever closed already holds stands
                if not terminated:                                   # logged after the close result is settled
                    _warn("could not terminate the Job Object of adapter %s", process.pid)
        finally:                                                     # also when something unexpected is propagating
            if not closed:                                           # no job, or it would not close: walk the tree
                try:
                    done = subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                                          capture_output=True, timeout=30, check=False)
                    if done.returncode:
                        _warn("taskkill for adapter %s exited %s", process.pid, done.returncode)
                except (OSError, subprocess.SubprocessError):
                    pass
            try:
                process.kill()
            except OSError:
                pass
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:                      # the group is already gone
        pass


@contextmanager
def _signals_blocked():
    """Hold interrupts back so cleanup cannot be cut short by a second Ctrl-C or SIGTERM."""
    if _WINDOWS or not hasattr(signal, "pthread_sigmask"):
        yield
        return
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def _run_adapter(command: list[str], timeout: float) -> subprocess.CompletedProcess:
    """Run the adapter in its own process group; on EVERY exit path its tree is dead.

    The migration lock is held by the caller until this returns, so a timeout,
    interrupt, termination or even a successful exit that left descendants behind
    can never let an adapter keep writing while rollback restores files.
    """
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **_popen_kwargs()
    )
    job = None
    try:
        if _WINDOWS:
            job = _job_for(process)
            _resume_process(process)
        output, errors = process.communicate(timeout=timeout)
    except BaseException:
        with _signals_blocked():
            _kill_tree(process, job)
            process.communicate()
        raise
    with _signals_blocked():
        _kill_tree(process, job)         # descendants that outlived the adapter (redirected pipes)
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, command, output, errors)
    return subprocess.CompletedProcess(command, 0, output, errors)


@contextmanager
def _terminate_as_interrupt():
    """Treat SIGTERM like Ctrl-C so the unwind path (kill adapter, keep journal) runs."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def handler(signum, frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _restore(home: Path, backup: Path, journal: dict) -> None:
    # Validate every snapshot before deleting even one live path. A missing or
    # corrupt backup must never turn rollback into data loss.
    for item in journal["paths"]:
        source = backup / "files" / item["path"]
        _safe_tree(source, home)
        if item["existed"] and (
            "before" not in item or _digest_for(journal)(source) != item["before"]
        ):
            raise click.ClickException("Backup integrity check failed; live files left untouched")
    journal["state"] = "restoring"
    _write_journal(backup / "journal.json", journal)
    for index, item in enumerate(journal["paths"]):
        target = home / item["path"]
        _safe_tree(target, home)
        progress = item.get("restore_state", "pending")
        expected = item.get("before")
        actual = _digest_for(journal)(target)
        if progress == "restored":
            if actual != expected:
                raise click.ClickException(f"Changed after restoration; refusing overwrite: {target}")
            continue
        if progress == "pending" and "after" in item and actual != item["after"]:
            raise click.ClickException(f"Changed since migration; refusing overwrite: {target}")
        # Journal before destructive work. A failed/interrupting copy is retried
        # from the immutable snapshot, including when a live path is absent.
        item["restore_state"] = "restoring"
        _write_journal(backup / "journal.json", journal)
        stage = backup / f"restore-{index}"
        if stage.is_dir():
            shutil.rmtree(stage)
        elif stage.exists():
            stage.unlink()
        if item["existed"]:
            source = backup / "files" / item["path"]
            if source.is_dir():
                shutil.copytree(source, stage, symlinks=True)
            else:
                shutil.copy2(source, stage, follow_symlinks=False)
            if _digest_for(journal)(stage) != expected:
                raise click.ClickException("Staged restore failed integrity check")
        _remove_path(target)
        if target.parent.exists():
            _fsync_dir(target.parent)        # the deletion itself must be durable before the journal advances
        if item["existed"]:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(stage), str(target))
            _fsync_tree(target, home)
        item["restore_state"] = "restored"
        _write_journal(backup / "journal.json", journal)


@click.group("migrate")
def migration_group():
    """Inspect, migrate, or roll back adapter identity registrations."""


@migration_group.command("inspect")
@click.option("--home", type=click.Path(path_type=Path), default=Path.home)
def inspect(home: Path):
    """Read-only inventory, without dumping configuration or memory contents."""
    home = home.expanduser().resolve()
    inventory = {}
    for harness in HARNESSES:
        inventory[harness] = {
            str(path.relative_to(home)): path.exists() for path in _paths(home, harness)
        }
    for relative in (
        ".claude/plugins/installed_plugins.json", ".learnings", ".reflect",
        "Library/LaunchAgents/com.reflect.drain.plist",
    ):
        inventory[relative] = (home / relative).exists()
    click.echo(json.dumps(inventory, indent=2))


@migration_group.command("apply")
@click.option("--home", type=click.Path(path_type=Path), default=Path.home)
@click.option("--harness", type=click.Choice(HARNESSES), required=True)
def apply(home: Path, harness: str):
    """Migrate one adapter, saving a recoverable snapshot first.

    Close active harness sessions before applying. This command does not change
    native Claude plugin registrations, launchd jobs, git hooks, or memory data.
    """
    home = home.expanduser().resolve()
    script = _plugin_root() / "adapters" / harness / f"{harness}_adapter.py"
    if not script.is_file():
        raise click.ClickException("Bundled adapter is missing; reinstall the package")
    paths = _paths(home, harness)
    for path in paths:
        _safe_tree(path, home)
    with _locked(home) as root:
        for unfinished in root.glob("*/journal.json"):
            if json.loads(unfinished.read_text())["state"] in {"prepared", "applying", "restoring"}:
                raise click.ClickException(
                    f"Incomplete migration requires rollback: {unfinished.parent.name}"
                )
        transaction = uuid.uuid4().hex
        backup = root / transaction
        backup.mkdir(mode=0o700)
        journal = {"version": 2, "home": str(home), "harness": harness,
                   "state": "prepared", "paths": []}
        for path in paths:
            relative = str(path.relative_to(home))
            journal["paths"].append({"path": relative, "existed": path.exists(),
                                     "before": _digest(path)})
            if path.exists():
                destination = backup / "files" / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                if path.is_dir():
                    shutil.copytree(path, destination, symlinks=True)
                else:
                    shutil.copy2(path, destination, follow_symlinks=False)
                expected = journal["paths"][-1]["before"]
                if _digest(destination) != expected or _digest(path) != expected:
                    raise click.ClickException("Files changed during snapshot; migration not started")
                _fsync_tree(destination, backup.parent)
        journal_path = backup / "journal.json"
        # Snapshot data, the transaction directory and every directory created on the way
        # to it are durable before the adapter mutates anything.
        _fsync_chain(backup, stop=home)
        _write_journal(journal_path, journal)
        journal["state"] = "applying"
        _write_journal(journal_path, journal)
        try:
            with _terminate_as_interrupt():
                _run_adapter([sys.executable, str(script), "install", "--home", str(home)], timeout=120)
        except (subprocess.SubprocessError, OSError) as exc:
            _restore(home, backup, journal)
            journal["state"] = "rolled_back"
            _write_journal(journal_path, journal)
            # Adapter output can contain user configuration; never echo it here.
            raise click.ClickException(
                f"Adapter migration failed ({type(exc).__name__}); snapshot restored. "
                f"Transaction: {transaction}"
            ) from None
        for item in journal["paths"]:
            item["after"] = _digest(home / item["path"])
        journal["state"] = "complete"
        _write_journal(journal_path, journal)
        click.echo(f"Migration complete. Transaction: {transaction}")


@migration_group.command("rollback")
@click.argument("transaction")
@click.option("--home", type=click.Path(path_type=Path), default=Path.home)
def rollback(transaction: str, home: Path):
    """Restore a transaction; reject edits made after completed migration."""
    if len(transaction) != 32 or any(c not in "0123456789abcdef" for c in transaction):
        raise click.BadParameter("Expected the transaction ID printed by apply")
    home = home.expanduser().resolve()
    with _locked(home) as root:
        backup = root / transaction
        _safe_tree(backup, home)
        journal_path = backup / "journal.json"
        if not journal_path.is_file():
            raise click.ClickException("Unknown migration transaction")
        journal = json.loads(journal_path.read_text())
        if journal.get("home") != str(home) or journal.get("version") not in (1, 2):
            raise click.ClickException("Migration journal does not match this home")
        expected_paths = {str(p.relative_to(home)) for p in _paths(home, journal["harness"])}
        if {item["path"] for item in journal["paths"]} != expected_paths:
            raise click.ClickException("Migration journal contains unexpected paths")
        if journal["state"] == "rolled_back":
            click.echo("Transaction already rolled back")
            return
        for item in journal["paths"]:
            target = home / item["path"]
            _safe_tree(target, home)
            if journal["state"] == "complete" and _digest_for(journal)(target) != item["after"]:
                raise click.ClickException(f"Changed since migration; refusing overwrite: {target}")
        _restore(home, backup, journal)
        journal["state"] = "rolled_back"
        _write_journal(journal_path, journal)
        click.echo("Migration rolled back")
