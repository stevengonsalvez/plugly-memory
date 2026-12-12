"""Behavioral coverage for public aliases and recoverable adapter cutover."""
import importlib
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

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
