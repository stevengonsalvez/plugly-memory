"""Slice 4b, part four: sync reclaim. Every hub is a local bare repository."""

from __future__ import annotations

import shutil
import sys

import pytest
from click.testing import CliRunner
from test_sync_now import fleet, md, plain_git, signing  # noqa: F401  (fleet is a fixture)
from test_sync_trust import machine, make, tree_with, trust

from reflect_kb import outbox_sync, outbox_trust
from reflect_kb.cli import sync_cli
from reflect_kb.cli.learnings_cli import cli

pytestmark = pytest.mark.skipif(shutil.which("git") is None or sys.platform == "win32", reason="needs git")


def settled(fleet, names="abc"):
    """Machines that trust each other, each with a note, all on the same main; plus x, a machine nobody trusts."""
    make(fleet, *names)
    for n in names:
        fleet.add(n, f"From {n}")
    for _ in range(2):
        for n in names:
            assert fleet.now(n).exit_code == 0
    fleet.make("x")
    fleet.init("x")


def write_main(fleet, who, parent="main", rel="documents/evil.md", text="EVIL\n", ref="refs/heads/main"):
    tree = tree_with(fleet, fleet.hub, parent, rel, text)
    sha = plain_git(fleet.hub, *signing(fleet, who), "commit-tree", "-S", tree, "-p", parent, "-m", "writes").strip()
    plain_git(fleet.hub, "update-ref", ref, sha)
    return sha


def hub_main(fleet) -> str:
    return plain_git(fleet.hub, "rev-parse", "main", check=False).strip()


def reclaim(fleet, monkeypatch, name, typed, tty=True):
    monkeypatch.setattr(sync_cli, "_interactive", lambda: tty)
    fleet.use(name)
    return CliRunner().invoke(cli, ["sync", "reclaim", "--hub", str(fleet.hub)], input=typed + "\n")


def all_accept(fleet, names="abc"):
    before = {n: fleet.digest(n) for n in names}
    for n in names:
        assert fleet.now(n).exit_code == 0, n
        assert fleet.digest(n) == before[n]                                     # nobody's notes changed
        assert "EVIL" not in plain_git(fleet.outbox_dir(n), "grep", "-l", "EVIL", "HEAD", check=False)


def test_an_untrusted_tip_then_reclaim_and_every_machine_accepts_with_its_notes_unchanged(fleet, monkeypatch):
    settled(fleet)
    xid, xfp = machine(fleet, "x")
    good = hub_main(fleet)
    bad = write_main(fleet, "x")
    for n in "abc":
        assert fleet.now(n).exit_code == 1
    done = reclaim(fleet, monkeypatch, "a", xfp)
    assert done.exit_code == 0, done.output
    tip = hub_main(fleet)
    assert tip not in (good, bad) and plain_git(fleet.hub, "rev-parse", f"{tip}^").strip() == bad       # on top, never forced
    assert plain_git(fleet.hub, "rev-parse", f"{tip}^{{tree}}").strip() == plain_git(fleet.hub, "rev-parse", f"{good}^{{tree}}").strip()
    assert f"Sync-Reclaim: {bad} " in plain_git(fleet.hub, "log", "-1", "--format=%B", tip)
    all_accept(fleet)


def test_a_rewritten_main_then_reclaim(fleet, monkeypatch):
    settled(fleet)
    bid, _ = machine(fleet, "b")
    tree = plain_git(fleet.hub, "rev-parse", "main~2^{tree}").strip()
    plain_git(fleet.hub, "update-ref", "refs/heads/main", plain_git(fleet.hub, *signing(fleet, "b"), "commit-tree", "-S", tree, "-m", "again").strip())
    for n in "abc":
        assert fleet.now(n).exit_code == 1
    assert reclaim(fleet, monkeypatch, "a", bid).exit_code == 0
    all_accept(fleet)


def test_a_main_that_is_behind_with_a_sibling_fork_is_solved_by_reclaim(fleet, monkeypatch):
    settled(fleet, "ab")
    aid, _ = machine(fleet, "a")
    write_main(fleet, "a", parent="main~1", rel="documents/fork-only.md", text="fork\n")           # a sibling of main's tip
    for n in "ab":
        assert fleet.now(n).exit_code == 1                                                         # both stop, notes held locally
    assert reclaim(fleet, monkeypatch, "a", aid).exit_code == 0
    all_accept(fleet, "ab")


def test_the_writer_pushing_again_right_before_the_push_stops_once_and_never_loops(fleet, monkeypatch):
    settled(fleet)
    _xid, xfp = machine(fleet, "x")
    bad = write_main(fleet, "x")
    fleet.use("a")
    before = outbox_trust.accepted_main()
    real, pushes = outbox_sync._transfer, []

    def moved(repo, op, hub, *specs):
        if op == "push":
            pushes.append(specs)
            write_main(fleet, "x", rel="documents/evil2.md", text="EVIL2\n")                      # it writes again, just before the push
        return real(repo, op, hub, *specs)

    monkeypatch.setattr(outbox_sync, "_transfer", moved)
    done = reclaim(fleet, monkeypatch, "a", xfp)
    assert done.exit_code == 2 and "main moved while reclaiming" in done.output and len(pushes) == 1
    assert "evil2" in plain_git(fleet.hub, "ls-tree", "-r", "--name-only", "main")                # the hub was not overwritten
    assert plain_git(fleet.hub, "rev-parse", "main~1").strip() == bad
    fleet.use("a")
    assert outbox_trust.accepted_main() == before                                                  # nothing was accepted or changed


def test_the_writer_pushing_again_before_the_commit_is_sent_stops_before_any_push(fleet, monkeypatch):
    settled(fleet)
    _xid, xfp = machine(fleet, "x")
    write_main(fleet, "x")
    real, pushes = outbox_trust.own_commit_signed, []

    def then_moved(*a, **k):
        done = real(*a, **k)
        write_main(fleet, "x", rel="documents/evil2.md", text="EVIL2\n")
        return done

    monkeypatch.setattr(outbox_trust, "own_commit_signed", then_moved)
    real_transfer = outbox_sync._transfer
    monkeypatch.setattr(outbox_sync, "_transfer", lambda repo, op, *r: (pushes.append(op) if op == "push" else None, real_transfer(repo, op, *r))[1])
    done = reclaim(fleet, monkeypatch, "a", xfp)
    assert done.exit_code == 2 and "main moved while reclaiming" in done.output and pushes == []


def test_a_machine_whose_key_is_not_part_of_main_may_not_reclaim(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 1
    assert trust(fleet, monkeypatch, "b", "a").exit_code == 0
    assert fleet.now("b").exit_code == 0                                                           # b took main; its key is not part of it
    fleet.make("x")
    fleet.init("x")
    _xid, xfp = machine(fleet, "x")
    bad = write_main(fleet, "x")
    done = reclaim(fleet, monkeypatch, "b", xfp)
    assert done.exit_code == 2 and "part of main" in done.output and hub_main(fleet) == bad


def test_reclaim_needs_a_terminal_the_right_writer_and_a_main_that_is_not_trusted(fleet, monkeypatch):
    settled(fleet)
    xid, xfp = machine(fleet, "x")
    assert "nothing to reclaim" in reclaim(fleet, monkeypatch, "a", xfp).output                    # main is fine
    bad = write_main(fleet, "x")
    assert reclaim(fleet, monkeypatch, "a", xfp, tty=False).exit_code == 2
    wrong = reclaim(fleet, monkeypatch, "a", "SHA256:" + "A" * 43)
    assert wrong.exit_code == 2 and "not the writer" in wrong.output and hub_main(fleet) == bad


def test_a_reclaim_that_carries_more_than_a_main_this_machine_had_is_not_accepted(fleet, monkeypatch):
    settled(fleet)
    tree = plain_git(fleet.hub, "rev-parse", "main~2^{tree}").strip()
    fork = plain_git(fleet.hub, *signing(fleet, "b"), "commit-tree", "-S", tree, "-m", "again").strip()      # a rewrite: unrelated history
    extra = tree_with(fleet, fleet.hub, fork, "documents/extra.md", "SMUGGLED\n")                            # a tree nobody had
    sha = plain_git(fleet.hub, *signing(fleet, "a"), "commit-tree", "-S", extra, "-p", fork, "-m", "r", "-m",
                    f"Sync-Reclaim: {fork} unknown").strip()
    plain_git(fleet.hub, "update-ref", "refs/heads/main", sha)
    for n in "bc":
        stopped = fleet.now(n)
        assert stopped.exit_code == 1 and "did not move forward" in stopped.output                   # judged and refused, not a later failure
        assert "SMUGGLED" not in plain_git(fleet.outbox_dir(n), "grep", "-l", "SMUGGLED", "HEAD", check=False)


def test_a_reclaim_signed_by_a_key_nobody_trusts_is_not_accepted(fleet, monkeypatch):
    settled(fleet)
    good = hub_main(fleet)
    bad = write_main(fleet, "x")
    tree = plain_git(fleet.hub, "rev-parse", f"{good}^{{tree}}").strip()
    sha = plain_git(fleet.hub, *signing(fleet, "x"), "commit-tree", "-S", tree, "-p", bad, "-m", "r", "-m",
                    f"Sync-Reclaim: {bad} unknown").strip()
    plain_git(fleet.hub, "update-ref", "refs/heads/main", sha)
    assert fleet.now("b").exit_code == 1


def test_a_reclaim_that_stopped_before_the_push_changes_nothing_and_can_be_run_again(fleet, monkeypatch):
    settled(fleet)
    _xid, xfp = machine(fleet, "x")
    bad = write_main(fleet, "x")
    real = outbox_sync._send

    def stop(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(outbox_sync, "_send", stop)
    reclaim(fleet, monkeypatch, "a", xfp)
    assert hub_main(fleet) == bad
    monkeypatch.setattr(outbox_sync, "_send", real)
    assert reclaim(fleet, monkeypatch, "a", xfp).exit_code == 0
    all_accept(fleet)


def test_a_reclaim_that_stopped_after_the_push_is_finished_by_the_next_sync(fleet, monkeypatch):
    settled(fleet)
    _xid, xfp = machine(fleet, "x")
    write_main(fleet, "x")
    real = outbox_trust.advance_accepted

    def stop(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(outbox_trust, "advance_accepted", stop)
    reclaim(fleet, monkeypatch, "a", xfp)
    monkeypatch.setattr(outbox_trust, "advance_accepted", real)
    pushed = hub_main(fleet)
    again = reclaim(fleet, monkeypatch, "a", xfp)
    assert again.exit_code == 2 and "nothing to reclaim" in again.output and hub_main(fleet) == pushed      # nothing is done twice
    all_accept(fleet)


def test_a_main_that_was_deleted_can_be_put_back(fleet, monkeypatch):
    settled(fleet)
    plain_git(fleet.hub, "update-ref", "-d", "refs/heads/main")
    for n in "abc":
        assert fleet.now(n).exit_code == 1
    done = reclaim(fleet, monkeypatch, "a", "unknown")
    assert done.exit_code == 0, done.output
    assert plain_git(fleet.hub, "rev-list", "--parents", "-n", "1", "main").split() == [hub_main(fleet)]       # no parent: nothing was there
    all_accept(fleet)
