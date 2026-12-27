"""Before the first real remote: authorship through the replacement commit and bounded memory when a long history is judged (#106),
and a rekey that stopped halfway can be finished (#99). Every hub is a local bare repository."""

from __future__ import annotations

import shutil
import sys
import tracemalloc
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_sync_now import fleet, md, plain_git  # noqa: F401  (fleet is a fixture)
from test_sync_reclaim import settled
from test_sync_trust import machine, make, trust

from reflect_kb import outbound, outbox, outbox_hosts, outbox_sync, outbox_trust
from reflect_kb.cli import sync_cli
from reflect_kb.cli.learnings_cli import cli

pytestmark = pytest.mark.skipif(shutil.which("git") is None or sys.platform == "win32", reason="needs git")


# ---------------------------------------------------------------- #106: authorship through the replacement commit


def test_a_note_written_in_commits_that_were_replaced_keeps_its_writer(fleet):
    settled(fleet)
    aid, _ = machine(fleet, "a")
    fleet.add("b", "From b")
    assert fleet.now("b").exit_code == 0                                     # main has a note that a does not have yet
    fleet.add("a", "Wrote on a")
    repo = fleet.outbox_dir("a")
    (repo / "extra.txt").write_text("not a note")                            # a file the gate holds, in an unpushed commit
    plain_git(repo, "add", "-f", "extra.txt")
    plain_git(repo, "commit", "-q", "-m", "held")
    assert fleet.now("a").exit_code == 0
    head = plain_git(repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert len(head) == 3, head                                              # the replacement is a merge of two parents
    assert "extra.txt" not in plain_git(repo, "ls-tree", "-r", "--name-only", "HEAD")
    rel = next(p for p in md(fleet, "a") if "Wrote on a" in (repo / p).read_text())
    fleet.use("a")
    assert outbox_trust.source_hosts(repo, [rel])[rel] == aid                # recall labels it with its writer, not "unknown"
    adds, last = outbox_trust._writers(repo)
    assert rel in adds and rel in last
    other = next(p for p in md(fleet, "a") if "From b" in (repo / p).read_text())
    assert outbox_trust.source_hosts(repo, [other])[other] != aid            # a plain merge still writes nothing


def test_drop_notes_finds_a_note_that_was_written_in_replaced_commits(fleet, monkeypatch):
    settled(fleet, "ab")
    aid, _ = machine(fleet, "a")
    fleet.add("b", "From b")
    assert fleet.now("b").exit_code == 0
    fleet.add("a", "Wrote on a")
    repo = fleet.outbox_dir("a")
    (repo / "extra.txt").write_text("x")
    plain_git(repo, "add", "-f", "extra.txt")
    plain_git(repo, "commit", "-q", "-m", "held")
    for n in "aba":
        assert fleet.now(n).exit_code == 0
    done = fleet.sync("b", "revoke", aid, "--drop-notes", "--anyway")
    assert done.exit_code == 0 and "removed what it added" in done.output
    assert not any("Wrote on a" in (fleet.outbox_dir("b") / p).read_text() for p in md(fleet, "b"))
    assert any("From b" in (fleet.outbox_dir("b") / p).read_text() for p in md(fleet, "b"))


# ---------------------------------------------------------------- #106: bounded memory


def test_judging_a_history_with_a_huge_file_does_not_read_it(fleet):
    make(fleet, "a")
    assert fleet.now("a").exit_code == 0
    repo = fleet.outbox_dir("a")
    for i in range(40):
        (repo / "documents").mkdir(exist_ok=True)
        (repo / "documents" / f"small-{i}.md").write_text(f"---\ntitle: S{i}\n---\n\nbody {i}\n")
        plain_git(repo, "add", "-f", "--", f"documents/small-{i}.md")
        plain_git(repo, "commit", "-q", "-m", f"small {i}")
    (repo / "documents" / "huge.md").write_bytes(b"---\ntitle: huge\n---\n\n" + b"x" * (50 * 1024 * 1024))
    plain_git(repo, "add", "-f", "--", "documents/huge.md")
    plain_git(repo, "commit", "-q", "-m", "huge")
    fleet.use("a")
    policy = outbound.load_stored_policy()
    tracemalloc.start()
    try:
        held = outbox_sync._judge_new_content(repo, plain_git(repo, "rev-parse", "HEAD").strip(), policy, None, [])
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert any(p == "documents/huge.md" for _b, p in held)                   # held, without being read
    assert peak < 24 * 1024 * 1024, peak


def test_the_files_of_a_long_history_are_read_in_batches(fleet, monkeypatch):
    make(fleet, "a")
    assert fleet.now("a").exit_code == 0
    repo = fleet.outbox_dir("a")
    for i in range(12):
        (repo / "documents").mkdir(exist_ok=True)
        (repo / "documents" / f"n-{i}.md").write_text(f"---\ntitle: N{i}\n---\n\n" + "y" * 400_000 + f"{i}\n")
        plain_git(repo, "add", "-f", "--", f"documents/n-{i}.md")
        plain_git(repo, "commit", "-q", "-m", f"n {i}")
    fleet.use("a")
    monkeypatch.setattr(outbox_sync, "JUDGE_BATCH_BYTES", 1_000_000)
    reads = []
    real = outbox.cat_blobs
    sizes_of = outbox.blob_sizes
    monkeypatch.setattr(outbox, "cat_blobs", lambda r, specs: (reads.append(sum(sizes_of(r, list(specs)).values())), real(r, specs))[1])
    outbox_sync._judge_new_content(repo, plain_git(repo, "rev-parse", "HEAD").strip(), outbound.load_stored_policy(), None, [])
    assert len(reads) >= 3 and max(reads) <= 1_000_000 + outbound.MAX_NOTE_BYTES, reads    # bytes per read, whatever the order of the blobs


# ---------------------------------------------------------------- #99: a rekey that stopped can be finished


def rekey(fleet, monkeypatch, name, *args):
    monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
    fleet.use(name)
    return CliRunner().invoke(cli, ["sync", "rekey", *args])


@pytest.mark.parametrize("breaks", ["ensure_key", "public_key"])
def test_a_rekey_that_stopped_halfway_is_finished_with_the_same_ids(fleet, monkeypatch, breaks):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    old_id, old_fp = machine(fleet, "a")
    real = getattr(outbox_hosts, breaks)
    calls = []

    def once(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise outbox.OutboxError("stopped")
        return real(*a, **k)

    monkeypatch.setattr(outbox_hosts, breaks, once)
    first = rekey(fleet, monkeypatch, "a")
    assert first.exit_code == 2
    assert outbox.rekey_pending()
    fleet.use("a")
    with pytest.raises(outbox.OutboxError, match="did not finish"):          # no commit is signed with the new key on the old branch
        outbox.git(fleet.outbox_dir("a"), "commit", "-q", "--allow-empty", "-m", "stray")
    stopped = fleet.now("a")                                                 # the key and id may be new while the branch is old
    assert stopped.exit_code == 2 and "did not finish" in stopped.output
    again = rekey(fleet, monkeypatch, "a")
    assert again.exit_code == 0, again.output
    new_id, new_fp = machine(fleet, "a")
    assert new_id != old_id and new_fp != old_fp
    assert f"reflect sync revoke {old_id}" in again.output and f"new machine id: {new_id}" in again.output     # the id to revoke is the real old one
    assert not outbox.rekey_pending()
    repo = fleet.outbox_dir("a")
    assert plain_git(repo, "symbolic-ref", "HEAD").strip() == f"refs/heads/host/{new_id}"
    assert sorted((fleet.state("a") / "sync").glob("host-id.*")) == [fleet.state("a") / "sync" / f"host-id.{old_id}"]   # one rotation only
    assert len(list((fleet.state("a") / "sync" / "signing").glob("old-*"))) == 1
    assert fleet.now("a").exit_code in (0, 1)                                # and sync works again


def test_a_finished_rekey_is_not_rotated_again_by_a_second_run(fleet, monkeypatch):
    make(fleet, "a")
    assert fleet.now("a").exit_code == 0
    assert rekey(fleet, monkeypatch, "a").exit_code == 0
    new_id, _ = machine(fleet, "a")
    assert rekey(fleet, monkeypatch, "a").exit_code == 0                     # a new rotation, with its own journal
    assert machine(fleet, "a")[0] != new_id


def test_a_trust_decision_that_was_not_published_stops_the_rekey(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 1
    assert trust(fleet, monkeypatch, "b", "a").exit_code == 0                # a confirmation commit that is not pushed
    refused = rekey(fleet, monkeypatch, "b")
    assert refused.exit_code == 2 and "has not been published" in refused.output
    assert not outbox.rekey_pending()
    assert fleet.now("b").exit_code == 0                                     # it goes out with the next sync
    assert rekey(fleet, monkeypatch, "b").exit_code == 0


def test_the_rekey_can_be_forced_when_the_decision_cannot_be_published(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 1
    assert trust(fleet, monkeypatch, "b", "a").exit_code == 0
    assert rekey(fleet, monkeypatch, "b", "--anyway").exit_code == 0


# ---------------------------------------------------------------- the review of #114


def test_a_damaged_trust_list_is_replaced_by_rekey(fleet, monkeypatch):
    settled(fleet)
    (fleet.state("a") / "sync" / "trust.json").write_text("{ damaged")
    done = rekey(fleet, monkeypatch, "a", "--anyway")
    assert done.exit_code == 0, done.output
    old_id = next((fleet.state("a") / "sync").glob("host-id.*")).name.split(".", 1)[1]
    assert (fleet.state("a") / "sync" / f"trust.json.damaged-{old_id}").read_text() == "{ damaged"      # set aside, not lost
    stopped = fleet.now("a")
    assert stopped.exit_code == 1                                           # only because nobody is trusted yet
    assert trust(fleet, monkeypatch, "a", "b").exit_code == 0


def test_a_rerun_does_not_empty_a_list_the_rekey_already_made(fleet, monkeypatch):
    settled(fleet)
    (fleet.state("a") / "sync" / "trust.json").write_text("{ damaged")
    real = outbox_hosts.public_key
    calls = []

    def stop_once(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise outbox.OutboxError("stopped")
        return real(*a, **k)

    monkeypatch.setattr(outbox_hosts, "public_key", stop_once)
    assert rekey(fleet, monkeypatch, "a", "--anyway").exit_code == 2         # after the new list was made
    fleet.use("a")
    data = outbox_trust.load_trust()
    data["confirmed"] = {"SHA256:" + "A" * 43: "0123456789abcdef"}           # something the owner pinned meanwhile
    outbox_trust._save_trust(data)
    assert rekey(fleet, monkeypatch, "a", "--anyway").exit_code == 0
    assert outbox_trust.load_trust()["confirmed"] == data["confirmed"]


def test_a_stop_between_the_two_key_files_is_finished(fleet, monkeypatch):
    settled(fleet)
    real = Path.replace

    def stop(self, target):
        if self.name == "key.pub":
            raise KeyboardInterrupt
        return real(self, target)

    monkeypatch.setattr(Path, "replace", stop)
    fleet.use("a")
    with pytest.raises(KeyboardInterrupt):
        outbox_sync.rekey_machine(fleet.kb("a"))
    monkeypatch.setattr(Path, "replace", real)
    done = rekey(fleet, monkeypatch, "a")
    assert done.exit_code == 0, done.output
    fleet.add("a", "After")
    assert fleet.now("a").exit_code == 0 and len(md(fleet, "a")) == 4


def test_a_note_written_while_a_rekey_is_unfinished_is_shared_afterwards(fleet, monkeypatch):
    settled(fleet)
    real = outbox_hosts.ensure_key

    def stop(*a):
        raise KeyboardInterrupt

    monkeypatch.setattr(outbox_hosts, "ensure_key", stop)
    fleet.use("a")
    with pytest.raises(KeyboardInterrupt):
        outbox_sync.rekey_machine(fleet.kb("a"))
    monkeypatch.setattr(outbox_hosts, "ensure_key", real)
    fleet.add("a", "Meanwhile")
    assert rekey(fleet, monkeypatch, "a").exit_code == 0
    fleet.now("a")
    fleet.add("a", "Next")
    fleet.now("a")
    texts = [(fleet.outbox_dir("a") / p).read_text() for p in md(fleet, "a")]
    assert any("Meanwhile" in t for t in texts) and any("Next" in t for t in texts)
