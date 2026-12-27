"""Merge driver for outbox files (slice 3b): per-key frontmatter merge, body merge, conflicts recorded,
and never a conflict marker. Pure merges first, then real git merges between machine repos."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from reflect_kb import outbound, outbox, outbox_merge, outbox_trust, sync_merge

GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(GIT is None or sys.platform == "win32", reason="needs git and sh")

UID = "01JABCDEFGHJKMNPQRSTVWXYZ0"
POLICY = outbound.Policy(allow_without_gitleaks=True)


def no_scan(text):
    return None

MARKER = ("<<<<<<<", "=======", ">>>>>>>")


def note(fm: dict, body: str = "Line one\nLine two\nLine three\n") -> str:
    head = {"uid": UID, "title": "T", "updated": "2026-01-01T00:00:00Z", **fm}
    return "---\n" + "".join(f"{k}: {json.dumps(v)}\n" for k, v in head.items()) + "---\n\n" + body


def keys(text: str) -> dict:
    lines = text.split("\n")
    end = lines.index("---", 1)
    return yaml.safe_load("\n".join(lines[1:end]))


def no_markers(text: str) -> bool:
    return not any(line.startswith(MARKER) for line in text.split("\n"))


BASE = note({"tag": "a", "owner": "x"})


# ---------------------------------------------------------------- pure merges, one per table row


def test_edits_to_different_keys_both_survive_without_a_conflict():
    ours = note({"tag": "b", "owner": "x", "updated": "2026-02-01T00:00:00Z"})
    theirs = note({"tag": "a", "owner": "y", "updated": "2026-03-01T00:00:00Z"})
    out = sync_merge.merge_note(BASE, ours, theirs, "documents/n.md")
    fm = keys(out.text)
    assert fm["tag"] == "b" and fm["owner"] == "y" and fm["updated"] == "2026-03-01T00:00:00Z"
    assert out.conflicts == [] and no_markers(out.text)


def test_the_same_key_on_both_sides_keeps_the_later_updated_and_records_the_other():
    ours = note({"tag": "ours", "updated": "2026-02-01T00:00:00Z"})
    theirs = note({"tag": "theirs", "updated": "2026-03-01T00:00:00Z"})
    out = sync_merge.merge_note(BASE, ours, theirs, "documents/n.md")
    assert keys(out.text)["tag"] == "theirs"
    assert [(c["kind"], c["key"], c["lost"]) for c in out.conflicts] == [("key", "tag", "ours")]
    assert out.uid == UID


def test_a_merge_is_the_same_whichever_machine_runs_it():
    ours = note({"tag": "ours", "updated": "2026-02-01T00:00:00Z"}, "A\nB\nC\n")
    theirs = note({"tag": "theirs", "updated": "2026-02-01T00:00:00Z"}, "A\nB\nC edited\n")   # a tie on updated
    one = sync_merge.merge_note(BASE, ours, theirs, "documents/n.md")
    two = sync_merge.merge_note(BASE, theirs, ours, "documents/n.md")
    assert one.text == two.text
    assert sorted(json.dumps(c, sort_keys=True) for c in one.conflicts) == sorted(
        json.dumps(c, sort_keys=True) for c in two.conflicts)


def test_body_edits_that_do_not_overlap_merge_with_git_text_rules():
    base = note({}, "one\ntwo\nthree\nfour\nfive\nsix\n")
    ours = note({"updated": "2026-02-01T00:00:00Z"}, "ONE\ntwo\nthree\nfour\nfive\nsix\n")
    theirs = note({"updated": "2026-03-01T00:00:00Z"}, "one\ntwo\nthree\nfour\nfive\nSIX\n")
    out = sync_merge.merge_note(base, ours, theirs, "documents/n.md")
    assert out.text.endswith("ONE\ntwo\nthree\nfour\nfive\nSIX\n") and out.conflicts == []


def test_overlapping_body_edits_keep_the_later_body_and_record_the_other():
    base = note({}, "one\ntwo\nthree\n")
    ours = note({"updated": "2026-02-01T00:00:00Z"}, "one\nOURS\nthree\n")
    theirs = note({"updated": "2026-03-01T00:00:00Z"}, "one\nTHEIRS\nthree\n")
    out = sync_merge.merge_note(base, ours, theirs, "documents/n.md")
    assert "THEIRS" in out.text and "OURS" not in out.text and no_markers(out.text)
    (conflict,) = out.conflicts
    assert conflict["kind"] == "body" and "OURS" in conflict["lost"]


def test_one_machine_retires_while_the_other_edits_the_body():
    base = note({}, "one\ntwo\nthree\nfour\nfive\nsix\n")
    retired = note({"status": "retired", "updated": "2026-02-01T00:00:00Z"}, "one\ntwo\nthree\nfour\nfive\nsix\n")
    edited = note({"updated": "2026-03-01T00:00:00Z"}, "one\ntwo\nthree\nfour\nfive\nSIX\n")
    out = sync_merge.merge_note(base, retired, edited, "documents/n.md")
    assert keys(out.text)["status"] == "retired" and out.text.endswith("SIX\n") and out.conflicts == []


def test_both_machines_retire_the_note_in_the_same_way():
    ours = note({"status": "retired", "updated": "2026-02-01T00:00:00Z"})
    theirs = note({"status": "retired", "updated": "2026-03-01T00:00:00Z"})
    out = sync_merge.merge_note(BASE, ours, theirs, "documents/n.md")
    assert keys(out.text)["status"] == "retired" and out.conflicts == []


def test_a_key_deleted_on_one_side_and_changed_on_the_other_follows_the_later_edit():
    deleted = note({"updated": "2026-02-01T00:00:00Z"})                 # tag and owner gone
    deleted = deleted.replace('tag: "a"\n', "")
    changed = note({"tag": "changed", "updated": "2026-03-01T00:00:00Z"})
    out = sync_merge.merge_note(BASE, deleted, changed, "documents/n.md")
    assert keys(out.text)["tag"] == "changed"
    assert [c["lost"] for c in out.conflicts] == ["<deleted>"]


def test_adjacent_frontmatter_edits_are_a_false_conflict_for_plain_git_but_not_for_the_driver():
    ours = note({"tag": "b", "owner": "x", "updated": "2026-02-01T00:00:00Z"})
    theirs = note({"tag": "a", "owner": "y", "updated": "2026-03-01T00:00:00Z"})
    out = sync_merge.merge_note(BASE, ours, theirs, "documents/n.md")
    assert out.conflicts == [] and out.false_conflict is True


def test_non_adjacent_edits_are_not_counted_as_false_conflicts():
    base = note({"tag": "a", "x1": "1", "x2": "2", "x3": "3", "owner": "x"})
    ours = note({"tag": "b", "x1": "1", "x2": "2", "x3": "3", "owner": "x"})
    theirs = note({"tag": "a", "x1": "1", "x2": "2", "x3": "3", "owner": "y"})
    out = sync_merge.merge_note(base, ours, theirs, "documents/n.md")
    assert out.conflicts == [] and out.false_conflict is False


def test_timestamps_and_plain_scalars_keep_their_type_through_a_merge():
    base = "---\nuid: U1\ncreated: 2026-01-01T00:00:00Z\nupdated: 2026-01-01T00:00:00Z\nn: 3\n---\n\nbody\n"
    ours = base.replace("n: 3", "n: 4")
    theirs = base.replace("body", "body2")
    out = sync_merge.merge_note(base, ours, theirs, "documents/n.md")
    assert "created: 2026-01-01T00:00:00Z" in out.text and "n: 4" in out.text   # unquoted: still a timestamp


@pytest.mark.parametrize("ours,theirs", [
    ("not a note at all\n", note({"tag": "x"})),
    ("---\nkey: [unclosed\n---\n\nbody\n", note({"tag": "x"})),
    (note({"tag": "x"}), ""),
])
def test_text_that_is_not_a_note_still_merges_without_markers_and_symmetrically(ours, theirs):
    one = sync_merge.merge_note(BASE, ours, theirs, "documents/n.md")
    two = sync_merge.merge_note(BASE, theirs, ours, "documents/n.md")
    assert one.text == two.text and no_markers(one.text) and one.conflicts


def test_sidecars_take_one_side_the_same_way_on_every_machine():
    base = "entities:\n- name: A\n"
    ours = base + "- name: B\n"
    theirs = base + "- name: C\n"
    assert sync_merge.merge_sidecar(base, ours, theirs) == sync_merge.merge_sidecar(base, theirs, ours)
    assert sync_merge.merge_sidecar(base, ours, base) == ours


def test_two_conflict_files_merge_to_the_union_of_their_entries():
    one = sync_merge.render_conflicts(UID, [{"kind": "key", "key": "a", "lost": "1"}])
    two = sync_merge.render_conflicts(UID, [{"kind": "key", "key": "b", "lost": "2"}])
    merged = sync_merge.merge_conflicts(None, one, two)
    assert merged == sync_merge.merge_conflicts(None, two, one)
    assert len(yaml.safe_load(merged)["entries"]) == 2
    assert sync_merge.merge_conflicts(None, one, one) == one


# ---------------------------------------------------------------- real git merges between machines


SIGN: dict[str, Path | None] = {"key": None}      # the key the machine repos of a test commit with (see Machines)


def run(repo: Path, *args: str, check: bool = True) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    key = SIGN["key"]
    sign = ("-c", "gpg.format=ssh", "-c", f"user.signingkey={key}", "-c", "commit.gpgsign=true") \
        if key is not None and "commit" in args else ()
    done = subprocess.run([GIT, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                           "-c", "commit.gpgsign=false", *sign, *args], capture_output=True, text=True, env=env, check=False)
    if check and done.returncode:
        raise AssertionError(f"git {args}: {done.stderr}")
    return done.stdout


class Machines:
    """Machine repos that share one base commit on main, each on its own host branch."""

    def __init__(self, tmp: Path, monkeypatch):
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join(
            [str(Path(__file__).resolve().parents[1] / "src"), str(Path(__file__).resolve().parents[1] / "plugin" / "scripts")]))
        self.tmp = tmp
        monkeypatch.setenv("REFLECT_STATE_DIR", str(tmp / "machines-state"))   # one key signs every repo here, so all are trusted
        (tmp / "machines-state").mkdir()
        outbox_trust.ensure_key("0" * 16)
        monkeypatch.setitem(SIGN, "key", outbox.sync_dir() / "signing" / "key")
        origin = tmp / "base"
        origin.mkdir()
        run(origin, "init", "-q", "-b", "main")
        (origin / ".gitignore").write_text(outbox.outbox_ignore_text())
        (origin / "documents").mkdir()
        (origin / "documents" / "n.md").write_text(BASE)
        run(origin, "add", "-A")
        run(origin, "commit", "-q", "-m", "base")
        self.repos = {}
        for name in ("a", "b", "c"):
            repo = tmp / name
            run(tmp, "clone", "-q", str(origin), str(repo))
            run(repo, "switch", "-q", "-c", f"host/{name}")
            outbox_merge.configure_driver(repo)
            self.repos[name] = repo

    def write(self, who: str, rel: str, text: str, msg: str = "edit", force: bool = False) -> None:
        path = self.repos[who] / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        run(self.repos[who], "add", *(["-f"] if force else []), "-A", *([rel] if force else []))
        run(self.repos[who], "commit", "-q", "-m", msg)

    def delete(self, who: str, rel: str) -> None:
        run(self.repos[who], "rm", "-q", rel)
        run(self.repos[who], "commit", "-q", "-m", "remove")

    def pull(self, into: str, source: str, policy=None) -> outbox_merge.MergeResult:
        run(self.repos[into], "fetch", "-q", str(self.repos[source]), f"+refs/heads/host/{source}:refs/sync/{source}")
        return outbox_merge.merge_ref(self.repos[into], f"refs/sync/{source}", policy=policy or POLICY, scan=no_scan)

    def text(self, who: str, rel: str) -> str:
        return (self.repos[who] / rel).read_text()

    def tracked(self, who: str) -> list[str]:
        return run(self.repos[who], "ls-tree", "-r", "--name-only", "HEAD").split()

    def markers_in_head(self, who: str) -> bool:
        return bool(run(self.repos[who], "grep", "-n", "-E", r"^(<{7}|>{7})( |$)", "HEAD", check=False).strip())


@pytest.fixture
def machines(tmp_path, monkeypatch) -> Machines:
    return Machines(tmp_path, monkeypatch)


def test_both_machines_add_different_notes(machines):
    machines.write("a", "documents/from-a.md", note({"uid": "A" * 26, "title": "A"}))
    machines.write("b", "documents/from-b.md", note({"uid": "B" * 26, "title": "B"}))
    result = machines.pull("b", "a")
    assert result.ok and result.conflicts == 0
    assert {"documents/from-a.md", "documents/from-b.md"} <= set(machines.tracked("b"))


def test_the_same_learning_written_twice_stays_two_notes(machines):
    machines.write("a", "documents/same-aaaaaaaa.md", note({"uid": "A" * 26, "title": "Same learning"}, "text\n"))
    machines.write("b", "documents/same-bbbbbbbb.md", note({"uid": "B" * 26, "title": "Same learning"}, "text\n"))
    assert machines.pull("b", "a").ok
    assert {"documents/same-aaaaaaaa.md", "documents/same-bbbbbbbb.md"} <= set(machines.tracked("b"))


def test_a_same_key_conflict_is_resolved_recorded_and_committed_with_the_merge(machines):
    machines.write("a", "documents/n.md", note({"tag": "from-a", "updated": "2026-02-01T00:00:00Z"}))
    machines.write("b", "documents/n.md", note({"tag": "from-b", "updated": "2026-03-01T00:00:00Z"}))
    result = machines.pull("b", "a")
    assert result.ok and result.conflicts == 1 and result.false_conflicts == 0
    assert keys(machines.text("b", "documents/n.md"))["tag"] == "from-b"
    recorded = yaml.safe_load(machines.text("b", f"conflicts/{UID}.yaml"))
    assert recorded["entries"][0]["lost"] == "from-a"
    assert f"conflicts/{UID}.yaml" in machines.tracked("b")
    assert not machines.markers_in_head("b")


def test_machines_that_merge_each_other_end_with_the_same_files(machines):
    machines.write("a", "documents/n.md", note({"tag": "from-a", "updated": "2026-02-01T00:00:00Z"}, "A\nB\nC\n"))
    machines.write("b", "documents/n.md", note({"tag": "from-b", "updated": "2026-03-01T00:00:00Z"}, "A\nB\nC edited\n"))
    assert machines.pull("b", "a").ok and machines.pull("a", "b").ok
    for rel in ("documents/n.md", f"conflicts/{UID}.yaml"):
        assert machines.text("a", rel) == machines.text("b", rel)


def test_conflict_records_from_two_machines_merge_without_a_conflict(machines):
    machines.write("a", "documents/n.md", note({"tag": "a1", "updated": "2026-02-01T00:00:00Z"}))
    machines.write("b", "documents/n.md", note({"tag": "b1", "updated": "2026-03-01T00:00:00Z"}))
    machines.write("c", "documents/n.md", note({"tag": "c1", "updated": "2026-04-01T00:00:00Z"}))
    assert machines.pull("b", "a").ok                                # b records a1 lost
    assert machines.pull("c", "a").ok                                # c records a1 lost too, then more
    assert machines.pull("c", "b").ok                                # the two records meet
    assert not machines.markers_in_head("c")
    lost = {e["lost"] for e in yaml.safe_load(machines.text("c", f"conflicts/{UID}.yaml"))["entries"]}
    assert {"a1", "b1"} <= lost


@pytest.mark.parametrize("deleter,editor", [("a", "b"), ("b", "a")])
def test_a_note_deleted_on_one_machine_and_edited_on_another_keeps_the_edit_and_records_it(machines, deleter, editor):
    machines.delete(deleter, "documents/n.md")
    machines.write(editor, "documents/n.md", note({"tag": "edited", "updated": "2026-03-01T00:00:00Z"}))
    result = machines.pull(deleter, editor)
    assert result.ok and result.kept_edit == 1
    assert keys(machines.text(deleter, "documents/n.md"))["tag"] == "edited"
    recorded = yaml.safe_load(machines.text(deleter, f"conflicts/{UID}.yaml"))
    assert [e["kind"] for e in recorded["entries"]] == ["deleted"]


def test_both_orders_of_delete_against_edit_give_the_same_files(machines):
    machines.delete("a", "documents/n.md")
    machines.write("b", "documents/n.md", note({"tag": "edited", "updated": "2026-03-01T00:00:00Z"}))
    assert machines.pull("a", "b").ok and machines.pull("b", "a").ok
    for rel in ("documents/n.md", f"conflicts/{UID}.yaml"):
        assert machines.text("a", rel) == machines.text("b", rel)


def test_a_note_removed_on_one_machine_and_unchanged_on_the_other_stays_removed(machines):
    machines.delete("a", "documents/n.md")
    machines.write("b", "documents/other.md", note({"uid": "O" * 26}))
    assert machines.pull("b", "a").ok
    assert "documents/n.md" not in machines.tracked("b")


def test_a_note_that_merely_contains_marker_lines_merges_and_never_blocks_later_merges(machines):
    about_git = "---\nuid: UG\ntitle: git\n---\n\nExample:\n<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> branch\n"
    machines.write("a", "documents/git-notes.md", about_git)
    result = machines.pull("b", "a")
    assert result.ok and result.reason is None
    machines.write("a", "documents/n.md", note({"tag": "from-a", "updated": "2026-02-01T00:00:00Z"}))
    machines.write("b", "documents/n.md", note({"tag": "from-b", "updated": "2026-03-01T00:00:00Z"}))
    assert machines.pull("b", "a").ok


def test_a_driver_that_would_write_a_marker_fails_instead(tmp_path, monkeypatch):
    monkeypatch.setattr(sync_merge, "_git_merge_file", lambda b, o, t: ("<<<<<<< ours\nx\n=======\ny\n>>>>>>> theirs\n", False))
    base, ours, theirs = (tmp_path / n for n in ("base", "ours", "theirs"))
    base.write_text(note({}, "one\n"))
    ours.write_text(note({"updated": "2026-02-01T00:00:00Z"}, "two\n"))
    theirs.write_text(note({"updated": "2026-03-01T00:00:00Z"}, "three\n"))
    assert sync_merge.main(["note", str(base), str(ours), str(theirs), "documents/n.md"]) == 1


def test_a_driver_that_fails_aborts_the_merge_cleanly(machines, monkeypatch):
    machines.write("a", "documents/n.md", note({"tag": "from-a", "updated": "2026-02-01T00:00:00Z"}))
    machines.write("b", "documents/n.md", note({"tag": "from-b", "updated": "2026-03-01T00:00:00Z"}))
    run(machines.repos["b"], "config", "merge.reflect-note.driver", "false")
    before = run(machines.repos["b"], "rev-parse", "HEAD")
    result = machines.pull("b", "a")
    assert not result.ok and result.reason == "unresolved"
    assert run(machines.repos["b"], "rev-parse", "HEAD") == before
    assert not (machines.repos["b"] / ".git" / "MERGE_HEAD").exists()
    assert machines.text("b", "documents/n.md") == note({"tag": "from-b", "updated": "2026-03-01T00:00:00Z"})


def test_merging_what_is_already_merged_changes_nothing(machines):
    machines.write("a", "documents/x.md", note({"uid": "X" * 26}))
    assert machines.pull("b", "a").ok
    head = run(machines.repos["b"], "rev-parse", "HEAD")
    again = machines.pull("b", "a")
    assert again.ok and run(machines.repos["b"], "rev-parse", "HEAD") == head


def test_adjacent_frontmatter_edits_merge_cleanly_and_count_as_a_false_conflict(machines):
    machines.write("a", "documents/n.md", note({"tag": "b", "owner": "x", "updated": "2026-02-01T00:00:00Z"}))
    machines.write("b", "documents/n.md", note({"tag": "a", "owner": "y", "updated": "2026-03-01T00:00:00Z"}))
    result = machines.pull("b", "a")
    assert result.ok and result.conflicts == 0 and result.false_conflicts == 1
    fm = keys(machines.text("b", "documents/n.md"))
    assert fm["tag"] == "b" and fm["owner"] == "y"


# ---------------------------------------------------------------- the outbox sets the driver up


def test_init_configures_the_driver_and_lets_git_track_conflict_records(tmp_path, monkeypatch):
    from test_outbox import Box

    box = Box(tmp_path, monkeypatch)
    box.enable()
    box.init()
    repo = box.outbox_dir
    assert "reflect_kb.sync_merge note" in run(repo, "config", "--get", "merge.reflect-note.driver")
    assert "merge=reflect-note" in (repo / ".git" / "info" / "attributes").read_text()
    assert run(repo, "check-ignore", "-q", "conflicts/x.yaml", check=False) == ""
    ignored = subprocess.run([GIT, "-C", str(repo), "check-ignore", "-q", "conflicts/x.yaml"], check=False)
    assert ignored.returncode == 1                                    # not ignored: the record can be committed
    assert subprocess.run([GIT, "-C", str(repo), "check-ignore", "-q", "conflicts/x.md"], check=False).returncode == 0


# ================================================================ round 2


def spool_is_empty(repo: Path) -> bool:
    folder = repo / ".git" / sync_merge.SPOOL_DIR
    return not folder.is_dir() or not list(folder.iterdir())


def clean(repo: Path) -> bool:
    return run(repo, "status", "--porcelain").strip() == "" and not (repo / ".git" / "MERGE_HEAD").exists()


@pytest.mark.parametrize("where", ["collect", "commit"])
def test_a_merge_that_fails_partway_is_aborted_and_the_next_merge_records_the_conflict(machines, monkeypatch, where):
    machines.write("a", "documents/n.md", note({"tag": "A", "updated": "2026-02-01T00:00:00Z"}))
    machines.write("b", "documents/n.md", note({"tag": "B", "updated": "2026-03-01T00:00:00Z"}))
    before = run(machines.repos["b"], "rev-parse", "HEAD")
    with monkeypatch.context() as patch:
        if where == "collect":
            patch.setattr(outbox_merge, "_collect", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        else:
            real = outbox_merge.git

            def failing(repo, *args, **kw):
                if args and args[0] == "commit":
                    raise outbox.OutboxError("git commit failed")
                return real(repo, *args, **kw)

            patch.setattr(outbox_merge, "git", failing)
        failed = machines.pull("b", "a")
    assert not failed.ok and failed.reason == "error"
    assert run(machines.repos["b"], "rev-parse", "HEAD") == before and clean(machines.repos["b"])
    assert spool_is_empty(machines.repos["b"])

    again = machines.pull("b", "a")
    assert again.ok and again.conflicts == 1
    assert yaml.safe_load(machines.text("b", f"conflicts/{UID}.yaml"))["entries"][0]["lost"] == "A"


def test_a_merge_left_in_progress_is_aborted_at_the_next_entry(machines):
    machines.write("a", "documents/n.md", note({"tag": "A", "updated": "2026-02-01T00:00:00Z"}))
    machines.write("b", "documents/n.md", note({"tag": "B", "updated": "2026-03-01T00:00:00Z"}))
    run(machines.repos["b"], "fetch", "-q", str(machines.repos["a"]), "+refs/heads/host/a:refs/sync/a")
    run(machines.repos["b"], "merge", "--no-ff", "--no-commit", "refs/sync/a", check=False)   # a crashed earlier run
    assert (machines.repos["b"] / ".git" / "MERGE_HEAD").exists()
    result = machines.pull("b", "a")
    assert result.ok and result.conflicts == 1                       # the half merge was dropped, not committed


def make_outbox(tmp_path: Path, monkeypatch, name: str) -> Path:
    """An outbox made by the real init, with its own state dir and KB (an independent machine)."""
    monkeypatch.setenv("REFLECT_STATE_DIR", str(tmp_path / f"state-{name}"))
    monkeypatch.setenv("HOME", str(tmp_path / f"home-{name}"))
    (tmp_path / f"home-{name}").mkdir(exist_ok=True)
    kb = tmp_path / f"kb-{name}"
    (kb / "documents").mkdir(parents=True)
    return outbox.init_local(str(tmp_path / f"outbox-{name}"), kb)


def test_independently_initialised_outboxes_share_a_root_and_merge_both_ways(tmp_path, monkeypatch):
    import time

    one = make_outbox(tmp_path, monkeypatch, "one")
    time.sleep(1.1)                                                  # another second: commits made now differ
    two = make_outbox(tmp_path, monkeypatch, "two")
    assert run(one, "rev-list", "--max-parents=0", "HEAD") == run(two, "rev-list", "--max-parents=0", "HEAD")
    folder = tmp_path / "state-one" / "sync"                         # the merges below run as machine two, which trusts one
    one_key = outbox_trust.fingerprint(" ".join((folder / "signing" / "key.pub").read_text().split()[:2]))
    (tmp_path / "state-two" / "sync" / "trust.json").write_text(
        json.dumps({"confirmed": {one_key: (folder / "host-id").read_text().strip()}, "revoked": {}}))
    for repo, name in ((one, "one"), (two, "two")):
        (repo / "documents").mkdir(exist_ok=True)
        (repo / "documents" / f"{name}.md").write_text(note({"uid": name.upper() * 9 + "XX", "title": name}))
        run(repo, "add", "-A")
        monkeypatch.setitem(SIGN, "key", tmp_path / f"state-{name}" / "sync" / "signing" / "key")   # each commits as itself
        run(repo, "commit", "-q", "-m", "note")
    for into, source in ((one, two), (two, one)):
        run(into, "fetch", "-q", str(source), "+HEAD:refs/sync/other")
        result = outbox_merge.merge_ref(into, "refs/sync/other", policy=POLICY, scan=no_scan)
        assert result.ok, result.reason
    for repo in (one, two):
        assert {"documents/one.md", "documents/two.md"} <= set(run(repo, "ls-tree", "-r", "--name-only", "HEAD").split())


def merge_in_with(machines, into: str, name: str, text: str, policy=None):
    machines.write("a", name, text)
    return machines.pull(into, "a", policy=policy)


def test_a_merge_takes_only_notes_and_sidecars_under_documents(machines):
    machines.write("a", "documents/fine.md", note({"uid": "F" * 26}))
    machines.write("a", "hooks/evil.sh", "#!/bin/sh\n", force=True)
    machines.write("a", ".gitattributes", "* merge=nothing\n", force=True)
    machines.write("a", "documents/data.json", "{}", force=True)
    result = machines.pull("b", "a")
    assert result.ok and result.dropped == 3
    tracked = set(machines.tracked("b"))
    assert "documents/fine.md" in tracked
    assert not tracked & {"hooks/evil.sh", ".gitattributes", "documents/data.json"}


def test_a_merge_does_not_take_a_path_this_machines_policy_holds(machines):
    machines.write("a", "documents/open.md", note({"uid": "O" * 26, "title": "open"}))
    machines.write("a", "documents/secret.md", note({"uid": "S" * 26, "project": "secretproj"}))
    result = machines.pull("b", "a", policy=outbound.Policy(frozenset({"secretproj"}), True))
    assert result.ok and result.dropped == 1 and result.dropped_by_reason == {"excluded_project": 1}
    tracked = set(machines.tracked("b"))
    assert "documents/open.md" in tracked and "documents/secret.md" not in tracked
    assert clean(machines.repos["b"])


def test_a_merge_keeps_this_machines_copy_when_the_incoming_edit_is_held(machines):
    machines.write("b", "documents/n.md", note({"tag": "mine", "updated": "2026-02-01T00:00:00Z"}))
    machines.write("a", "documents/n.md", note({"tag": "x", "visibility": "local", "updated": "2026-03-01T00:00:00Z"}))
    result = machines.pull("b", "a")
    assert result.ok and result.dropped_by_reason["visibility_local"] == 1
    assert keys(machines.text("b", "documents/n.md"))["tag"] == "mine"       # restored, not taken


def test_a_merge_never_changes_the_ignore_file(machines):
    before = machines.text("b", ".gitignore")
    machines.write("a", ".gitignore", "*\n", force=True)
    assert machines.pull("b", "a").ok
    assert machines.text("b", ".gitignore") == before


def test_merged_output_is_byte_identical_whichever_side_runs_it_even_with_new_keys():
    base = note({"tag": "a"})
    ours = note({"tag": "a", "zeta": "1", "updated": "2026-02-01T00:00:00Z"})
    theirs = note({"tag": "a", "alpha": "1", "updated": "2026-03-01T00:00:00Z"})
    one = sync_merge.merge_note(base, ours, theirs, "documents/n.md")
    two = sync_merge.merge_note(base, theirs, ours, "documents/n.md")
    assert one.text == two.text


def test_a_value_that_reads_deleted_is_not_a_deleted_key():
    base = note({"tag": "a"})
    ours = note({"tag": "<deleted>", "updated": "2026-02-01T00:00:00Z"})
    theirs = base.replace('tag: "a"\n', "")
    theirs = theirs.replace("2026-01-01", "2026-03-01", 1) if False else theirs
    out = sync_merge.merge_note(base, ours, theirs, "documents/n.md")
    assert [c["kind"] for c in out.conflicts] == ["key"]                 # a real clash, not "equal"


def test_the_driver_fails_when_it_cannot_leave_its_record(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                                          # not a git work tree: nowhere to spool
    base, ours, theirs = (tmp_path / n for n in ("base", "ours", "theirs"))
    base.write_text(BASE)
    ours.write_text(note({"tag": "x", "updated": "2026-02-01T00:00:00Z"}))
    theirs.write_text(note({"tag": "y", "updated": "2026-03-01T00:00:00Z"}))
    assert sync_merge.main(["note", str(base), str(ours), str(theirs), "documents/n.md"]) == 1


def test_the_driver_rejects_input_that_is_not_utf8(tmp_path):
    base, ours, theirs = (tmp_path / n for n in ("base", "ours", "theirs"))
    base.write_text(BASE)
    ours.write_bytes(b"---\nuid: U\n---\n\n\xff\xfe broken\n")
    theirs.write_text(note({"tag": "y"}))
    assert sync_merge.main(["note", str(base), str(ours), str(theirs), "documents/n.md"]) == 1


def test_the_driver_is_reinstalled_when_it_was_changed(tmp_path, monkeypatch):
    from test_outbox import Box

    box = Box(tmp_path, monkeypatch)
    box.enable()
    box.init()
    repo = box.outbox_dir
    run(repo, "config", "merge.reflect-note.driver", "false")
    box.add("A write reinstalls it")
    assert "reflect_kb.sync_merge note" in run(repo, "config", "--get", "merge.reflect-note.driver")


# ================================================================ round 3

SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4P5q6R7s8"


def record_exists(machines, who: str) -> bool:
    return f"conflicts/{UID}.yaml" in machines.tracked(who)


def test_a_record_that_cannot_be_kept_keeps_this_machines_copy_of_the_note(machines):
    machines.write("a", "documents/n.md", note({"tag": SECRET, "updated": "2026-02-01T00:00:00Z"}))
    machines.write("b", "documents/n.md", note({"tag": "from-b", "updated": "2026-03-01T00:00:00Z"}))
    mine = machines.text("b", "documents/n.md")
    result = machines.pull("b", "a")
    assert result.ok and result.dropped >= 1
    assert machines.text("b", "documents/n.md") == mine              # the losing edit is not silently lost
    assert not record_exists(machines, "b") and clean(machines.repos["b"])


def test_a_record_follows_the_project_policy_of_its_note(machines):
    machines.write("a", "documents/n.md", note({"project": "secretproj", "updated": "2026-02-01T00:00:00Z"}))
    machines.write("b", "documents/n.md", note({"project": "open", "updated": "2026-03-01T00:00:00Z"}))
    policy = outbound.Policy(frozenset({"secretproj"}), True)
    result = machines.pull("b", "a", policy=policy)
    assert result.ok and result.dropped >= 1
    assert not record_exists(machines, "b")                          # the excluded value never reaches conflicts/
    assert "secretproj" not in run(machines.repos["b"], "grep", "-l", "secretproj", "HEAD", check=False)


def test_a_note_that_is_dropped_leaves_no_record(machines):
    machines.write("a", "documents/n.md", note({"visibility": "local", "tag": "x", "updated": "2026-03-01T00:00:00Z"}))
    machines.write("b", "documents/n.md", note({"tag": "mine", "updated": "2026-02-01T00:00:00Z"}))
    result = machines.pull("b", "a")
    assert result.ok and result.dropped >= 1 and not record_exists(machines, "b")
    assert keys(machines.text("b", "documents/n.md"))["tag"] == "mine"


def test_a_failed_cleanup_stops_the_merge_and_is_visible_and_the_spool_is_kept(machines):
    machines.write("a", "documents/n.md", note({"tag": "A", "updated": "2026-02-01T00:00:00Z"}))
    machines.write("b", "documents/n.md", note({"tag": "B", "updated": "2026-03-01T00:00:00Z"}))
    repo = machines.repos["b"]
    run(repo, "fetch", "-q", str(machines.repos["a"]), "+refs/heads/host/a:refs/sync/a")
    run(repo, "merge", "--no-ff", "--no-commit", "refs/sync/a", check=False)       # a merge left in progress
    spool = repo / ".git" / sync_merge.SPOOL_DIR
    spool.mkdir(exist_ok=True)
    (spool / "conflict-keep.json").write_text("{}")
    lock = repo / ".git" / "index.lock"
    lock.write_text("")                                                          # git cannot clean up now
    result = machines.pull("b", "a")
    assert not result.ok and result.reason == "cleanup"
    assert (spool / "conflict-keep.json").exists()                                # the evidence stays
    assert outbox_merge.stuck(repo) is True
    lock.unlink()
    again = machines.pull("b", "a")
    assert again.ok and outbox_merge.stuck(repo) is False


def test_a_type_change_with_the_same_text_is_kept():
    base = "---\nuid: U1\ncreated: 2026-01-01\nupdated: 2026-01-01T00:00:00Z\n---\n\nbody\n"
    theirs = base.replace("created: 2026-01-01", 'created: "2026-01-01"')         # a string now, not a date
    ours = base.replace("body", "body2")
    out = sync_merge.merge_note(base, ours, theirs, "documents/n.md")
    assert "created: '2026-01-01'" in out.text and "body2" in out.text           # still a string, not a date


# ================================================================ round 4: act only on what this merge changed


def rec(paths, lost="x", uid=UID):
    return sync_merge.render_conflicts(
        uid, [{"path": p, "kind": "key", "key": "tag", "lost": lost, "side": "s"} for p in paths])


def test_a_refused_record_about_an_unchanged_note_does_not_delete_it(machines):
    machines.write("a", "documents/n.md", note({"tag": "v"}))
    assert machines.pull("b", "a").ok
    machines.write("a", f"conflicts/{UID}.yaml", rec(["documents/n.md"], SECRET), force=True)
    result = machines.pull("b", "a")
    assert result.ok
    assert "documents/n.md" in machines.tracked("b")                 # this machine's note stays
    assert f"conflicts/{UID}.yaml" not in machines.tracked("b")      # and the refused record is just not taken
    assert result.dropped_by_reason.get("record_dropped", 0) == 0


def test_a_record_cannot_name_other_paths_to_remove(machines):
    machines.write("a", "documents/n.md", note({"tag": "v"}))
    machines.write("b", "documents/mine.md", note({"uid": "B" * 26}))
    assert machines.pull("b", "a").ok
    machines.write("a", f"conflicts/{UID}.yaml", rec(["documents/n.md", "documents/mine.md", ".gitignore"], SECRET),
                   force=True)
    before = set(machines.tracked("b"))
    assert machines.pull("b", "a").ok
    assert before <= set(machines.tracked("b"))


def test_a_record_naming_a_path_outside_the_repo_is_only_text(machines):
    machines.write("a", "documents/n.md", note({"tag": "v"}))
    assert machines.pull("b", "a").ok
    machines.write("a", f"conflicts/{UID}.yaml", rec(["documents/n.md", "../../x"], SECRET), force=True)
    machines.write("a", "documents/new.md", note({"uid": "C" * 26}))
    assert machines.pull("b", "a").ok                                # one bad record does not stop the merge
    assert "documents/new.md" in machines.tracked("b") and "documents/n.md" in machines.tracked("b")


def test_a_record_kept_early_goes_when_a_later_record_drops_its_note(machines):
    machines.write("a", "documents/n1.md", note({"uid": "N" * 26, "tag": "v"}))
    machines.write("a", "conflicts/AAAA.yaml", rec(["documents/n1.md"], "fine", uid="AAAA"), force=True)
    machines.write("a", "conflicts/BBBB.yaml", rec(["documents/n1.md"], SECRET, uid="BBBB"), force=True)
    result = machines.pull("b", "a")
    tracked = set(machines.tracked("b"))
    assert result.ok and "documents/n1.md" not in tracked           # the note is dropped with the refused record
    assert not {"conflicts/AAAA.yaml", "conflicts/BBBB.yaml"} & tracked   # and the kept record has no note left
    assert clean(machines.repos["b"])


def test_the_drop_step_refuses_a_path_the_merge_did_not_change(machines):
    machines.write("a", "documents/x.md", note({"uid": "X" * 26}))
    assert machines.pull("b", "a").ok
    assert outbox_merge._drop(machines.repos["b"], "HEAD", "documents/x.md", True, changed={"documents/other.md"}) is False
    assert "documents/x.md" in machines.tracked("b")


# ================================================================ round 5: the other machine's tree is judged before it is used


def raw_commit(m, who, fn):
    r = m.repos[who]
    fn(r)
    run(r, "add", "-A", "-f")
    run(r, "commit", "-q", "-m", "x")


def conflicting_notes(machines):
    machines.write("a", "documents/n.md", note({"tag": "from-a", "updated": "2026-02-01T00:00:00Z"}))
    machines.write("b", "documents/n.md", note({"tag": "from-b", "updated": "2026-03-01T00:00:00Z"}))


def test_a_record_that_is_a_symlink_writes_nowhere_else(machines):
    machines.write("b", "documents/local.md", note({"uid": "L" * 26, "tag": "mine"}))
    before = machines.text("b", "documents/local.md")
    conflicting_notes(machines)

    def link(r):
        (r / "conflicts").mkdir(exist_ok=True)
        (r / f"conflicts/{UID}.yaml").symlink_to("../documents/local.md")

    raw_commit(machines, "a", link)
    result = machines.pull("b", "a")
    assert machines.text("b", "documents/local.md") == before
    assert result.ok
    assert not (machines.repos["b"] / f"conflicts/{UID}.yaml").is_symlink()


def test_a_record_symlink_that_leaves_the_outbox_writes_nowhere(machines, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    conflicting_notes(machines)

    def link(r):
        (r / "conflicts").mkdir(exist_ok=True)
        (r / f"conflicts/{UID}.yaml").symlink_to(outside)

    raw_commit(machines, "a", link)
    machines.pull("b", "a")
    assert outside.read_text() == "keep me"


def test_collect_refuses_to_write_through_a_link(machines, tmp_path):
    repo = machines.repos["b"]
    victim = repo / "documents" / "victim.md"
    victim.write_text("keep me")
    (repo / "conflicts").mkdir(exist_ok=True)
    (repo / "conflicts" / f"{UID}.yaml").symlink_to("../documents/victim.md")
    entry = [{"uid": UID, "path": "documents/n.md", "entry": {"kind": "key", "key": "tag", "lost": "x"}}]
    with pytest.raises(outbox.OutboxError):
        outbox_merge._collect(repo, entry)
    assert victim.read_text() == "keep me"
    (repo / "conflicts" / f"{UID}.yaml").unlink()
    (repo / "conflicts").rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (repo / "conflicts").symlink_to(elsewhere)                       # the folder itself is a link
    with pytest.raises(outbox.OutboxError):
        outbox_merge._collect(repo, entry)
    assert not list(elsewhere.iterdir())


def test_a_carriage_return_in_a_name_is_not_read_as_a_newline(machines):
    machines.write("b", "documents/a\n.md", note({"uid": "L" * 26, "tag": "mine"}))
    raw_commit(machines, "a", lambda r: (r / "documents/a\r.md").write_text(note({"tag": SECRET})))
    result = machines.pull("b", "a")
    assert result.ok
    assert SECRET not in run(machines.repos["b"], "log", "-p", "--first-parent", "-m", check=False)
    assert not [p for p in machines.tracked("b") if "\r" in p]


def test_the_git_runner_does_not_translate_a_carriage_return(machines):
    raw_commit(machines, "a", lambda r: (r / "documents/c\r.md").write_text(note({"uid": "C" * 26})))
    out = outbox.git(machines.repos["a"], "ls-tree", "-r", "-z", "--name-only", "HEAD").stdout
    assert "documents/c\r.md" in out.split("\0")


@pytest.mark.parametrize("name", ["documents/tab\t.md", "documents/bell\x07.md", "documents/del\x7f.md"])
def test_a_path_with_a_control_character_is_not_taken(machines, name):
    raw_commit(machines, "a", lambda r: (r / name).write_text(note({"uid": "C" * 26})))
    result = machines.pull("b", "a")
    assert result.ok and result.dropped_by_reason == {"path": 1}
    assert name not in machines.tracked("b")


def test_a_record_the_other_machine_removed_stays(machines):
    conflicting_notes(machines)
    assert machines.pull("b", "a").conflicts == 1 and machines.pull("a", "b").ok
    raw_commit(machines, "a", lambda r: (r / f"conflicts/{UID}.yaml").unlink())
    machines.pull("b", "a")
    assert record_exists(machines, "b")
    assert yaml.safe_load(machines.text("b", f"conflicts/{UID}.yaml"))["entries"][0]["lost"] == "from-a"


def test_a_record_the_other_machine_replaced_keeps_every_old_entry(machines):
    conflicting_notes(machines)
    assert machines.pull("b", "a").conflicts == 1 and machines.pull("a", "b").ok
    machines.write("a", f"conflicts/{UID}.yaml", rec(["documents/n.md"], "something else"), force=True)
    assert machines.pull("b", "a").ok
    lost = {e["lost"] for e in yaml.safe_load(machines.text("b", f"conflicts/{UID}.yaml"))["entries"]}
    assert {"from-a", "something else"} <= lost                      # records only ever grow


def test_a_record_naming_a_refused_note_and_an_accepted_one_keeps_only_the_accepted_entry(machines):
    machines.write("a", "documents/ok.md", note({"uid": "K" * 26, "tag": "v"}))
    machines.write("a", "documents/bad.md", note({"uid": "X" * 26, "visibility": "local"}), force=True)
    machines.write("a", f"conflicts/{UID}.yaml", rec(["documents/ok.md", "documents/bad.md"], "fine"), force=True)
    result = machines.pull("b", "a")
    assert result.ok and "documents/bad.md" not in machines.tracked("b")
    text = machines.text("b", f"conflicts/{UID}.yaml")
    paths = [e["path"] for e in yaml.safe_load(text)["entries"]]
    assert paths == ["documents/ok.md"] and "bad.md" not in text


def test_a_cleanup_that_raises_still_marks_the_outbox_stuck(machines, monkeypatch):
    conflicting_notes(machines)
    repo = machines.repos["b"]
    run(repo, "fetch", "-q", str(machines.repos["a"]), "+refs/heads/host/a:refs/sync/a")
    run(repo, "merge", "--no-ff", "--no-commit", "refs/sync/a", check=False)       # a merge left in progress
    real = outbox_merge.git

    def timing_out(repo_, *args, **kw):
        if args[:2] == ("merge", "--abort"):
            raise outbox.OutboxError("git merge could not run")                    # what a timeout raises
        return real(repo_, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox_merge, "git", timing_out)
        result = machines.pull("b", "a")
    assert not result.ok and result.reason == "cleanup"
    assert outbox_merge.stuck(repo) is True and (repo / ".git" / "MERGE_HEAD").exists()
    assert machines.pull("b", "a").ok and outbox_merge.stuck(repo) is False


# ================================================================ round 6


def test_a_note_with_a_private_span_is_not_taken_and_the_text_is_not_rewritten(machines):
    machines.write("a", "documents/p.md", note({"uid": "P" * 26, "tag": "x"}, "open\n<private>hidden words</private>\nend\n"))
    result = machines.pull("b", "a")
    assert result.ok and result.dropped_by_reason == {"private_span": 1}
    assert "documents/p.md" not in machines.tracked("b")
    assert "hidden words" not in run(machines.repos["b"], "log", "-p", "--first-parent", "-m", check=False)


def test_a_shared_note_with_a_session_id_is_taken_unchanged(machines):
    shared = outbound.gate(
        _write_tmp_note(machines.tmp, note({"uid": "S" * 26, "session_id": "sess-123", "source_path": "/home/x/p/a.py"})),
        machines.tmp / "kbtmp", policy=POLICY, scan=no_scan, home=Path("/home/x")).text
    machines.write("a", "documents/s.md", shared)
    result = machines.pull("b", "a")
    assert result.ok and result.dropped == 0
    assert machines.text("b", "documents/s.md") == shared            # the gate re-hashes a session id: that alone is not a rewrite


def _write_tmp_note(tmp: Path, text: str) -> Path:
    path = tmp / "kbtmp" / "documents" / "n.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_a_nested_mapping_written_in_another_order_gives_the_same_text_on_both_machines():
    a = note({"meta": {"x": 1, "y": 2}, "updated": "2026-02-01T00:00:00Z"})
    b = note({"meta": {"y": 2, "x": 1}, "updated": "2026-03-01T00:00:00Z"})
    assert sync_merge.merge_note(BASE, a, b, "documents/n.md").text == sync_merge.merge_note(BASE, b, a, "documents/n.md").text


def test_a_losing_edit_is_not_lost_when_the_record_grows_past_the_size_cap(machines):
    big = "z" * (outbound.MAX_NOTE_BYTES * 6 // 10)
    for i, (oa, ob) in enumerate((("A1", "B1"), ("A2", "B2"))):
        ch = "zq"[i]
        machines.write("b", "documents/n.md", note({"tag": ob, "updated": f"2026-02-0{i*2+1}T00:00:00Z"},
                                                   "mine %d " % i + big.replace("z", ch) + "\n"))
        machines.write("a", "documents/n.md", note({"tag": oa, "updated": f"2026-02-0{i*2+2}T00:00:00Z"}, "theirs %d\n" % i))
        mine = machines.text("b", "documents/n.md")
        result = machines.pull("b", "a")
        assert result.ok
        rec = machines.repos["b"] / f"conflicts/{UID}.yaml"
        kept = rec.exists() and ("mine %d " % i) in rec.read_text()
        assert kept or machines.text("b", "documents/n.md") == mine, f"edit {i} is lost"
        machines.pull("a", "b")


def test_a_dropped_record_puts_back_the_notes_it_was_written_for_whatever_the_reason(machines, monkeypatch):
    conflicting_notes(machines)
    mine = machines.text("b", "documents/n.md")
    real = outbound.read_capped

    def unreadable_records(path):
        return (None, "unreadable") if "conflicts" in str(path) else real(path)

    monkeypatch.setattr(outbound, "read_capped", unreadable_records)
    result = machines.pull("b", "a")
    assert result.ok and machines.text("b", "documents/n.md") == mine and not record_exists(machines, "b")


def test_a_record_that_cannot_be_read_back_is_not_treated_as_empty_when_extended(machines, monkeypatch):
    conflicting_notes(machines)
    assert machines.pull("b", "a").conflicts == 1
    kept = machines.text("b", f"conflicts/{UID}.yaml")
    machines.write("a", "documents/n.md", note({"tag": "from-a2", "updated": "2026-04-01T00:00:00Z"}))
    machines.write("b", "documents/n.md", note({"tag": "from-b2", "updated": "2026-05-01T00:00:00Z"}))
    mine = machines.text("b", "documents/n.md")
    real = outbound.read_capped
    calls = []

    def first_read_fails(p):                                          # the read that extends the record: too large
        if str(p).endswith(f"{UID}.yaml") and not calls:
            calls.append(1)
            return None, "too_large"
        return real(p)

    monkeypatch.setattr(outbound, "read_capped", first_read_fails)
    result = machines.pull("b", "a")
    assert result.ok
    assert machines.text("b", f"conflicts/{UID}.yaml") == kept       # the old record is untouched, not rewritten from nothing
    assert machines.text("b", "documents/n.md") == mine              # and the edit it could not record stays put


def test_an_earlier_record_that_cannot_be_read_ends_the_merge_as_an_error(machines, monkeypatch):
    conflicting_notes(machines)
    assert machines.pull("b", "a").conflicts == 1
    machines.write("a", f"conflicts/{UID}.yaml", rec(["documents/n.md"], "more"), force=True)
    before = run(machines.repos["b"], "rev-parse", "HEAD")
    real = outbox_merge.git

    def failing(repo, *args, **kw):
        if args[:1] == ("cat-file",):
            return subprocess.CompletedProcess(args, 128, "", "fatal")      # git could not read the blob
        return real(repo, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox_merge, "git", failing)
        result = machines.pull("b", "a")
    assert not result.ok and result.reason == "error"
    assert run(machines.repos["b"], "rev-parse", "HEAD") == before and clean(machines.repos["b"])


def test_a_record_written_before_a_failed_add_is_removed_by_the_cleanup(machines, monkeypatch):
    conflicting_notes(machines)
    real = outbox_merge.git

    def add_fails(repo, *args, **kw):
        if args[:1] == ("add",) and any(str(a).startswith("conflicts/") for a in args):
            raise outbox.OutboxError("git add failed")
        return real(repo, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox_merge, "git", add_fails)
        result = machines.pull("b", "a")
    assert not result.ok and result.reason == "error"
    assert not (machines.repos["b"] / f"conflicts/{UID}.yaml").exists()     # nothing untracked is left behind
    assert clean(machines.repos["b"])
    again = machines.pull("b", "a")
    assert again.ok and again.conflicts == 1


def test_a_note_the_gate_would_rewrite_is_not_taken_as_it_arrived(machines):
    home = Path.home()
    machines.write("a", "documents/r.md", note({"uid": "R" * 26, "project": "app", "source_path": f"{home}/work/app/x.py"}))
    result = machines.pull("b", "a")
    assert result.ok and result.dropped_by_reason == {"rewritten": 1}
    assert "documents/r.md" not in machines.tracked("b")
