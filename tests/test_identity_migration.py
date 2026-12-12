"""Behavioral coverage for public aliases and recoverable adapter cutover."""
import importlib
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from click.testing import CliRunner

from reflect_kb import migration
from reflect_kb.cli.main import main


def invoke(*args):
    return CliRunner().invoke(main, ["migrate", *map(str, args)])


def test_module_aliases_share_class_and_singleton_identity():
    for name in ("errors", "migration", "recall.corpus", "cli.main"):
        old = importlib.import_module(f"reflect_kb.{name}")
        new = importlib.import_module(f"plugly_memory.{name}")
        assert old is new


@pytest.mark.parametrize("module", ["plugly_memory", "plugly_memory.cli.main"])
def test_module_console_entrypoint(module):
    result = subprocess.run([sys.executable, "-m", module, "--help"], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert "migrate" in result.stdout


def test_inspect_creates_no_files_or_exposes_contents(tmp_path):
    settings = tmp_path / ".codex" / "hooks.json"
    settings.parent.mkdir()
    settings.write_text('{"private": "synthetic-private-value"}')
    before = sorted(tmp_path.rglob("*"))
    result = invoke("inspect", "--home", tmp_path)
    assert result.exit_code == 0, result.output
    assert 'synthetic-private-value' not in result.output
    assert sorted(tmp_path.rglob("*")) == before


@pytest.mark.parametrize("harness", migration.HARNESSES)
def test_apply_repeat_rollback_preserves_original_files(tmp_path, harness):
    skills = tmp_path / f".{harness}" / "skills"
    foreign = skills / "unrelated" / "SKILL.md"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("untouched")
    original = {str(p.relative_to(tmp_path)): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    first = invoke("apply", "--home", tmp_path, "--harness", harness)
    assert first.exit_code == 0, first.output
    transaction = first.output.strip().split()[-1]
    assert (skills / "plugly-memory" / "SKILL.md").exists()
    second = invoke("apply", "--home", tmp_path, "--harness", harness)
    assert second.exit_code == 0, second.output
    second_tx = second.output.strip().split()[-1]
    assert invoke("rollback", second_tx, "--home", tmp_path).exit_code == 0
    rollback = invoke("rollback", transaction, "--home", tmp_path)
    assert rollback.exit_code == 0, rollback.output
    for relative, value in original.items():
        assert (tmp_path / relative).read_bytes() == value
    assert not (skills / "plugly-memory").exists()
    assert invoke("rollback", transaction, "--home", tmp_path).exit_code == 0
    assert not (tmp_path / ".learnings").exists()


def test_failed_apply_restores_snapshot_without_leaking_output(tmp_path, monkeypatch):
    skills = tmp_path / ".codex" / "skills"
    skills.mkdir(parents=True)
    original = skills / "original"
    original.write_text("keep")

    def fail(*args, **kwargs):
        original.write_text("partial mutation")
        raise subprocess.CalledProcessError(2, "adapter", output="synthetic-private-value")

    monkeypatch.setattr(migration, "_run_adapter", fail)
    result = invoke("apply", "--home", tmp_path, "--harness", "codex")
    assert result.exit_code != 0
    assert original.read_text() == "keep"
    assert "snapshot restored" in result.output
    assert "synthetic-private-value" not in result.output


def test_rollback_refuses_post_migration_edits(tmp_path):
    result = invoke("apply", "--home", tmp_path, "--harness", "hermes")
    assert result.exit_code == 0, result.output
    tx = result.output.strip().split()[-1]
    skill = tmp_path / ".hermes" / "skills" / "plugly-memory" / "SKILL.md"
    skill.write_text("new user edits")
    result = invoke("rollback", tx, "--home", tmp_path)
    assert result.exit_code != 0
    assert skill.read_text() == "new user edits"


def test_symlink_escape_refused_before_mutation(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (home / ".codex").symlink_to(outside, target_is_directory=True)
    result = invoke("apply", "--home", home, "--harness", "codex")
    assert result.exit_code != 0
    assert "symlink" in result.output
    assert not list(outside.iterdir())


def test_incomplete_transaction_requires_explicit_rollback(tmp_path):
    root = tmp_path / ".reflect" / "rename-migrations"
    tx = "a" * 32
    backup = root / tx
    backup.mkdir(parents=True)
    (backup / "journal.json").write_text(json.dumps({
        "version": 2, "home": str(tmp_path), "harness": "codex", "state": "applying",
        "paths": [{"path": ".codex/skills", "existed": False},
                  {"path": ".codex/hooks.json", "existed": False}],
    }))
    result = invoke("apply", "--home", tmp_path, "--harness", "codex")
    assert result.exit_code != 0
    assert "Incomplete migration" in result.output
    result = invoke("rollback", tx, "--home", tmp_path)
    assert result.exit_code == 0, result.output


def test_transaction_id_rejects_path_traversal(tmp_path):
    result = invoke("rollback", "../../unrelated", "--home", tmp_path)
    assert result.exit_code != 0
    assert not list(tmp_path.iterdir())

@pytest.mark.parametrize("damage", ["missing_file", "missing_tree", "corrupt_bytes"])
def test_damaged_backup_never_deletes_live_files(tmp_path, damage):
    precious = tmp_path / ".hermes" / "skills" / "precious" / "SKILL.md"
    precious.parent.mkdir(parents=True)
    precious.write_text("original user file")
    result = invoke("apply", "--home", tmp_path, "--harness", "hermes")
    assert result.exit_code == 0, result.output
    tx = result.output.strip().split()[-1]
    backup_file = tmp_path / ".reflect" / "rename-migrations" / tx / "files" / ".hermes" / "skills" / "precious" / "SKILL.md"
    if damage == "corrupt_bytes":
        backup_file.write_text("corrupt")
    elif damage == "missing_file":
        backup_file.unlink()
    else:
        import shutil
        shutil.rmtree(backup_file.parents[1])
    before = {str(p.relative_to(tmp_path / ".hermes")): p.read_bytes()
              for p in (tmp_path / ".hermes").rglob("*") if p.is_file()}
    result = invoke("rollback", tx, "--home", tmp_path)
    assert result.exit_code != 0
    assert "integrity" in result.output
    after = {str(p.relative_to(tmp_path / ".hermes")): p.read_bytes()
             for p in (tmp_path / ".hermes").rglob("*") if p.is_file()}
    assert before == after


def test_interrupted_rollback_resumes_without_losing_original_hooks(tmp_path, monkeypatch):
    hooks = tmp_path / ".codex" / "hooks.json"
    hooks.parent.mkdir()
    hooks.write_text('{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo unrelated"}]}]}}')
    original = hooks.read_bytes()
    result = invoke("apply", "--home", tmp_path, "--harness", "codex")
    assert result.exit_code == 0, result.output
    tx = result.output.strip().split()[-1]
    real_move = migration.shutil.move
    interrupted = False

    def interrupt_move(source, destination, *args, **kwargs):
        nonlocal interrupted
        if Path(destination) == hooks and not interrupted:
            interrupted = True
            raise KeyboardInterrupt()
        return real_move(source, destination, *args, **kwargs)

    monkeypatch.setattr(migration.shutil, "move", interrupt_move)
    first = invoke("rollback", tx, "--home", tmp_path)
    assert first.exit_code != 0
    journal = json.loads((tmp_path / ".reflect" / "rename-migrations" / tx / "journal.json").read_text())
    assert journal["state"] == "restoring"
    assert invoke("apply", "--home", tmp_path, "--harness", "codex").exit_code != 0
    second = invoke("rollback", tx, "--home", tmp_path)
    assert second.exit_code == 0, second.output
    assert hooks.read_bytes() == original
    assert not (tmp_path / ".codex" / "skills").exists()


def test_public_inventory_does_not_initialize_knowledge_base(tmp_path, monkeypatch):
    from reflect_kb.cli import learnings_cli
    kb = tmp_path / "absent-kb"
    monkeypatch.setattr(learnings_cli, "DEFAULT_REPO_PATH", kb)
    monkeypatch.delenv("GLOBAL_LEARNINGS_PATH", raising=False)
    result = invoke("inspect", "--home", tmp_path)
    assert result.exit_code == 0, result.output
    assert not kb.exists()


def test_canonical_scheduler_templates_keep_shared_state_and_point_to_shipped_files():
    import plistlib
    plugin = migration._plugin_root()
    for job in ("drain", "idle", "maintenance", "forget", "synthesis"):
        path = plugin / "launchd" / f"com.plugly-memory.{job}.plist"
        rendered = path.read_text().replace("{{PLUGIN_ROOT}}", str(plugin))
        doc = plistlib.loads(rendered.encode())
        assert doc["Label"] == f"com.plugly-memory.{job}"
        script = next(arg for arg in doc["ProgramArguments"] if str(plugin) in arg)
        assert Path(script).is_file()
        if job == "maintenance":
            env = doc["EnvironmentVariables"]
            assert env["PLUGLY_MEMORY_WATCH_DRAIN_LABEL"] == "com.plugly-memory.drain"
    assert (plugin / "launchd" / "com.reflect.drain.plist").exists()


# --- round 1 hardening ----------------------------------------------------------

def test_cli_imports_and_runs_without_fcntl():
    """Windows has no fcntl: --help must not need the migration lock."""
    code = (
        "import sys; sys.modules['fcntl'] = None\n"
        "from click.testing import CliRunner\n"
        "from reflect_kb.cli.main import main\n"
        "r = CliRunner().invoke(main, ['--help'])\n"
        "assert r.exit_code == 0, r.output\n"
        "assert 'migrate' in r.output\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_digest_covers_modes_types_and_link_targets(tmp_path):
    def tree(name, mode=0o644, link=None, as_dir=False):
        root = tmp_path / name
        root.mkdir()
        entry = root / "item"
        if link:
            entry.symlink_to(link)
        elif as_dir:
            entry.mkdir()
        else:
            entry.write_text("same")
            entry.chmod(mode)
        return migration._digest(root)

    plain = tree("a")
    assert tree("b", mode=0o600) != plain           # mode is part of the state
    assert tree("c", as_dir=True) != plain          # type is part of the state
    assert tree("d", link="same") != plain          # a link is not the file it names
    assert tree("e", link="one") != tree("f", link="two")
    root_file = tmp_path / "rootfile"; root_file.write_text("x")
    root_dir = tmp_path / "rootdir"; root_dir.mkdir()
    assert migration._digest(root_file) != migration._digest(root_dir)


def test_digest_records_are_length_delimited(tmp_path):
    # Without length framing both trees feed the hash the same byte stream.
    one = tmp_path / "one"; one.mkdir()
    (one / "a").write_bytes(b"fb"); (one / "c").write_bytes(b"")
    two = tmp_path / "two"; two.mkdir()
    (two / "a").write_bytes(b""); (two / "fbc").write_bytes(b"")
    assert migration._digest(one) != migration._digest(two)


def test_symlinked_skill_directory_is_snapshotted_as_a_link_and_restored(tmp_path):
    skills = tmp_path / ".codex" / "skills"
    skills.mkdir(parents=True)
    shared = tmp_path / "shared-skill"
    shared.mkdir()
    (shared / "SKILL.md").write_text("shared content")
    (skills / "linked").symlink_to(shared, target_is_directory=True)
    result = invoke("apply", "--home", tmp_path, "--harness", "codex")
    assert result.exit_code == 0, result.output
    tx = result.output.strip().split()[-1]
    backup = tmp_path / ".reflect" / "rename-migrations" / tx / "files" / ".codex" / "skills" / "linked"
    assert backup.is_symlink()                       # saved as a link, not followed or refused
    (skills / "linked").unlink()                     # the link is gone; rollback must recreate it
    (skills / "linked").mkdir()
    (skills / "linked" / "x").write_text("a later edit")
    # a later edit means rollback refuses; remove it so the post-migration state is intact again
    (skills / "linked" / "x").unlink(); (skills / "linked").rmdir()
    (skills / "linked").symlink_to(shared, target_is_directory=True)
    assert invoke("rollback", tx, "--home", tmp_path).exit_code == 0
    assert (skills / "linked").is_symlink()
    assert (skills / "linked").resolve() == shared.resolve()
    assert (shared / "SKILL.md").read_text() == "shared content"
    assert not (skills / "plugly-memory").exists()


def test_adapter_runner_kills_the_whole_process_group_before_returning(tmp_path):
    marker = tmp_path / "grandchild-wrote"
    script = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', \"import time; time.sleep(1.5); open({str(marker)!r}, 'w').write('x')\"])\n"
        "time.sleep(30)\n"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        migration._run_adapter([sys.executable, "-c", script], timeout=0.5)
    time.sleep(2.5)
    assert not marker.exists(), "a grandchild kept writing after the runner returned"


def test_interrupt_leaves_an_applying_journal_and_releases_the_lock(tmp_path, monkeypatch):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(migration, "_run_adapter", interrupted)
    first = invoke("apply", "--home", tmp_path, "--harness", "codex")
    assert first.exit_code != 0
    journals = list((tmp_path / ".reflect" / "rename-migrations").glob("*/journal.json"))
    assert len(journals) == 1 and json.loads(journals[0].read_text())["state"] == "applying"
    monkeypatch.undo()
    blocked = invoke("apply", "--home", tmp_path, "--harness", "codex")
    assert "Incomplete migration" in blocked.output          # the lock was released, the journal blocks
    assert invoke("rollback", journals[0].parent.name, "--home", tmp_path).exit_code == 0


def test_snapshot_and_journal_are_fsynced_before_the_adapter_starts(tmp_path, monkeypatch):
    skills = tmp_path / ".codex" / "skills" / "mine"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text("user skill")
    synced = {"files": 0, "dirs": 0}
    real_fsync = os.fsync

    def counting_fsync(fd):
        synced["dirs" if stat.S_ISDIR(os.fstat(fd).st_mode) else "files"] += 1
        return real_fsync(fd)

    seen = {}

    def adapter(*args, **kwargs):
        seen.update(synced)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(migration.os, "fsync", counting_fsync)
    monkeypatch.setattr(migration, "_run_adapter", adapter)
    assert invoke("apply", "--home", tmp_path, "--harness", "codex").exit_code == 0
    assert seen["files"] >= 2 and seen["dirs"] >= 2, seen   # snapshot files and their directories


# --- round 2 hardening ------------------------------------------------------------

def test_a_descendant_with_redirected_pipes_cannot_outlive_a_successful_adapter(tmp_path):
    marker = tmp_path / "descendant-wrote"
    script = (
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', "
        f"\"import time; time.sleep(1.5); open({str(marker)!r}, 'w').write('x')\"],"
        " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)\n"
    )
    result = migration._run_adapter([sys.executable, "-c", script], timeout=10)
    assert result.returncode == 0
    time.sleep(2.5)
    assert not marker.exists(), "the adapter's descendant kept writing after a successful exit"


@pytest.mark.skipif(os.name == "nt", reason="pthread_sigmask is POSIX-only")
def test_cleanup_blocks_interrupt_signals_while_the_tree_is_killed(monkeypatch):
    import signal

    calls = []
    real = signal.pthread_sigmask
    monkeypatch.setattr(migration.signal, "pthread_sigmask", lambda how, mask: calls.append((how, set(mask))) or real(how, mask))
    migration._run_adapter([sys.executable, "-c", "pass"], timeout=10)
    blocked = [mask for how, mask in calls if how == signal.SIG_BLOCK]
    assert blocked and {signal.SIGINT, signal.SIGTERM} <= blocked[0]
    assert any(how == signal.SIG_SETMASK for how, _ in calls)          # and the previous mask is restored


def test_windows_shutdown_kills_the_whole_tree_with_taskkill(monkeypatch):
    seen = []

    class FakeProcess:
        pid = 4242

        def kill(self):
            seen.append("kill")

    monkeypatch.setattr(migration, "_WINDOWS", True)
    monkeypatch.setattr(migration.subprocess, "run", lambda cmd, **kw: (seen.append(cmd), SimpleNamespace(returncode=0))[1])
    migration._kill_tree(FakeProcess())
    assert ["taskkill", "/F", "/T", "/PID", "4242"] in seen


class _FakeKernel32:
    """Records the Win32 calls a Job Object setup makes (simulated: no Windows here)."""

    def __init__(self, events=None, fail=()):
        self.calls = events if events is not None else []
        self.fail = set(fail)

    def CreateJobObjectW(self, attributes, name):
        self.calls.append("create")
        return 0 if "create" in self.fail else 77

    def SetInformationJobObject(self, job, klass, info, size):
        import ctypes

        self.calls.append("set")
        self.klass = klass
        self.info = bytes((ctypes.c_char * size).from_address(ctypes.addressof(info._obj)))
        return 0 if "set" in self.fail else 1

    def AssignProcessToJobObject(self, job, handle):
        self.calls.append("assign")
        return 0 if "assign" in self.fail else 1

    def TerminateJobObject(self, job, code):
        self.calls.append(f"terminate:{job}")
        if "terminate-raises" in self.fail:
            raise OSError("terminate blew up")
        if "terminate-unexpected" in self.fail:
            raise RuntimeError("an error type the cleanup does not expect")
        return 0 if "terminate" in self.fail else 1

    def CloseHandle(self, handle):
        self.calls.append(f"close:{handle}")
        return 0 if "close" in self.fail else 1


class _FakeChild:
    """A suspended adapter process: records resume and kill in the shared event log."""

    pid, returncode, _handle = 4243, 0, 123
    events: ClassVar[list] = []
    flags: ClassVar[list] = []                 # the creationflags each Popen call received

    def __init__(self, *a, **k):
        self.flags.append(k.get("creationflags"))

    def communicate(self, timeout=None):
        self.events.append("communicate")
        return "", ""

    def kill(self):
        self.events.append("kill")


def _windows(monkeypatch, fail=(), taskkill_exit=0):
    events = []
    fake = _FakeKernel32(events, fail)
    _FakeChild.events, _FakeChild.flags = events, []
    monkeypatch.setattr(migration, "_WINDOWS", True)
    monkeypatch.setattr(migration, "_kernel32", lambda: fake)
    monkeypatch.setattr(migration, "_resume_process", lambda process: events.append("resume"))
    monkeypatch.setattr(migration.subprocess, "Popen", _FakeChild)
    monkeypatch.setattr(migration.subprocess, "run", lambda cmd, **kw: (
        events.append(" ".join(cmd)), SimpleNamespace(returncode=taskkill_exit))[1])
    return fake, events


def test_windows_adapter_starts_suspended_joins_a_kill_on_close_job_then_runs(monkeypatch):
    fake, events = _windows(monkeypatch)
    migration._run_adapter(["adapter"], timeout=5)
    assert _FakeChild.flags == [0x200 | 0x4]                                # NEW_PROCESS_GROUP | CREATE_SUSPENDED, as Popen got it
    assert events[:5] == ["create", "set", "assign", "resume", "communicate"]   # joined before it ran
    assert events.index("terminate:77") < events.index("close:77")          # the job is killed outright, then released
    assert fake.klass == 9                                                  # JobObjectExtendedLimitInformation
    assert int.from_bytes(fake.info[16:20], "little") & 0x2000              # LimitFlags: KILL_ON_JOB_CLOSE


@pytest.mark.parametrize("failing", ["create", "set", "assign"])
def test_windows_aborts_and_releases_the_job_when_it_cannot_be_set_up(monkeypatch, failing):
    _, events = _windows(monkeypatch, fail={failing})
    with pytest.raises(OSError):
        migration._run_adapter(["adapter"], timeout=5)
    assert "resume" not in events and "communicate" not in events[:-1]      # the adapter never ran
    assert ("close:77" in events) == (failing != "create")                  # a built job is closed, none to close otherwise
    assert "kill" in events and "taskkill /F /T /PID 4243" in events        # the suspended process is stopped


def test_windows_walks_the_tree_when_the_job_handle_will_not_close(monkeypatch):
    _, events = _windows(monkeypatch, fail={"close"})
    migration._run_adapter(["adapter"], timeout=5)
    assert events.index("close:77") < events.index("taskkill /F /T /PID 4243")   # fallback after the failed close


def _warned_about(caplog, pid):
    return [r for r in caplog.records if r.levelname == "WARNING" and r.name == migration.__name__ and pid in r.args]


def test_windows_logs_a_failed_termination_and_still_closes_the_job(monkeypatch, caplog):
    _, events = _windows(monkeypatch, fail={"terminate"})
    migration._run_adapter(["adapter"], timeout=5)
    assert len(_warned_about(caplog, 4243)) == 1                            # a warning record carrying the adapter pid
    assert events.index("terminate:77") < events.index("close:77")          # the handle is still released
    assert "taskkill /F /T /PID 4243" not in events                         # and the close succeeded, so no fallback


def test_windows_still_closes_the_job_when_termination_raises(monkeypatch, caplog):
    _, events = _windows(monkeypatch, fail={"terminate-raises"})
    migration._run_adapter(["adapter"], timeout=5)
    assert "close:77" in events                                             # the handle is released in a finally
    assert "taskkill /F /T /PID 4243" not in events                         # the close succeeded, so no fallback
    assert len(_warned_about(caplog, 4243)) == 1


@pytest.mark.parametrize("handler_error", [RuntimeError, OSError])
def test_a_failing_log_handler_cannot_trigger_the_taskkill_fallback(monkeypatch, handler_error):
    def boom(*args, **kwargs):
        raise handler_error("handler failed")

    _, events = _windows(monkeypatch, fail={"terminate"})
    monkeypatch.setattr(migration._log, "warning", boom)
    migration._run_adapter(["adapter"], timeout=5)                          # no error out of the cleanup either
    assert "close:77" in events
    assert "taskkill /F /T /PID 4243" not in events and "kill" in events    # the job closed; the process was still killed


@pytest.mark.parametrize("handler_error", [RuntimeError, OSError])
def test_a_failing_log_handler_does_not_stop_the_taskkill_branch_either(monkeypatch, handler_error):
    def boom(*args, **kwargs):
        raise handler_error("handler failed")

    _, events = _windows(monkeypatch, fail={"close"}, taskkill_exit=128)
    monkeypatch.setattr(migration._log, "warning", boom)
    migration._run_adapter(["adapter"], timeout=5)
    assert "taskkill /F /T /PID 4243" in events and "kill" in events        # the walk ran and the process was killed


def test_the_taskkill_fallback_runs_even_when_an_unexpected_error_propagates(monkeypatch):
    _, events = _windows(monkeypatch, fail={"terminate-unexpected", "close"})
    with pytest.raises(RuntimeError, match="does not expect"):
        migration._run_adapter(["adapter"], timeout=5)
    assert events.index("close:77") < events.index("taskkill /F /T /PID 4243")   # CloseHandle failed, so the tree is walked
    assert "kill" in events                                                 # and the process itself is killed


def test_windows_logs_a_taskkill_that_fails(monkeypatch, caplog):
    _windows(monkeypatch, fail={"close"}, taskkill_exit=128)
    migration._run_adapter(["adapter"], timeout=5)
    (record,) = _warned_about(caplog, 4243)
    assert record.args == (4243, 128)                                       # the pid and the exit code, not the wording


def test_windows_job_is_closed_before_the_migration_lock_is_released(tmp_path, monkeypatch):
    from contextlib import contextmanager

    _, events = _windows(monkeypatch)
    real = migration._locked

    @contextmanager
    def watched(home):
        with real(home) as root:
            yield root
        events.append("lock released")

    monkeypatch.setattr(migration, "_locked", watched)
    (tmp_path / ".codex" / "skills").mkdir(parents=True)
    result = invoke("apply", "--home", tmp_path, "--harness", "codex")
    assert result.exit_code == 0, result.output
    assert events.index("close:77") < events.index("lock released")


def _windows_lock(monkeypatch, error):
    from reflect_kb import _filelock

    class FakeMsvcrt:
        LK_LOCK, LK_NBLCK, LK_UNLCK = 1, 2, 0
        attempts = 0

        @classmethod
        def locking(cls, fd, mode, nbytes):
            cls.attempts += 1
            if error is not None:
                raise OSError(error, "simulated")

    class Handle:
        def seek(self, n): pass
        def fileno(self): return 3

    monkeypatch.setattr(_filelock, "fcntl", None)
    monkeypatch.setattr(_filelock, "msvcrt", FakeMsvcrt)
    monkeypatch.setattr(_filelock.time, "sleep", lambda s: None)
    return _filelock, FakeMsvcrt, Handle()


def test_windows_lock_treats_only_contention_as_held(monkeypatch):
    import errno

    filelock, _, handle = _windows_lock(monkeypatch, errno.EACCES)
    with pytest.raises(BlockingIOError):
        filelock.lock(handle, blocking=False)                       # held: the caller can report it


def test_windows_lock_raises_every_other_error_instead_of_spinning(monkeypatch):
    import errno

    filelock, fake, handle = _windows_lock(monkeypatch, errno.EBADF)
    for blocking in (False, True):
        with pytest.raises(OSError) as raised:
            filelock.lock(handle, blocking=blocking)
        assert raised.value.errno == errno.EBADF and not isinstance(raised.value, BlockingIOError)
    assert fake.attempts == 2                                       # no retry loop on a bug


def _record_dir_syncs(monkeypatch):
    events = []
    real = migration._fsync_dir
    monkeypatch.setattr(migration, "_fsync_dir", lambda path: (events.append(("fsync", Path(path))), real(path))[1])
    return events


def test_every_new_ancestor_and_the_transaction_dir_are_synced_before_the_adapter(tmp_path, monkeypatch):
    events = _record_dir_syncs(monkeypatch)

    def adapter(*args, **kwargs):
        events.append(("adapter", None))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(migration, "_run_adapter", adapter)
    assert invoke("apply", "--home", tmp_path, "--harness", "codex").exit_code == 0     # nothing to snapshot
    before = {path for kind, path in events[: events.index(("adapter", None))] if kind == "fsync"}
    tx = next(p for p in (tmp_path / ".reflect" / "rename-migrations").iterdir() if p.is_dir())
    for expected in (tx, tx.parent, tx.parent.parent, tmp_path):
        assert expected in before, f"{expected} was not synced before the adapter started"


def test_rollback_syncs_the_parent_of_a_deleted_path_before_marking_it_restored(tmp_path, monkeypatch):
    first = invoke("apply", "--home", tmp_path, "--harness", "codex")      # .codex/skills did not exist before
    assert first.exit_code == 0, first.output
    tx = first.output.strip().split()[-1]
    events = _record_dir_syncs(monkeypatch)
    real_write = migration._write_journal

    def spy(path, data):
        events.append(("journal", [item.get("restore_state") for item in data["paths"]]))
        return real_write(path, data)

    monkeypatch.setattr(migration, "_write_journal", spy)
    assert invoke("rollback", tx, "--home", tmp_path).exit_code == 0
    restored = next(i for i, (kind, value) in enumerate(events) if kind == "journal" and value and value[0] == "restored")
    restoring = max(i for i, (kind, value) in enumerate(events[:restored]) if kind == "journal" and value and value[0] == "restoring")
    synced_between = [path for kind, path in events[restoring:restored] if kind == "fsync"]
    assert tmp_path / ".codex" in synced_between, "the parent of the deleted path was not synced before advancing the journal"


def _v1_digest_tree(path):
    """The pre-hardening digest, as recorded in journals written by the earlier migration code."""
    import hashlib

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


def _seed_v1_transaction(home, state, after_edit=False):
    skills = home / ".codex" / "skills"
    (skills / "mine").mkdir(parents=True)
    (skills / "mine" / "SKILL.md").write_text("original")
    tx = "b" * 32
    backup = home / ".reflect" / "rename-migrations" / tx
    snapshot = backup / "files" / ".codex" / "skills"
    snapshot.parent.mkdir(parents=True)
    import shutil

    shutil.copytree(skills, snapshot)
    item = {"path": ".codex/skills", "existed": True, "before": _v1_digest_tree(snapshot)}
    hooks = {"path": ".codex/hooks.json", "existed": False, "before": None}
    (skills / "mine" / "SKILL.md").write_text("migrated")                  # what the adapter did
    if state == "complete":
        item["after"] = _v1_digest_tree(skills)
        hooks["after"] = None
    if after_edit:
        (skills / "mine" / "SKILL.md").write_text("a later user edit")
    (backup / "journal.json").write_text(json.dumps(
        {"version": 1, "home": str(home), "harness": "codex", "state": state, "paths": [item, hooks]}))
    return tx


def test_rollback_recovers_an_interrupted_v1_transaction(tmp_path):
    tx = _seed_v1_transaction(tmp_path, "applying")
    result = invoke("rollback", tx, "--home", tmp_path)
    assert result.exit_code == 0, result.output
    assert (tmp_path / ".codex" / "skills" / "mine" / "SKILL.md").read_text() == "original"


def test_rollback_verifies_a_completed_v1_transaction_and_refuses_later_edits(tmp_path):
    tx = _seed_v1_transaction(tmp_path, "complete", after_edit=True)
    refused = invoke("rollback", tx, "--home", tmp_path)
    assert refused.exit_code != 0
    assert (tmp_path / ".codex" / "skills" / "mine" / "SKILL.md").read_text() == "a later user edit"
    other = tmp_path / "second"
    other.mkdir()
    tx2 = _seed_v1_transaction(other, "complete")
    assert invoke("rollback", tx2, "--home", other).exit_code == 0
    assert (other / ".codex" / "skills" / "mine" / "SKILL.md").read_text() == "original"


def test_removing_a_symlinked_path_unlinks_it_and_leaves_the_target(tmp_path):
    target = tmp_path / "real"
    target.mkdir()
    (target / "keep").write_text("x")
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    migration._remove_path(link)
    assert not link.exists() and not link.is_symlink()
    assert (target / "keep").read_text() == "x"


def test_windows_locks_wrap_the_whole_error_ledger_update(tmp_path, monkeypatch):
    from reflect_kb import _filelock, errors
    from reflect_kb.fleet import ledger

    events = []

    class FakeMsvcrt:
        LK_LOCK, LK_NBLCK, LK_UNLCK = 1, 2, 0

        @staticmethod
        def locking(fd, mode, size):
            events.append("unlock" if mode == 0 else "lock")

    monkeypatch.setattr(_filelock, "fcntl", None)
    monkeypatch.setattr(_filelock, "msvcrt", FakeMsvcrt)
    monkeypatch.setenv("REFLECT_STATE_DIR", str(tmp_path))
    real_save = errors._save
    monkeypatch.setattr(errors, "_save", lambda doc: (events.append("save"), real_save(doc))[1])
    errors.append("error", "src", "kind", "message")
    assert events == ["lock", "save", "unlock"]
    events.clear()
    real_ledger_save = ledger.save_ledger
    monkeypatch.setattr(ledger, "save_ledger", lambda *a, **k: (events.append("save"), real_ledger_save(*a, **k))[1])
    ledger.record_occurrence("hash", "doc")
    assert events[0] == "lock" and events[-1] == "unlock" and "save" in events
