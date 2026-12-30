"""Outbox: shared copies of notes in a local git repo, committed on every write (slice 3a).

Every test runs on a throwaway KB, state dir and HOME under tmp_path. A fake `git` first on PATH
logs every call, so a test can prove which git commands ran (or that none did).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from reflect_kb import okf
from reflect_kb.cli import learnings_cli
from reflect_kb.cli.learnings_cli import cli
from reflect_kb.fleet import importer as importer_mod

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "plugin" / "scripts"
FIXTURES = Path(__file__).parent / "fixtures" / "fleet"
REAL_GIT = shutil.which("git")
NETWORK_GIT = {"push", "fetch", "pull", "clone", "remote", "ls-remote", "submodule", "fetch-pack"}

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake git and engine are sh scripts")

GIT_SHIM = """#!/bin/sh
echo "$*" >> "$SHIM_LOG"
if [ -s "$SHIM_FAIL_MATCH" ]; then
  case "$*" in *"$(cat "$SHIM_FAIL_MATCH")"*) echo "fatal: simulated failure" >&2; exit 1;; esac
fi
if [ -e "$SHIM_FAIL_ALL" ]; then echo "fatal: simulated failure" >&2; exit 1; fi
if [ -e "$SHIM_SLOW_COMMIT" ]; then
  case " $* " in *" commit "*) sleep 8;; esac
fi
if [ -e "$SHIM_FAIL_COMMIT" ]; then
  case " $* " in *" commit "*) echo "fatal: simulated failure" >&2; exit 1;; esac
fi
exec "$REAL_GIT" "$@"
"""
ENGINE_SHIM = """#!/bin/sh
echo "reflect $*" >> "$SHIM_LOG"
exec "{py}" -c "from reflect_kb.cli.learnings_cli import cli; cli()" "$@"
"""


class Box:
    def __init__(self, tmp_path: Path, monkeypatch):
        self.tmp = tmp_path
        self.kb = tmp_path / "kb"
        self.state = tmp_path / "state"
        self.git_log = tmp_path / "git.log"
        self.fail_flag = tmp_path / "fail-commit"
        self.fail_all_flag = tmp_path / "fail-all"
        self.slow_flag = tmp_path / "slow-commit"
        self.fail_match = tmp_path / "fail-match"
        self.docs = self.kb / "documents"
        self.docs.mkdir(parents=True)
        self.state.mkdir()
        home = tmp_path / "home"
        home.mkdir()
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name, text in (("git", GIT_SHIM), ("reflect", ENGINE_SHIM.format(py=sys.executable))):
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")  # no gitleaks: built-in patterns only
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(REPO / "src"), str(SCRIPTS)]))
        monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(self.kb))
        monkeypatch.setenv("REFLECT_STATE_DIR", str(self.state))
        monkeypatch.setenv("SHIM_LOG", str(self.git_log))
        monkeypatch.setenv("SHIM_FAIL_COMMIT", str(self.fail_flag))
        monkeypatch.setenv("SHIM_FAIL_ALL", str(self.fail_all_flag))
        monkeypatch.setenv("SHIM_SLOW_COMMIT", str(self.slow_flag))
        monkeypatch.setenv("SHIM_FAIL_MATCH", str(self.fail_match))
        monkeypatch.setenv("REAL_GIT", REAL_GIT)
        for name in ("REFLECT_LEARNINGS_DIR", "PLUGLY_MEMORY_LEARNINGS_DIR", "CLAUDE_CONFIG_DIR",
                     "REFLECT_SYNC_ENABLED", "REFLECT_CONFIG", "REFLECT_SYNC_EXCLUDE_PROJECTS"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(learnings_cli, "DEFAULT_REPO_PATH", home / ".learnings")
        monkeypatch.setattr(learnings_cli, "_sync_qmd", lambda: None)
        monkeypatch.chdir(tmp_path)

        class Engine:
            def insert_document(self, content, entities_formatted=None):
                pass

        monkeypatch.setattr(learnings_cli, "_get_graph_engine", lambda: Engine())

    # -- config and cli
    def enable(self) -> None:
        (self.state / "reflect.toml").write_text("[sync]\nenabled = true\nallow_without_gitleaks = true\n")

    def allow_no_scanner(self) -> None:
        (self.state / "reflect.toml").write_text("[sync]\nallow_without_gitleaks = true\n")

    def sync(self, *args: str):
        return CliRunner().invoke(cli, ["sync", *args])

    def init(self, *extra: str):
        result = self.sync("init", "--local", str(self.outbox_dir), *extra)
        assert result.exit_code == 0, result.output
        return result

    @property
    def outbox_dir(self) -> Path:
        return self.state / "sync" / "outbox"

    @property
    def host_id(self) -> str:
        return (self.state / "sync" / "host-id").read_text().strip()

    # -- notes
    def add(self, title: str, body: str = "body", name: str | None = None, **extra) -> Path:
        fm = {"title": title, "category": "patterns", "key_insight": "k", **extra}
        src = self.tmp / (name or f"src-{len(list(self.tmp.glob('src-*.md')))}.md")
        src.write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + body + "\n")
        result = CliRunner().invoke(cli, ["add", str(src), "--force"])
        assert result.exit_code == 0, result.output
        return src

    def notes(self) -> list[Path]:
        return sorted(self.docs.glob("*.md"))

    def note_for(self, title: str) -> Path:
        (found,) = [p for p in self.notes() if okf.parse_note(p.read_text())[0].get("title") == title]
        return found

    # -- git facts
    def git(self, *args: str) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.run([REAL_GIT, "-C", str(self.outbox_dir), *args], capture_output=True, text=True,
                              check=True, env=env).stdout

    def commits(self) -> list[str]:
        return [s for s in self.git("log", "--format=%s", self.branch).splitlines()[::-1] if s != "sync: root"]

    @property
    def branch(self) -> str:
        return f"host/{self.host_id}"

    def tracked(self) -> list[str]:
        """The notes and ignore file shared; the machine's own host file (hosts/) is not a note and is left out."""
        return [p for p in self.git("ls-tree", "-r", "--name-only", self.branch).splitlines() if not p.startswith("hosts/")]

    def shown(self, rel: str) -> str:
        return self.git("show", f"{self.branch}:{rel}")

    def git_calls(self) -> list[str]:
        return self.git_log.read_text().splitlines() if self.git_log.exists() else []

    def tree_digest(self) -> dict[str, str]:
        return {str(p.relative_to(self.kb)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(self.kb.rglob("*")) if p.is_file()}


@pytest.fixture
def box(tmp_path, monkeypatch) -> Box:
    return Box(tmp_path, monkeypatch)


def only_local_git(calls: list[str]) -> None:
    for call in calls:
        assert not (set(call.split()) & NETWORK_GIT), call


# ---------------------------------------------------------------- sync off


def test_sync_off_starts_no_git_on_any_write_path(box, monkeypatch):
    box.add("First note")
    src = box.add("Second note")
    importer_mod.ingest(FIXTURES, ["patterns", "discoveries", "corrections"])
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import note_lifecycle

    note_lifecycle.tombstone(box.note_for("First note"), "retired")
    box.add("Second note", body="edited", uid=okf.parse_note(box.note_for("Second note").read_text())[0]["uid"])
    assert box.sync("status").exit_code == 0
    assert box.sync("commit", str(box.note_for("Second note"))).exit_code == 0
    assert src.exists() and len(box.notes()) > 2
    assert box.git_calls() == []                      # no git, and no engine process either
    assert not (box.state / "sync").exists()          # and no state written for sync


def test_a_project_config_file_cannot_switch_sync_on(box):
    box.allow_no_scanner()
    box.init()                                         # an explicit command may run with sync off
    calls = len(box.git_calls())
    (box.tmp / ".reflect.toml").write_text("[sync]\nenabled = true\n")
    box.add("A note")
    assert len(box.git_calls()) == calls and box.commits() == ["sync: init"]


def test_enabled_but_not_initialised_starts_no_git(box):
    box.enable()
    box.add("A note")
    assert box.git_calls() == []


# ---------------------------------------------------------------- init and the outbox repo


def test_outbox_and_state_folders_are_private_0700(box):
    box.enable()
    box.init()
    for folder in (box.outbox_dir, box.state / "sync"):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700, folder
    assert stat.S_IMODE((box.state / "sync" / "host-id").stat().st_mode) == 0o600


def test_outbox_refuses_to_live_inside_the_kb_and_never_is_the_kb(box):
    box.enable()
    for target in (box.kb, box.kb / "inside", box.docs):
        result = box.sync("init", "--local", str(target))
        assert result.exit_code == 2, target
    assert not (box.kb / "inside").exists() and not (box.kb / ".git").exists()


@pytest.mark.parametrize("url", [
    "https://example.com/kb.git", "ssh://git@example.com/kb.git", "git@example.com:kb.git",
    "file:///tmp/somewhere", "git://example.com/kb.git",
])
def test_init_refuses_any_remote_url_and_starts_no_git(box, url):
    box.enable()
    result = box.sync("init", "--local", url)
    assert result.exit_code == 2
    assert "slice 4" in result.output
    assert box.git_calls() == [] and not (box.state / "sync").exists()


def test_host_id_is_generated_once_and_stays_across_runs(box):
    box.enable()
    box.init()
    first = box.host_id
    assert re.fullmatch(r"[0-9a-f]{16}", first)
    box.init()                                         # a second run
    box.add("A note")
    assert box.host_id == first
    assert box.commits()[0] == "sync: init" and box.branch == f"host/{first}"
    out = subprocess.run([sys.executable, "-c",
                          "from reflect_kb import outbox; print(outbox.host_id())"],
                         capture_output=True, text=True, check=True).stdout.strip()
    assert out == first                                # a new process reads the same id


# ---------------------------------------------------------------- commit on write


def test_allowed_note_is_committed_with_the_shared_text_only(box, tmp_path):
    box.enable()
    box.init()
    home = Path(os.environ["HOME"])
    box.add("Shared note", body="Public part. <private>hidden-words</private> Tail.",
            source_path=str(home / "work" / "app" / "x.py"), session_id="sess-123", project="app")
    local = box.note_for("Shared note")
    rel = f"documents/{local.name}"

    shared = box.shown(rel)
    assert "hidden-words" not in shared and "Public part." in shared
    assert str(home) not in shared and "sess-123" not in shared
    assert "hidden-words" in local.read_text()         # the local note keeps its own text
    assert box.tracked() == [".gitignore", rel]
    assert box.commits() == ["sync: init", f"sync: add {rel}"]
    assert (box.outbox_dir / rel).read_text() == shared


def test_note_and_its_sidecar_go_in_one_commit(box, tmp_path):
    box.enable()
    box.init()
    sidecar = tmp_path / "s.entities.yaml"
    sidecar.write_text(yaml.safe_dump({"entities": [{"name": "Redis", "type": "tool", "description": "cache"}]}))
    src = tmp_path / "n.md"
    src.write_text("---\ntitle: With sidecar\ncategory: patterns\nkey_insight: k\n---\n\nbody\n")
    assert CliRunner().invoke(cli, ["add", str(src), "--force", "--entities", str(sidecar)]).exit_code == 0

    note = box.note_for("With sidecar")
    assert sorted(box.tracked()) == sorted([".gitignore", f"documents/{note.name}", f"documents/{note.stem}.entities.yaml"])
    assert len(box.commits()) == 2


def test_held_note_is_never_in_the_outbox(box):
    box.enable()
    box.init()
    box.add("Keep local", visibility="local")
    box.add("Has a key", body="token ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4P5q6R7s8")

    assert box.tracked() == [".gitignore"]
    assert box.commits() == ["sync: init"]
    assert not list((box.outbox_dir / "documents").glob("*")) if (box.outbox_dir / "documents").exists() else True
    status = json.loads(box.sync("status", "--json").output)
    assert status["held"]["total"] == 2 and status["held"]["by_reason"]["visibility_local"] == 1


def test_a_note_held_after_it_was_shared_is_removed_in_a_commit_and_the_reason_stays_local(box):
    box.enable()
    box.init()
    box.add("Was shared", body="v1")
    note = box.note_for("Was shared")
    uid = okf.parse_note(note.read_text())[0]["uid"]
    rel = f"documents/{note.name}"
    assert rel in box.tracked()

    box.add("Was shared", body="v2", uid=uid, visibility="local")

    assert box.tracked() == [".gitignore"] and not (box.outbox_dir / rel).exists()
    assert box.commits() == ["sync: init", f"sync: add {rel}", f"sync: remove {rel}"]
    messages = box.git("log", "--format=%B", box.branch)
    assert "visibility" not in messages and "local" not in messages
    assert json.loads(box.sync("status", "--json").output)["held"]["by_reason"] == {"visibility_local": 1}


def test_a_tombstone_commits_as_an_ordinary_edit(box, monkeypatch):
    box.enable()
    box.init()
    box.add("Soon retired")
    note = box.note_for("Soon retired")
    rel = f"documents/{note.name}"
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import note_lifecycle

    assert note_lifecycle.tombstone(note, "retired") is True

    assert wait_for(lambda: len(box.commits()) == 3)    # the commit runs in the background, outside the notes lock
    assert box.commits() == ["sync: init", f"sync: add {rel}", f"sync: edit {rel}"]
    assert "status: retired" in box.shown(rel)
    assert only_local_git(box.git_calls()) is None


def test_fleet_import_commits_every_imported_note(box):
    box.enable()
    box.init()
    result = importer_mod.ingest(FIXTURES, ["patterns", "discoveries", "corrections"])
    assert result.imported > 0
    assert len(box.tracked()) == 1 + result.imported
    assert len(box.commits()) == 1 + result.imported   # one commit per write


def test_a_failed_commit_never_blocks_the_write_and_is_retried(box):
    box.enable()
    box.init()
    box.fail_flag.write_text("")
    box.add("Written while git fails")                 # exit 0 is asserted inside add()
    first = box.note_for("Written while git fails")
    assert first.exists()
    assert box.commits() == ["sync: init"]
    assert json.loads(box.sync("status", "--json").output)["pending"] == 1

    box.fail_flag.unlink()
    box.add("Written once git works")

    rels = {f"documents/{first.name}", f"documents/{box.note_for('Written once git works').name}"}
    assert {t for t in box.tracked() if t.endswith(".md")} == rels
    assert len(box.commits()) == 3                     # init plus one commit per note (with its sidecar)
    assert json.loads(box.sync("status", "--json").output)["pending"] == 0


def test_local_note_bytes_are_unchanged_by_every_sync_step(box):
    box.add("Old one", body="Has <private>p</private> text", visibility="local")
    box.add("Old two", body="Has <private>q</private> text")
    before = box.tree_digest()
    box.enable()
    box.init("--commit-existing")
    box.add("New three", body="Has <private>r</private> text")
    box.sync("status")
    after = box.tree_digest()
    assert {k: v for k, v in after.items() if k in before} == before
    assert all(k.startswith("documents/new-three-") for k in set(after) - set(before))   # only the new note's files


def test_commit_existing_reports_counts_only_and_commits_each_allowed_note(box):
    box.add("Secret title one", visibility="local")
    box.add("Shared title two")
    box.add("Shared title three")
    box.enable()
    result = box.init("--commit-existing")
    assert "committed: 2" in result.output and "visibility_local: 1" in result.output
    assert "Secret title" not in result.output and "Shared title" not in result.output
    assert len(box.commits()) == 3
    shown = box.sync("status").output
    assert "Secret title" not in shown and "documents/" not in shown


def test_git_is_only_ever_asked_for_local_work(box):
    box.enable()
    box.init("--commit-existing")
    box.add("One")
    box.add("Two", visibility="local")
    assert box.git_calls() and only_local_git(box.git_calls()) is None


def test_the_git_runner_refuses_network_commands(box):
    from reflect_kb import outbox

    for sub in sorted(NETWORK_GIT):
        with pytest.raises(outbox.OutboxError):
            outbox.git(box.tmp, sub)
    assert box.git_calls() == []


# ================================================================ round 2


def wait_for(condition, timeout: float = 60.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.2)
    return False


def status_json(box: Box) -> dict:
    return json.loads(box.sync("status", "--json").output)


def test_a_removal_whose_commit_failed_is_finished_by_the_retry(box):
    box.enable()
    box.init()
    box.add("Was shared", body="v1")
    note = box.note_for("Was shared")
    uid = okf.parse_note(note.read_text())[0]["uid"]
    rel = f"documents/{note.name}"
    box.fail_flag.write_text("")

    box.add("Was shared", body="v2", uid=uid, visibility="local")   # held now; the removal commit fails
    assert rel in box.tracked() and status_json(box)["pending"] == 1

    box.fail_flag.unlink()
    box.add("Another note")                                          # the next commit retries the queue

    assert rel not in box.tracked()                                  # HEAD no longer has the shared copy
    assert box.git("diff", "--cached", "--name-only").strip() == ""  # and nothing is left staged
    assert box.git("status", "--porcelain").strip() == ""
    assert status_json(box)["pending"] == 0


def test_a_slow_commit_never_holds_the_notes_lock(box, monkeypatch):
    box.enable()
    box.init()
    box.add("Soon retired")
    note = box.note_for("Soon retired")
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import note_lifecycle

    box.slow_flag.write_text("")                                     # every commit now takes 8 s
    with note_lifecycle._kb_write_lock(box.docs):                    # the lock add and retire wait on
        started = time.monotonic()
        assert note_lifecycle.tombstone(note, "retired") is True
        held_for = time.monotonic() - started
    assert held_for < 3                                              # no sync work under the lock
    assert wait_for(lambda: len(box.commits()) == 3)                 # and the edit still lands
    assert "status: retired" in box.shown(f"documents/{note.name}")


@pytest.fixture
def other_kb(box, tmp_path) -> Path:
    other = tmp_path / "kb-b"
    (other / "documents").mkdir(parents=True)
    return other


def test_a_write_in_another_kb_never_touches_the_outbox(box, other_kb):
    box.enable()
    box.init()
    src = box.tmp / "b.md"
    src.write_text("---\ntitle: From the other KB\ncategory: patterns\nkey_insight: k\n---\n\nbody\n")
    result = CliRunner().invoke(cli, ["add", str(src), "--force"], env={"GLOBAL_LEARNINGS_PATH": str(other_kb)})
    assert result.exit_code == 0, result.output
    assert list((other_kb / "documents").glob("*.md"))               # the note was written there
    assert box.commits() == ["sync: init"] and box.tracked() == [".gitignore"]
    assert status_json(box)["pending"] == 0


def test_a_note_held_in_another_kb_does_not_remove_a_copy_shared_from_the_bound_kb(box, other_kb):
    from reflect_kb import outbox

    box.enable()
    box.init()
    box.add("Shared here")
    mine = box.note_for("Shared here")
    clash = other_kb / "documents" / mine.name                       # same KB-relative path, other KB
    clash.write_text("---\ntitle: Shared here\nvisibility: local\n---\n\nbody\n")

    assert outbox.commit_on_write(other_kb, clash) == "other-kb"

    assert f"documents/{mine.name}" in box.tracked()
    assert len(box.commits()) == 2


def test_init_and_commit_existing_refuse_a_kb_the_outbox_is_not_bound_to(box, other_kb):
    box.enable()
    box.init()
    for args in (("--kb", str(other_kb)), ("--kb", str(other_kb), "--commit-existing")):
        result = box.sync("init", "--local", str(box.outbox_dir), *args)
        assert result.exit_code == 2, args
    assert box.commits() == ["sync: init"]


def test_a_stale_git_lock_does_not_queue_every_later_write(box):
    box.enable()
    box.init()
    lock = box.outbox_dir / ".git" / "index.lock"
    lock.write_text("")
    old = time.time() - 600
    os.utime(lock, (old, old))
    assert status_json(box)["stale_lock"] is True

    box.add("Written past a stale lock")

    assert len([t for t in box.tracked() if t.endswith(".md")]) == 1
    report = status_json(box)
    assert report["stale_lock"] is False and report["stale_locks_cleared"] == 1 and report["pending"] == 0


def test_status_reports_notes_changed_outside_the_write_paths_as_stale(box):
    box.add("Written while sync was off")
    box.enable()
    box.init()
    assert status_json(box)["stale"] == 1                            # never gated
    box.init("--commit-existing")
    assert status_json(box)["stale"] == 0

    note = box.note_for("Written while sync was off")
    note.write_text(note.read_text() + "\nedited by migrate-ids or by hand\n")
    assert status_json(box)["stale"] == 1
    box.init("--commit-existing")
    assert status_json(box)["stale"] == 0
    assert "edited by migrate-ids" in box.shown(f"documents/{note.name}")


def test_user_level_git_attributes_cannot_change_the_committed_bytes(box):
    attributes = Path(os.environ["HOME"]) / ".config" / "git" / "attributes"
    attributes.parent.mkdir(parents=True)
    attributes.write_text("*.md ident\n")                            # would rewrite $Id: ...$ on add
    box.enable()
    box.init()
    box.add("Has an id string", body="build $Id: abc123$ here")
    note = box.note_for("Has an id string")
    assert "$Id: abc123$" in box.shown(f"documents/{note.name}")


def test_a_half_written_queue_entry_is_counted_not_skipped(box):
    box.enable()
    box.init()
    pending = box.state / "sync" / "pending"
    pending.mkdir(mode=0o700)
    (pending / "deadbeef").write_text('{"note": "/x')                # a torn write
    box.add("A note")
    report = status_json(box)
    assert report["pending"] == 1 and report["queue_corrupt"] == 1
    assert not [p for p in pending.iterdir() if p.name.endswith(".tmp")]   # no temp file left behind


def test_commit_existing_without_local_reuses_the_recorded_outbox(box):
    box.enable()
    elsewhere = box.tmp / "elsewhere-outbox"
    assert box.sync("init", "--local", str(elsewhere)).exit_code == 0
    box.add("A note")
    result = box.sync("init", "--commit-existing")
    assert result.exit_code == 0, result.output
    assert (elsewhere / "documents").is_dir() and not box.outbox_dir.exists()


def test_commit_existing_exits_nonzero_when_it_could_not_read_the_notes(box):
    box.enable()
    box.init()
    shutil.rmtree(box.docs)
    result = box.sync("init", "--commit-existing")
    assert result.exit_code == 1, result.output
    assert "failed: 1" in result.output


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_commit_existing_counts_an_unreadable_folder_as_a_failure(box):
    box.enable()
    box.init()
    box.add("Readable")
    locked = box.docs / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        result = box.sync("init", "--commit-existing")
    finally:
        locked.chmod(0o755)
    assert result.exit_code == 1 and "failed: 1" in result.output


def test_a_mixed_case_extension_is_committed_like_the_gate_accepts_it(box):
    from reflect_kb import outbox

    box.enable()
    box.init()
    path = box.docs / "Mixed-Case.MD"
    path.write_text("---\ntitle: Mixed\ncreated: 2026-01-01T00:00:00Z\n---\n\nbody\n")
    assert outbox.commit_on_write(box.kb, path) == "committed"
    assert "documents/Mixed-Case.MD" in box.tracked()
    assert status_json(box)["pending"] == 0


# ================================================================ round 3


def within(seconds: float, fn):
    """Run fn in a thread; (finished, result). A hang fails the test instead of the suite."""
    box_: dict = {}
    thread = threading.Thread(target=lambda: box_.setdefault("r", fn()), daemon=True)
    thread.start()
    thread.join(seconds)
    return not thread.is_alive(), box_.get("r")


@pytest.mark.parametrize("key", ['exclude_projects = ["x"]', "enabled = true", "allow_without_gitleaks = true"])
def test_a_project_level_sync_key_makes_every_sync_command_refuse(box, monkeypatch, key):
    from reflect_kb import outbox

    box.enable()
    box.init()
    box.add("Shared before")
    calls = len(box.git_calls())
    folder = box.tmp / "proj"
    folder.mkdir()
    (folder / ".reflect.toml").write_text(f"[sync]\n{key}\n")
    monkeypatch.chdir(folder)
    note = box.note_for("Shared before")
    note.write_text(note.read_text().replace("Shared before", "Shared before, edited", 1))

    assert outbox.commit_on_write(box.kb, note) == "refused"           # no commit, nothing queued
    assert status_json_raw(box)["pending"] == 0
    for args in (("init", "--local", str(box.outbox_dir)), ("init", "--commit-existing"), ("status",)):
        result = box.sync(*args)
        assert result.exit_code == 2, args
        assert "project-level sync settings are not used; put them in the user config" in result.output
    assert len(box.git_calls()) == calls and len(box.commits()) == 2


def status_json_raw(box: Box) -> dict:
    """status --json whatever its exit code (a refusing status still prints the report)."""
    out = box.sync("status", "--json").output
    return json.JSONDecoder().raw_decode(out[out.index("{"):])[0]


def test_sync_check_warns_about_a_project_level_sync_key_and_stays_read_only(box, monkeypatch):
    folder = box.tmp / "proj"
    folder.mkdir()
    (folder / ".reflect.toml").write_text("[sync]\nexclude_projects = []\n")
    monkeypatch.chdir(folder)
    box.allow_no_scanner()
    box.add("A note")
    before = box.tree_digest()
    result = box.sync("check")
    assert result.exit_code == 0, result.output
    assert "project-level sync settings are not used; put them in the user config" in result.output
    assert box.tree_digest() == before and box.git_calls() == []


def test_user_level_exclusions_apply_to_a_retry_from_any_folder(box, monkeypatch):
    (box.state / "reflect.toml").write_text(
        '[sync]\nenabled = true\nallow_without_gitleaks = true\nexclude_projects = ["secretproj"]\n')
    box.init()
    box.fail_all_flag.write_text("")
    box.add("Excluded everywhere", project="secretproj")             # git is down: queued
    box.fail_all_flag.unlink()
    elsewhere = box.tmp / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    box.add("Plain note")                                            # its commit retries the queue
    shared = [t for t in box.tracked() if t.endswith(".md")]
    assert len(shared) == 1 and "plain-note" in shared[0]
    assert status_json(box)["pending"] == 0


def test_a_write_from_a_folder_that_no_longer_exists_still_removes_a_held_note(box, monkeypatch):
    from reflect_kb import outbox

    box.enable()
    box.init()
    box.add("Shared then held")
    note = box.note_for("Shared then held")
    rel = f"documents/{note.name}"
    assert rel in box.tracked()
    gone = box.tmp / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()                                                     # the writer's folder is deleted
    note.write_text(note.read_text().replace("category:", "visibility: local\ncategory:", 1))

    assert outbox.commit_on_write(box.kb, note) == "committed"
    assert rel not in box.tracked()


def test_a_newer_queue_entry_survives_the_commit_of_an_older_one(box):
    from reflect_kb import outbox
    from reflect_kb.plugin_scripts import plugin_module

    box.enable()
    box.init()
    box.add("Queued twice")
    note = box.note_for("Queued twice")
    queue = plugin_module("sync_queue")
    queue.enqueue(note)
    old = queue.stamp_for(note)
    queue.enqueue(note)                                              # a newer write queued it again
    queue.forget(note, old)                                          # the commit of the older version finishes
    assert queue.pending() == [note]
    queue.forget(note, queue.stamp_for(note))
    assert queue.pending() == []

    queue.enqueue(note)
    box.slow_flag.write_text("")
    done: dict = {}
    thread = threading.Thread(target=lambda: done.setdefault("r", outbox.commit_on_write(box.kb, note)), daemon=True)
    note.write_text(note.read_text() + "\nchanged so a commit is needed\n")
    seen = len(box.git_calls())
    thread.start()
    assert wait_for(lambda: any(" commit " in f" {c} " for c in box.git_calls()[seen:]), 30)   # the commit is running
    queue.enqueue(note)                                              # re-queued while it runs
    thread.join(60)
    assert done["r"] == "committed"
    assert queue.pending() == [note]                                 # the newer entry was not deleted


def test_a_pipe_or_oversized_note_cannot_hang_or_flood_status_and_commit_existing(box):
    box.enable()
    box.init()
    box.add("A normal note")
    os.mkfifo(box.docs / "pipe.md")
    os.symlink(box.docs / "pipe.md", box.docs / "link-to-pipe.md")
    (box.docs / "huge.md").write_bytes(b"---\ntitle: huge\n---\n" + b"x" * (2 * 1024 * 1024 + 10))

    finished, result = within(30, lambda: box.sync("status", "--json"))
    assert finished and result.exit_code == 0
    finished, result = within(60, lambda: box.sync("init", "--commit-existing"))
    assert finished, "commit-existing hung on a special file"
    assert "too_large: 1" in result.output and "symlink: 1" in result.output
    assert not [t for t in box.tracked() if "huge" in t or "pipe" in t]


def test_one_bad_entry_does_not_starve_the_queue_behind_it(box):
    box.enable()
    box.init()
    box.fail_all_flag.write_text("")
    box.add("Poison note")                                           # oldest entry
    box.add("Second note")
    box.add("Third note")
    assert status_json(box)["pending"] == 3
    box.fail_all_flag.unlink()
    poison = box.note_for("Poison note")
    box.fail_match.write_text(poison.name)                           # git fails for that one note only

    box.add("Trigger note")                                          # its commit retries the queue

    shared = {t for t in box.tracked() if t.endswith(".md")}
    assert len(shared) == 3 and not any("poison" in t for t in shared)   # trigger, second, third
    assert status_json(box)["pending"] == 1                          # only the bad one is left
    box.fail_match.write_text("")
    box.add("Later note")                                            # the rotated entry is tried again
    assert any("poison" in t for t in box.tracked()) and status_json(box)["pending"] == 0


def test_a_damaged_stored_policy_stops_the_whole_run_and_touches_nothing(box):
    box.enable()
    box.init()
    box.add("Fine note")
    policy = box.state / "sync" / "policy.json"
    data = json.loads(policy.read_text())
    data["exclude_projects"].append("tampered")                      # the hash no longer matches
    policy.write_text(json.dumps(data))
    commits = box.commits()
    box.add("Written under a damaged policy")
    assert box.commits() == commits                                  # nothing committed, nothing removed
    report = status_json(box)
    assert report["pending"] == 0                                    # a damaged policy leaves no queue marker
    assert report["refused"]["reason"] == "config" and report["stale"] == 1   # but it is visible


def test_commit_existing_removes_what_was_deleted_locally_after_a_complete_walk(box):
    box.enable()
    box.init()
    box.add("Stays")
    box.add("Goes away")
    gone = box.note_for("Goes away")
    rel = f"documents/{gone.name}"
    assert rel in box.tracked()
    gone.unlink()
    gone.with_name(gone.stem + ".entities.yaml").unlink(missing_ok=True)
    assert status_json(box)["stale"] == 1

    result = box.sync("init", "--commit-existing")

    assert result.exit_code == 0, result.output
    assert "removed: 1" in result.output
    assert rel not in box.tracked() and any("stays" in t for t in box.tracked())
    assert status_json(box)["stale"] == 0 and status_json(box)["held"]["total"] == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_commit_existing_removes_nothing_after_a_partial_walk(box):
    box.enable()
    box.init()
    box.add("Goes away")
    gone = box.note_for("Goes away")
    rel = f"documents/{gone.name}"
    gone.unlink()
    locked = box.docs / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        result = box.sync("init", "--commit-existing")
    finally:
        locked.chmod(0o755)
    assert result.exit_code == 1 and "removed: 0" in result.output
    assert rel in box.tracked()                                      # the walk was incomplete: nothing removed


# ================================================================ round 4

ENV_REFUSAL = "put sync exclusions in the user config"


def test_an_env_exclusion_of_one_writer_cannot_leak_to_another(box, monkeypatch):
    box.enable()
    box.init()
    box.fail_all_flag.write_text("")
    monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "secretproj")
    box.add("Secret note", project="secretproj")                     # writer X: the commit path refuses
    assert status_json_raw(box)["pending"] == 0                      # and queues nothing
    monkeypatch.delenv("REFLECT_SYNC_EXCLUDE_PROJECTS")
    box.fail_all_flag.unlink()

    box.add("Other note")                                            # writer Y: no env var

    shared = [t for t in box.tracked() if t.endswith(".md")]
    assert len(shared) == 1 and "other-note" in shared[0]            # HEAD never holds the excluded note
    report = status_json(box)
    assert report["refused"]["reason"] == "env" and report["refused"]["count"] == 1   # visible from a clean env
    assert report["stale"] == 1                                      # the note that was not committed


def test_every_sync_command_refuses_while_the_exclusion_env_var_is_set(box, monkeypatch):
    box.enable()
    box.init()
    monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "secretproj")
    for args in (("init", "--local", str(box.outbox_dir)), ("init", "--commit-existing"), ("status",)):
        result = box.sync(*args)
        assert result.exit_code == 2, args
        assert ENV_REFUSAL in result.output
    assert len(box.commits()) == 1


def test_sync_check_still_reads_the_exclusion_env_var_and_warns(box, monkeypatch):
    box.allow_no_scanner()
    box.add("Excluded by env", project="secretproj")
    monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "secretproj")
    result = box.sync("check", "--json")
    assert result.exit_code == 0, result.output
    assert ENV_REFUSAL in result.output
    assert json.loads(result.output[result.output.index("{"):])["notes"]["held_by_reason"] == {"excluded_project": 1}


def test_a_refusal_is_visible_in_status_from_any_folder_and_cleared_by_commit_existing(box, monkeypatch):
    box.enable()
    box.init()
    box.add("Shared before")
    folder = box.tmp / "proj"
    folder.mkdir()
    (folder / ".reflect.toml").write_text("[sync]\nexclude_projects = []\n")
    monkeypatch.chdir(folder)
    box.add("Written while refused")                                 # project-level setting
    monkeypatch.chdir(box.tmp)                                       # another folder, clean
    report = status_json(box)
    assert report["refused"]["reason"] == "project" and report["refused"]["count"] == 1
    assert report["stale"] == 1 and "documents/" not in json.dumps(report)   # counts and a reason class only

    assert box.sync("init", "--commit-existing").exit_code == 0
    assert status_json(box)["refused"] is None


def test_the_writer_is_told_once_that_its_note_was_not_committed(box, monkeypatch):
    box.enable()
    box.init()
    monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "secretproj")
    src = box.tmp / "w.md"
    src.write_text("---\ntitle: Warned\ncategory: patterns\nkey_insight: k\n---\n\nbody\n")
    result = CliRunner().invoke(cli, ["add", str(src), "--force"])
    assert result.exit_code == 0 and result.output.count(ENV_REFUSAL) == 1


def test_fleet_import_warns_once_for_the_whole_run(box, monkeypatch, capsys):
    box.enable()
    box.init()
    monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "secretproj")
    result = importer_mod.ingest(FIXTURES, ["patterns", "discoveries", "corrections"])
    assert result.imported > 1
    assert capsys.readouterr().err.count(ENV_REFUSAL) == 1


def test_commit_existing_clears_the_records_of_deleted_notes_that_were_held(box):
    box.enable()
    box.init()
    box.add("Held and gone", visibility="local")
    note = box.note_for("Held and gone")
    assert status_json(box)["held"]["total"] == 1
    note.unlink()
    note.with_name(note.stem + ".entities.yaml").unlink(missing_ok=True)
    assert status_json(box)["stale"] == 1

    assert box.sync("init", "--commit-existing").exit_code == 0

    report = status_json(box)
    assert report["held"]["total"] == 0 and report["stale"] == 0


def test_a_note_deleted_while_its_commit_runs_is_reconciled_not_forgotten(box, monkeypatch):
    from reflect_kb import outbox

    box.enable()
    box.init()
    box.add("Deleted mid commit")
    note = box.note_for("Deleted mid commit")
    note.write_text(note.read_text() + "\nedited so a commit is needed\n")
    rel = f"documents/{note.name}"
    real_git = outbox.git

    def git_that_loses_the_note(repo, *args, **kw):
        if args and args[0] == "commit":
            note.unlink()                                            # the user deletes it while git commits
        return real_git(repo, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "git", git_that_loses_the_note)
        assert outbox.commit_on_write(box.kb, note) == "committed"

    assert rel in box.tracked()                                      # the edit was committed before the delete
    assert status_json(box)["stale"] == 1                            # and the outbox knows it is behind
    result = box.sync("init", "--commit-existing")
    assert "removed: 1" in result.output and rel not in box.tracked()
    assert status_json(box)["stale"] == 0


# ================================================================ round 5


def config(box: Box, *, exclude: str = "", enabled: bool = True) -> None:
    text = "[sync]\n" + ("enabled = true\n" if enabled else "") + "allow_without_gitleaks = true\n"
    if exclude:
        text += f'exclude_projects = ["{exclude}"]\n'
    (box.state / "reflect.toml").write_text(text)


def shared_notes(box: Box) -> list[str]:
    return [t for t in box.tracked() if t.endswith(".md")]


def test_init_stores_the_resolved_policy_and_a_second_init_keeps_it(box):
    config(box, exclude="secretproj")
    box.init()
    path = box.state / "sync" / "policy.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    stored = json.loads(path.read_text())
    assert stored["exclude_projects"] == ["secretproj"] and stored["allow_without_gitleaks"] is True
    assert re.fullmatch(r"[0-9a-f]{64}", stored["hash"]) and stored["sources"]
    config(box, exclude="other")                                     # the user config changes later
    box.init()                                                       # init does not re-resolve
    assert json.loads(path.read_text()) == stored


def test_a_writer_naming_another_config_file_gets_the_same_decision(box, monkeypatch):
    first = box.tmp / "first.toml"
    first.write_text('[sync]\nenabled = true\nallow_without_gitleaks = true\nexclude_projects = ["secretproj"]\n')
    monkeypatch.setenv("REFLECT_CONFIG", str(first))                 # the config named when sync was set up
    box.init()
    other = box.tmp / "other.toml"
    other.write_text("[sync]\nenabled = true\nallow_without_gitleaks = true\n")   # a writer names another one
    monkeypatch.setenv("REFLECT_CONFIG", str(other))
    box.add("Secret note", project="secretproj")
    box.add("Plain note")
    assert len(shared_notes(box)) == 1 and "plain-note" in shared_notes(box)[0]


def test_a_writer_with_another_home_gets_the_same_decision(box, monkeypatch):
    home = Path(os.environ["HOME"])
    (home / ".reflect").mkdir()
    (home / ".reflect" / "reflect.toml").write_text(
        '[sync]\nallow_without_gitleaks = true\nexclude_projects = ["secretproj"]\n')
    monkeypatch.setenv("REFLECT_SYNC_ENABLED", "1")
    box.init()
    other_home = box.tmp / "home2"
    other_home.mkdir()
    monkeypatch.setenv("HOME", str(other_home))                      # same state dir, another HOME
    box.add("Secret note", project="secretproj")
    box.add("Plain note")
    assert len(shared_notes(box)) == 1 and "plain-note" in shared_notes(box)[0]


def test_status_and_check_warn_when_the_user_config_drifts_from_the_stored_policy(box):
    config(box)
    box.init()
    assert status_json(box)["policy"]["drift"] is False
    config(box, exclude="newproj")
    box.add("New project note", project="newproj")
    assert len(shared_notes(box)) == 1                               # the stored policy decides: no silent change
    report = status_json(box)
    assert report["policy"]["drift"] is True
    assert "run reflect sync policy --refresh" in box.sync("status").output
    assert "run reflect sync policy --refresh" in box.sync("check").output


def test_policy_refresh_stores_the_new_policy_and_removes_newly_excluded_notes(box):
    config(box)
    box.init()
    box.add("New project note", project="newproj")
    box.add("Other note")
    assert len(shared_notes(box)) == 2
    config(box, exclude="newproj")

    result = box.sync("policy", "--refresh")

    assert result.exit_code == 0, result.output
    assert len(shared_notes(box)) == 1 and "other-note" in shared_notes(box)[0]
    report = status_json(box)
    assert report["policy"]["drift"] is False and report["policy"]["exclusions"] == 1
    assert box.commits()[-1].startswith("sync: remove")


def test_policy_refresh_refuses_a_per_folder_setting_and_a_broken_config(box, monkeypatch):
    config(box, exclude="a")
    box.init()
    stored = (box.state / "sync" / "policy.json").read_text()
    monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "x")
    assert box.sync("policy", "--refresh").exit_code == 2
    monkeypatch.delenv("REFLECT_SYNC_EXCLUDE_PROJECTS")
    (box.state / "reflect.toml").write_text('[sync]\nexclude_projects = "not a list"\n')
    assert box.sync("policy", "--refresh").exit_code == 2
    assert (box.state / "sync" / "policy.json").read_text() == stored


def test_a_refused_edit_suspends_the_old_marker_until_a_valid_reconcile(box, monkeypatch):
    box.enable()
    box.init()
    box.add("Queued first")
    note = box.note_for("Queued first")
    rel = f"documents/{note.name}"
    box.fail_all_flag.write_text("")
    note.write_text(note.read_text() + "\nfirst edit\n")
    from reflect_kb import outbox
    assert outbox.commit_on_write(box.kb, note) == "queued"          # git is down: the note is queued
    box.fail_all_flag.unlink()
    monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "x")
    note.write_text(note.read_text() + "\nrefused edit\n")
    assert outbox.commit_on_write(box.kb, note) == "refused"         # the later edit is refused
    monkeypatch.delenv("REFLECT_SYNC_EXCLUDE_PROJECTS")

    box.add("A clean writer")                                        # its commit retries the queue
    assert "refused edit" not in box.shown(rel)                      # the suspended entry was not retried
    report = status_json(box)
    assert report["pending"] == 0 and report["suspended"] == 1

    assert box.sync("init", "--commit-existing").exit_code == 0
    assert "refused edit" in box.shown(rel) and status_json(box)["suspended"] == 0


def test_a_failed_removal_keeps_the_synced_record(box):
    box.enable()
    box.init()
    box.add("Goes away")
    gone = box.note_for("Goes away")
    rel = f"documents/{gone.name}"
    gone.unlink()
    gone.with_name(gone.stem + ".entities.yaml").unlink(missing_ok=True)
    box.fail_match.write_text(gone.name)                             # git fails for that note only
    result = box.sync("init", "--commit-existing")
    assert result.exit_code == 1 and rel in box.tracked()
    assert status_json(box)["stale"] == 1                            # the record stays: the lag is still visible
    box.fail_match.write_text("")
    assert box.sync("init", "--commit-existing").exit_code == 0
    assert rel not in box.tracked() and status_json(box)["stale"] == 0


def test_a_refusal_that_arrives_during_a_reconcile_is_not_cleared(box, monkeypatch):
    from reflect_kb import outbox
    from reflect_kb.plugin_scripts import plugin_module

    box.enable()
    box.init()
    box.add("A note")
    queue = plugin_module("sync_queue")
    queue.record_refusal("env")
    real = outbox._attempt
    calls = []

    def attempt_then_refuse(*args, **kw):
        if not calls:
            calls.append(1)
            queue.record_refusal("project")                          # a new refusal lands mid run
        return real(*args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "_attempt", attempt_then_refuse)
        assert outbox.commit_existing(box.kb)["failed"] == 0
    assert status_json(box)["refused"]["reason"] == "project"        # not cleared
    assert box.sync("init", "--commit-existing").exit_code == 0
    assert status_json(box)["refused"] is None


def test_a_plugin_writer_checks_the_stored_policy_before_it_queues(box, monkeypatch):
    box.enable()
    box.init()
    box.add("Soon retired")
    note = box.note_for("Soon retired")
    (box.state / "sync" / "policy.json").write_text("{}")             # damaged
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import note_lifecycle

    assert note_lifecycle.tombstone(note, "retired") is True
    report = status_json(box)
    assert report["pending"] == 0 and report["refused"]["reason"] == "config"
    assert not [c for c in box.git_calls() if c.startswith("reflect ")]   # no engine process was started


# ================================================================ round 6


def test_a_refresh_between_the_writers_policy_read_and_its_lock_cannot_leak(box, monkeypatch):
    from reflect_kb import outbound, outbox

    config(box)
    box.init()
    monkeypatch.setenv("REFLECT_SYNC_ENABLED", "0")                  # write the note without committing it
    box.add("Secret note", project="secretproj")
    monkeypatch.delenv("REFLECT_SYNC_ENABLED")
    note = box.note_for("Secret note")
    real_locked = outbox._locked
    refreshed = []

    def refresh_before_the_lock(*args, **kw):
        if not refreshed:                                            # the refresh lands just before the writer locks
            refreshed.append(1)
            config(box, exclude="secretproj")
            outbox._store_policy(outbound.load_policy(user_only=True))
        return real_locked(*args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "_locked", refresh_before_the_lock)
        outbox.commit_on_write(box.kb, note)

    assert shared_notes(box) == []                                   # the policy was read after the lock
    assert status_json(box)["policy"]["drift"] is False


def test_a_marker_suspended_during_a_retry_batch_is_not_committed(box, monkeypatch):
    from reflect_kb import outbox
    from reflect_kb.plugin_scripts import plugin_module

    box.enable()
    box.init()
    box.fail_all_flag.write_text("")
    box.add("First queued")
    box.add("Second queued")
    box.fail_all_flag.unlink()
    first, second = box.note_for("First queued"), box.note_for("Second queued")
    queue = plugin_module("sync_queue")
    real = outbox._attempt

    def attempt_then_suspend_the_next(repo, kb, note, *args, **kw):
        result = real(repo, kb, note, *args, **kw)
        if note == first:
            queue.suspend(second)                                    # a refusal lands while the batch runs
        return result

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "_attempt", attempt_then_suspend_the_next)
        box.add("Trigger")

    names = " ".join(shared_notes(box))
    assert "first-queued" in names and "second-queued" not in names
    assert status_json(box)["suspended"] == 1


def test_a_spawned_commit_skips_a_note_suspended_after_it_was_queued(box):
    from reflect_kb.plugin_scripts import plugin_module

    box.enable()
    box.init()
    box.fail_all_flag.write_text("")
    box.add("Refused after queueing")
    box.fail_all_flag.unlink()
    note = box.note_for("Refused after queueing")
    queue = plugin_module("sync_queue")
    assert queue.pending() == [note]
    queue.suspend(note)                                              # the refusal came after notify queued it

    result = box.sync("commit", str(note), "--kb", str(box.kb))

    assert result.output.strip() == "skipped"
    assert shared_notes(box) == []


def test_suspending_a_marker_changes_its_stamp_so_a_commit_cannot_delete_it(box):
    from reflect_kb.plugin_scripts import plugin_module

    box.enable()
    box.init()
    box.add("A note")
    note = box.note_for("A note")
    queue = plugin_module("sync_queue")
    queue.enqueue(note)
    read_before_gating = queue.stamp_for(note)
    queue.suspend(note)                                              # a refusal lands while that commit runs
    assert queue.stamp_for(note) != read_before_gating
    queue.forget(note, read_before_gating)                           # the commit finishes
    assert [e.suspended for e in queue.entries()] == [True]          # the suspended marker survives


def test_the_refusal_hint_names_policy_refresh(box, monkeypatch):
    box.enable()
    box.init()
    monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "x")
    box.add("Refused")
    monkeypatch.delenv("REFLECT_SYNC_EXCLUDE_PROJECTS")
    line = next(ln for ln in box.sync("status").output.splitlines() if ln.startswith("refused:"))
    assert "reflect sync policy --refresh" in line and "init --commit-existing" not in line


def test_refresh_says_when_the_policy_was_stored_but_the_reconcile_failed(box):
    config(box)
    box.init()
    box.add("Keep")
    box.add("New project note", project="newproj")
    config(box, exclude="newproj")
    box.fail_all_flag.write_text("")

    result = box.sync("policy", "--refresh")

    assert result.exit_code == 1
    assert "policy stored, reconcile failed: retry reflect sync policy --refresh" in result.output
    assert "unchanged" not in result.output
    box.fail_all_flag.unlink()
    assert status_json(box)["policy"]["exclusions"] == 1            # the new policy is in force


def test_sync_check_and_sync_policy_do_not_hash_the_whole_kb(box, monkeypatch):
    from reflect_kb import outbox

    config(box)
    box.init()
    box.add("A note")

    def never(*args, **kw):
        raise AssertionError("the full status (which hashes every note) was computed")

    monkeypatch.setattr(outbox, "_stale", never)
    assert box.sync("check").exit_code == 0
    result = box.sync("policy")
    assert result.exit_code == 0 and "stored policy: valid" in result.output


def test_refresh_stores_and_reconciles_under_the_outbox_lock(box, monkeypatch):
    from reflect_kb import outbox

    config(box)
    box.init()
    box.add("A note")
    config(box, exclude="newproj")
    repo = outbox.outbox_repo()
    held_during: dict[str, bool] = {}

    def lock_is_held(step):
        try:
            with outbox._locked(repo, wait_s=0.3):                   # another writer trying to start
                held_during[step] = False
        except outbox.OutboxError:
            held_during[step] = True

    real_store, real_reconcile = outbox._store_policy, outbox._reconcile

    def store(policy):
        lock_is_held("store")
        return real_store(policy)

    def reconcile(*args, **kw):
        lock_is_held("reconcile")
        return real_reconcile(*args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "_store_policy", store)
        patch.setattr(outbox, "_reconcile", reconcile)
        assert box.sync("policy", "--refresh").exit_code == 0
    assert held_during == {"store": True, "reconcile": True}


# ---------------------------------------------------------------- held-back notes: which, why, and how to share them

def test_status_says_how_to_fix_each_hold_reason_and_names_no_note(box):
    box.enable()
    box.init()
    box.add("Kept here", visibility="local")
    box.add("Old provenance", provenance="written by an older import from ~/notes/x.md")
    box.add("Shared")
    out = box.sync("status").output
    assert "held: visibility_local: 1" in out and "held: provenance_unsupported: 1" in out
    assert "fix: visibility: local keeps it here on purpose" in out
    assert "fix: provenance must be a mapping" in out and "reflect sync policy --refresh" in out
    assert "reflect sync status --held lists them" in out
    assert "documents/" not in out                                     # the plain status stays counts only


def test_status_held_lists_the_held_notes_with_reasons_and_fixes(box):
    box.enable()
    box.init()
    box.add("Kept here", visibility="local")
    box.add("Old provenance", provenance="written by an older import from ~/notes/x.md")
    box.add("Shared")
    kept, old = f"documents/{box.note_for('Kept here').name}", f"documents/{box.note_for('Old provenance').name}"
    out = box.sync("status", "--held").output
    assert f"{kept}: visibility_local" in out and f"{old}: provenance_unsupported" in out
    assert f"documents/{box.note_for('Shared').name}" not in out and "held back: 2 notes" in out
    rows = json.loads(box.sync("status", "--held", "--json").output)
    assert {r["path"]: r["reasons"] for r in rows} == {kept: ["visibility_local"], old: ["provenance_unsupported"]}
    assert all(r["fix"] and r["fix"][0] for r in rows)


@pytest.mark.parametrize("reason", [
    "excluded_project", "visibility_local", "visibility_unknown", "provenance_unsupported", "rewrite_unverified",
    "frontmatter_unparseable", "frontmatter_unclosed", "no_frontmatter", "duplicate_key", "yaml_alias", "yaml_unsupported",
    "private_span_unclosed", "frontmatter_broken_by_strip", "symlink", "no_scanner", "secret:gitleaks", "secret:scrub",
    "scan_error:gitleaks",
])
def test_every_hold_reason_of_the_gate_has_its_own_fix(reason):
    from reflect_kb import outbox

    assert not outbox.held_fix(reason).startswith("fix what the reason names")
