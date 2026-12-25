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

from reflect_kb import outbox, outbox_merge, sync_merge

GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(GIT is None or sys.platform == "win32", reason="needs git and sh")

UID = "01JABCDEFGHJKMNPQRSTVWXYZ0"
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


def run(repo: Path, *args: str, check: bool = True) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    done = subprocess.run([GIT, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                           "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, env=env, check=False)
    if check and done.returncode:
        raise AssertionError(f"git {args}: {done.stderr}")
    return done.stdout


class Machines:
    """Machine repos that share one base commit on main, each on its own host branch."""

    def __init__(self, tmp: Path, monkeypatch):
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join(
            [str(Path(__file__).resolve().parents[1] / "src"), str(Path(__file__).resolve().parents[1] / "plugin" / "scripts")]))
        self.tmp = tmp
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

    def write(self, who: str, rel: str, text: str, msg: str = "edit") -> None:
        path = self.repos[who] / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        run(self.repos[who], "add", "-A")
        run(self.repos[who], "commit", "-q", "-m", msg)

    def delete(self, who: str, rel: str) -> None:
        run(self.repos[who], "rm", "-q", rel)
        run(self.repos[who], "commit", "-q", "-m", "remove")

    def pull(self, into: str, source: str) -> outbox_merge.MergeResult:
        run(self.repos[into], "fetch", "-q", str(self.repos[source]), f"+refs/heads/host/{source}:refs/sync/{source}")
        return outbox_merge.merge_ref(self.repos[into], f"refs/sync/{source}")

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


def test_a_note_deleted_on_one_machine_and_edited_on_another_ends_deleted(machines):
    machines.delete("a", "documents/n.md")
    machines.write("b", "documents/n.md", note({"tag": "edited", "updated": "2026-03-01T00:00:00Z"}))
    result = machines.pull("b", "a")
    assert result.ok and result.deleted_wins == 1
    assert "documents/n.md" not in machines.tracked("b")             # fail closed: a hold on one side stands


def test_a_side_that_already_carries_conflict_markers_is_refused_and_leaves_the_repo_untouched(machines):
    machines.write("a", "documents/n.md", "---\nuid: U\n---\n\n<<<<<<< ours\nx\n=======\ny\n>>>>>>> theirs\n")
    before = run(machines.repos["b"], "rev-parse", "HEAD")
    result = machines.pull("b", "a")
    assert not result.ok and result.reason == "markers"
    assert run(machines.repos["b"], "rev-parse", "HEAD") == before
    assert not (machines.repos["b"] / ".git" / "MERGE_HEAD").exists()
    assert not machines.markers_in_head("b")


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
