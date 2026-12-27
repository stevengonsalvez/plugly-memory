"""Slice 4b, part four: sync reclaim. Every hub is a local bare repository."""

from __future__ import annotations

import shutil
import subprocess
import sys

import pytest
from click.testing import CliRunner
from test_sync_now import fleet, md, plain_git, signing  # noqa: F401  (fleet is a fixture)
from test_sync_trust import hosts, machine, make, tree_with, trust

from reflect_kb import outbox, outbox_sync, outbox_trust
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
    accepted = outbox_trust.accepted_main()
    repo = fleet.outbox_dir("a")
    assert accepted != hub_main(fleet)
    assert subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", before, accepted]).returncode == 0   # only a good main was taken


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

    def stop(repo, sha):
        if outbox_trust.is_reclaim(repo, sha):                                                     # only the one after the push
            raise KeyboardInterrupt
        return real(repo, sha)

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
    assert len(plain_git(fleet.hub, "rev-list", "--parents", "-n", "1", "main").split()) == 2                  # nothing was there: the accepted main is its one parent
    all_accept(fleet)


# ---------------------------------------------------------------- the review of #110


def _revoked_writer_then_reclaim(fleet, monkeypatch):
    settled(fleet, "abcd")
    assert fleet.now("a").exit_code == 0                                     # a has taken all that c wrote before it revokes c
    cid, _cfp = machine(fleet, "c")
    fleet.use("a")
    assert CliRunner().invoke(cli, ["sync", "revoke", cid, "--anyway"]).exit_code == 0
    assert fleet.now("a").exit_code == 0                                     # main now carries the revoke; b and d have not synced yet
    write_main(fleet, "c")                                                   # the revoked machine still has access and writes main
    assert fleet.now("a").exit_code == 1
    assert reclaim(fleet, monkeypatch, "a", cid).exit_code == 0
    assert fleet.now("a").exit_code == 0


def test_a_machine_that_was_behind_gets_out_after_a_revoked_writer_is_reclaimed(fleet, monkeypatch):
    _revoked_writer_then_reclaim(fleet, monkeypatch)
    fleet.add("a", "After")
    assert fleet.now("a").exit_code == 0
    before = md(fleet, "d")
    done = fleet.now("d")
    assert done.exit_code == 0 and set(before) <= set(md(fleet, "d")) and len(md(fleet, "d")) == len(before) + 1
    fleet.use("d")
    assert "EVIL" not in plain_git(fleet.outbox_dir("d"), "grep", "-l", "EVIL", "HEAD", check=False)


def test_notes_newer_than_the_reclaimed_main_come_back_from_the_machine_that_had_them(fleet, monkeypatch):
    settled(fleet)
    _xid, xfp = machine(fleet, "x")
    fleet.add("b", "Newer")
    assert fleet.now("b").exit_code == 0                                    # b and main are ahead of a
    write_main(fleet, "x")
    assert reclaim(fleet, monkeypatch, "a", xfp).exit_code == 0             # a is behind: it takes what is good first
    for n in "abcab":
        assert fleet.now(n).exit_code == 0, n
    for n in "abc":
        assert len(md(fleet, n)) == 4, n


def test_the_same_with_a_main_that_was_rewritten_without_history(fleet, monkeypatch):
    settled(fleet)
    bid, _ = machine(fleet, "b")
    fleet.add("b", "Newer")
    assert fleet.now("b").exit_code == 0
    tree = plain_git(fleet.hub, "rev-parse", "main~2^{tree}").strip()
    plain_git(fleet.hub, "update-ref", "refs/heads/main", plain_git(fleet.hub, *signing(fleet, "b"), "commit-tree", "-S", tree, "-m", "again").strip())
    assert reclaim(fleet, monkeypatch, "a", bid).exit_code == 0
    for n in "abcab":
        assert fleet.now(n).exit_code == 0, n
    for n in "abc":
        assert len(md(fleet, n)) == 4, n


def test_writes_on_this_machine_are_not_held_up_while_the_owner_types(fleet, monkeypatch):
    settled(fleet)
    _xid, xfp = machine(fleet, "x")
    write_main(fleet, "x")
    seen = []
    fleet.use("a")

    def ask(info):
        try:
            with outbox._locked(outbox.outbox_repo(), wait_s=0.1):
                seen.append("free")
        except outbox.OutboxError:
            seen.append("held")
        return xfp

    outbox_sync.reclaim_machine(fleet.kb("a"), str(fleet.hub), ask=ask)
    assert seen == ["free"]


def test_the_writer_pushing_again_while_the_owner_types_stops_without_a_push(fleet, monkeypatch):
    settled(fleet)
    _xid, xfp = machine(fleet, "x")
    write_main(fleet, "x")
    pushes = []
    real = outbox_sync._transfer
    monkeypatch.setattr(outbox_sync, "_transfer", lambda repo, op, *r: (pushes.append(op) if op == "push" else None, real(repo, op, *r))[1])

    def ask(info):
        write_main(fleet, "x", rel="documents/evil2.md", text="EVIL2\n")      # while the prompt is open
        return xfp

    fleet.use("a")
    with pytest.raises(outbox.OutboxError, match="main moved while reclaiming"):
        outbox_sync.reclaim_machine(fleet.kb("a"), str(fleet.hub), ask=ask)
    assert pushes == []


def test_a_reclaim_keeps_the_revokes_in_mains_history(fleet, monkeypatch):
    settled(fleet)
    cid, _ = machine(fleet, "c")
    fleet.add("a", "Pre")
    assert fleet.now("a").exit_code == 0                                    # main's tip is a's, so the revoke does not close it
    old = hub_main(fleet)
    assert fleet.sync("a", "revoke", cid, "--anyway").exit_code == 0
    for n in "ab":
        assert fleet.now(n).exit_code == 0
    rev = plain_git(fleet.hub, "log", "main", "--grep=^Sync-Revoke", "--format=%H", "-1").strip()
    write_main(fleet, "x", parent=old)                                      # x writes main on top of the main from before the revoke
    fleet.use("a")
    outbox_sync.reclaim_machine(fleet.kb("a"), str(fleet.hub), ask=lambda i: i["host"] or i["fingerprint"] or "unknown")
    assert rev in plain_git(fleet.hub, "log", "main", "--grep=^Sync-Revoke", "--format=%H").split()
    make(fleet, "d", trusted=False)
    assert fleet.now("d").exit_code == 1
    assert trust(fleet, monkeypatch, "d", "a").exit_code == 0
    fleet.now("d")
    assert hosts(fleet, "d")[cid]["state"] != "trusted"


def test_a_reclaim_trailer_covers_only_its_own_first_parent(fleet, monkeypatch):
    settled(fleet)
    cid, _ = machine(fleet, "c")
    assert fleet.now("a").exit_code == 0                                       # a has taken what c wrote before it revokes c
    assert fleet.sync("a", "revoke", cid, "--anyway").exit_code == 0
    assert fleet.now("a").exit_code == 0
    main = hub_main(fleet)
    tree = plain_git(fleet.hub, "rev-parse", f"{main}^{{tree}}").strip()
    side = plain_git(fleet.hub, *signing(fleet, "c"), "commit-tree", "-S", tree, "-p", main, "-m", "from the revoked machine").strip()
    reclaim_commit = plain_git(fleet.hub, *signing(fleet, "a"), "commit-tree", "-S", tree, "-p", main, "-m", "r", "-m",
                               f"Sync-Reclaim: {side} unknown").strip()                   # names a commit that is not its parent
    tip = plain_git(fleet.hub, *signing(fleet, "a"), "commit-tree", "-S", tree, "-p", reclaim_commit, "-p", side, "-m", "t").strip()
    plain_git(fleet.hub, "update-ref", "refs/heads/main", tip)
    stopped = fleet.now("b")
    assert stopped.exit_code == 1 and "revoked" in stopped.output
    assert side not in plain_git(fleet.outbox_dir("b"), "rev-list", "HEAD").split()


def test_two_unmerged_notes_and_a_delete_survive_a_reclaim_by_the_machine_furthest_behind(fleet, monkeypatch):
    settled(fleet)
    _, xfp = machine(fleet, "x")
    fleet.add("b", "Nb")
    fleet.add("c", "Nc")
    fleet.add("a", "Na")                                                       # a wrote too, not synced
    assert fleet.now("b").exit_code == 0 and fleet.now("c").exit_code == 0     # main has Nb and Nc, a has neither
    fleet.add("c", "Nc2")                                                      # and c has one more that main does not have
    write_main(fleet, "x")
    write_main(fleet, "x", rel="documents/evil2.md", text="EVIL2\n")
    assert reclaim(fleet, monkeypatch, "a", xfp).exit_code == 0
    for n in "cabcab":
        done = fleet.now(n)
        assert done.exit_code == 0, (n, done.output)
    for n in "abc":
        assert len(md(fleet, n)) == 7, (n, md(fleet, n))
        assert "EVIL" not in plain_git(fleet.outbox_dir(n), "grep", "-l", "EVIL", "HEAD", check=False)


def test_a_second_attack_after_a_reclaim_is_reclaimed_too(fleet, monkeypatch):
    settled(fleet)
    _, xfp = machine(fleet, "x")
    for who in "ab":
        write_main(fleet, "x")
        assert reclaim(fleet, monkeypatch, who, xfp).exit_code == 0
        fleet.add(who, f"After {who}")
        assert fleet.now(who).exit_code == 0
    for n in "abcabc":
        done = fleet.now(n)
        assert done.exit_code == 0, (n, done.output)
    assert [len(md(fleet, n)) for n in "abc"] == [5, 5, 5]
