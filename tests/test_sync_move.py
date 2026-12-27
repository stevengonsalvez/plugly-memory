"""Slice 4b, part five: moving the set from a local hub to a new, empty remote. Every hub and remote is a local bare repository."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys

import pytest
from click.testing import CliRunner
from test_sync_now import fleet, md, plain_git, signing  # noqa: F401  (fleet is a fixture)
from test_sync_reclaim import settled
from test_sync_trust import machine, tree_with

from reflect_kb import outbox_sync
from reflect_kb.cli.learnings_cli import cli

pytestmark = pytest.mark.skipif(shutil.which("git") is None or sys.platform == "win32", reason="needs git")


def new_remote(fleet, name="new.git"):
    path = fleet.tmp / name
    subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=main", str(path)], check=True)
    return path


def move(fleet, name, path, *args):
    fleet.use(name)
    return CliRunner().invoke(cli, ["sync", "remote", "set", str(path), "--allow-local", *args])


def status(fleet, name) -> dict:
    out = fleet.sync(name, "status", "--json").output
    return json.JSONDecoder().raw_decode(out[out.index("{"):])[0]


def refs(path) -> list[str]:
    return plain_git(path, "for-each-ref", "--format=%(refname)").split()


def accepted(fleet, name) -> str:
    return json.loads((fleet.state(name) / "sync" / "trust.json").read_text())["accepted"]


def test_three_machines_move_from_a_local_hub_to_an_empty_remote_and_nothing_is_lost(fleet):
    settled(fleet)
    old_before = plain_git(fleet.hub, "rev-parse", "main").strip()
    new = new_remote(fleet)
    before = {n: len(md(fleet, n)) for n in "abc"}
    first = move(fleet, "a", new)
    assert first.exit_code == 0, first.output
    assert plain_git(new, "rev-parse", "main").strip() == accepted(fleet, "a")                      # its accepted main is there
    aid, _ = machine(fleet, "a")
    assert f"refs/heads/host/{aid}" in refs(new)
    assert str(new) not in first.output                                                              # an address is never shown again
    for n in "bc":
        assert move(fleet, n, new).exit_code == 0
    for n in "abcabc":
        done = fleet.sync(n, "now")
        assert done.exit_code == 0 and "syncing with: remote" in done.output, (n, done.output)
    assert plain_git(fleet.hub, "rev-parse", "main").strip() == old_before                          # the old hub is not used any more
    assert [len(md(fleet, n)) for n in "abc"] == [before["a"]] * 3
    for n in "abc":
        assert status(fleet, n)["sync"]["previous_hub"] is None                                       # everyone was seen on the new remote


def test_a_remote_with_a_main_this_machine_does_not_trust_is_refused_and_nothing_is_stored(fleet):
    settled(fleet)
    for who, said in (("x", "does not trust"), ("b", "does not continue")):                            # a foreign main; a rewritten one (trusted signer)
        new = new_remote(fleet, f"new-{who}.git")
        tree = plain_git(fleet.hub, "rev-parse", "main~2^{tree}").strip()
        tip = plain_git(fleet.hub, *signing(fleet, who), "commit-tree", "-S", tree, "-m", "other history").strip()
        plain_git(fleet.hub, "push", "-q", str(new), f"{tip}:refs/heads/main")
        done = move(fleet, "a", new)
        assert done.exit_code == 2 and said in done.output, done.output
        assert plain_git(new, "rev-parse", "main").strip() == tip and refs(new) == ["refs/heads/main"]   # nothing was sent
        assert "remote" not in json.loads((fleet.state("a") / "sync" / "config.json").read_text())


def test_a_remote_that_does_not_exist_is_not_made(fleet):
    settled(fleet)
    missing = fleet.tmp / "nowhere.git"
    done = move(fleet, "a", missing)
    assert done.exit_code == 2 and "never creates" in done.output and not missing.exists()


def test_a_machine_left_on_the_old_hub_is_shown_and_loses_nothing(fleet):
    settled(fleet)                                                                                    # c published last: the others are behind it
    new = new_remote(fleet)
    for n in "cb":
        assert move(fleet, n, new).exit_code == 0
    fleet.add("a", "Only on a")                                                                       # a is behind and has a note nobody has
    for n in "cbcb":
        assert fleet.sync(n, "now").exit_code == 0
    assert status(fleet, "c")["sync"]["previous_hub"] == {"pending": 1}                               # a is not seen on the new remote yet
    assert "previous hub: 1 machine(s)" in fleet.sync("c", "status").output
    done = move(fleet, "a", new)
    assert done.exit_code == 0, done.output                                                           # a is behind: the new main is ahead of it
    for n in "acbacb":
        done = fleet.sync(n, "now")
        assert done.exit_code == 0, (n, done.output)
    assert [len(md(fleet, n)) for n in "abc"] == [4, 4, 4]                                            # a's own note reached the others
    assert status(fleet, "c")["sync"]["previous_hub"] is None


def test_a_machine_that_is_ahead_of_the_new_remote_puts_its_main_on_top(fleet):
    settled(fleet)
    new = new_remote(fleet)
    fleet.add("a", "Newer")
    assert fleet.now("a").exit_code == 0                                                              # a's accepted main is ahead of b's
    assert move(fleet, "b", new).exit_code == 0                                                       # b moves first, with an older main
    behind = plain_git(new, "rev-parse", "main").strip()
    done = move(fleet, "a", new)
    assert done.exit_code == 0 and plain_git(new, "rev-parse", "main").strip() == accepted(fleet, "a") != behind
    plain_git(new, "merge-base", "--is-ancestor", behind, "main")
    for n in "abcab":
        assert fleet.sync(n, "now").exit_code == 0 if n != "c" else move(fleet, "c", new).exit_code == 0
    assert [len(md(fleet, n)) for n in "ab"] == [4, 4]


def test_a_move_that_stopped_halfway_is_finished_by_running_it_again(fleet, monkeypatch):
    settled(fleet)
    new = new_remote(fleet)
    real, calls = outbox_sync._send, []

    def stop_after_main(*a, **k):
        calls.append(a[3])
        if len(calls) == 2:                                                                           # the branch, after the main went
            raise KeyboardInterrupt
        return real(*a, **k)

    monkeypatch.setattr(outbox_sync, "_send", stop_after_main)
    fleet.use("a")
    with pytest.raises(KeyboardInterrupt):
        outbox_sync.move_remote(fleet.kb("a"), str(new), allow_local=True)
    assert "remote" not in json.loads((fleet.state("a") / "sync" / "config.json").read_text())      # not stored yet
    monkeypatch.setattr(outbox_sync, "_send", real)
    assert move(fleet, "a", new).exit_code == 0
    assert plain_git(new, "rev-parse", "main").strip() == accepted(fleet, "a")
    assert fleet.sync("a", "now").exit_code == 0


def test_a_move_that_stopped_before_the_address_was_stored_is_finished_by_running_it_again(fleet, monkeypatch):
    settled(fleet)
    new = new_remote(fleet)
    real = outbox_sync._write_config

    def stop(**kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(outbox_sync, "_write_config", stop)
    fleet.use("a")
    with pytest.raises(KeyboardInterrupt):
        outbox_sync.move_remote(fleet.kb("a"), str(new), allow_local=True)
    monkeypatch.setattr(outbox_sync, "_write_config", real)
    assert move(fleet, "a", new).exit_code == 0
    assert fleet.sync("a", "now").exit_code == 0 and status(fleet, "a")["sync"]["remote"] is True


def test_the_notes_a_machine_has_not_shared_yet_survive_the_move(fleet):
    settled(fleet)
    new = new_remote(fleet)
    fleet.add("b", "Unshared")                                                                        # never synced
    assert move(fleet, "b", new).exit_code == 0
    assert move(fleet, "a", new).exit_code == 0 and move(fleet, "c", new).exit_code == 0
    for n in "bacbac":
        assert fleet.sync(n, "now").exit_code == 0, n
    assert [len(md(fleet, n)) for n in "abc"] == [4, 4, 4]


def test_status_shows_pushes_pulls_refusals_and_the_remote(fleet):
    settled(fleet)
    new = new_remote(fleet)
    assert move(fleet, "a", new).exit_code == 0
    assert fleet.sync("a", "now").exit_code == 0
    shown = status(fleet, "a")["sync"]
    assert shown["remote"] is True and shown["last_push"] and shown["last_pull"] and shown["refused_by_reason"] == {}
    tree = tree_with(fleet, new, "main", "documents/evil.md", "EVIL\n")
    tip = plain_git(new, *signing(fleet, "x"), "commit-tree", "-S", tree, "-p", "main", "-m", "x writes").strip()
    plain_git(new, "update-ref", "refs/heads/main", tip)
    assert fleet.sync("a", "now").exit_code == 1
    assert status(fleet, "a")["sync"]["refused_by_reason"] == {"untrusted_tip_untrusted": 1}
    assert "refused: untrusted_tip_untrusted 1" in fleet.sync("a", "status").output
    assert "refused" not in str(shown["last_push"])


def test_a_machine_that_synced_with_the_old_hub_after_the_others_moved_can_still_move(fleet):
    settled(fleet)
    new = new_remote(fleet)
    for n in "cb":
        assert move(fleet, n, new).exit_code == 0
    fleet.add("c", "On the new remote")
    assert fleet.sync("c", "now").exit_code == 0
    fleet.add("a", "On the old hub")
    assert fleet.now("a").exit_code == 0                                       # its agents kept syncing until the owner got there
    done = move(fleet, "a", new)
    assert done.exit_code == 0 and "two mains were joined" in done.output, done.output
    for n in "acbacb":
        again = fleet.sync(n, "now")
        assert again.exit_code == 0, (n, again.output)
    assert [len(md(fleet, n)) for n in "abc"] == [5, 5, 5]


def test_setting_the_same_remote_again_keeps_who_is_still_missing(fleet):
    settled(fleet)
    new = new_remote(fleet)
    assert move(fleet, "a", new).exit_code == 0
    first = status(fleet, "a")["sync"]["previous_hub"]
    assert move(fleet, "a", new).exit_code == 0
    assert status(fleet, "a")["sync"]["previous_hub"] == first == {"pending": 2}


def test_a_second_move_right_after_the_first_loses_nothing(fleet):
    settled(fleet)
    one, two = new_remote(fleet, "one.git"), new_remote(fleet, "two.git")
    fleet.add("a", "Na")
    assert move(fleet, "a", one).exit_code == 0 and fleet.sync("a", "now").exit_code == 0
    fleet.add("b", "Nb")
    assert move(fleet, "b", two).exit_code == 0                                # b was given another address by mistake
    assert fleet.sync("b", "now").exit_code == 0
    done = move(fleet, "b", one)
    assert done.exit_code == 0, done.output
    assert move(fleet, "c", one).exit_code == 0
    for n in "abcabc":
        again = fleet.sync(n, "now")
        assert again.exit_code == 0, (n, again.output)
    assert [len(md(fleet, n)) for n in "abc"] == [5, 5, 5]


def test_a_sibling_main_with_a_revoked_writer_in_it_is_refused(fleet):
    settled(fleet)
    cid, _ = machine(fleet, "c")
    assert fleet.now("a").exit_code == 0
    before = plain_git(fleet.hub, "rev-parse", "main").strip()
    assert fleet.sync("a", "revoke", cid, "--anyway").exit_code == 0
    assert fleet.now("a").exit_code == 0                                       # a's accepted main carries the revoke
    tree = plain_git(fleet.hub, "rev-parse", f"{before}^{{tree}}").strip()
    by_c = plain_git(fleet.hub, *signing(fleet, "c"), "commit-tree", "-S", tree, "-p", before, "-m", "from the revoked machine").strip()
    sibling = plain_git(fleet.hub, *signing(fleet, "b"), "commit-tree", "-S", tree, "-p", by_c, "-m", "b carries it").strip()
    new = new_remote(fleet)
    plain_git(fleet.hub, "push", "-q", str(new), f"{sibling}:refs/heads/main")
    done = move(fleet, "a", new)
    assert done.exit_code == 2 and "does not continue" in done.output
    assert "remote" not in json.loads((fleet.state("a") / "sync" / "config.json").read_text())


def test_a_machine_that_holds_back_a_project_follows_a_machine_that_shares_it_all(fleet):
    fleet.make("a")
    fleet.make("b", exclude="secretproj")
    for n in "ab":
        fleet.init(n)
    fleet.add("a", "Held on b", project="secretproj")
    fleet.add("a", "Open")
    for n in "abab":
        assert fleet.now(n).exit_code == 0
    new = new_remote(fleet)
    first = move(fleet, "b", new)
    assert first.exit_code == 2 and "shares every project moves first" in first.output
    assert "remote" not in json.loads((fleet.state("b") / "sync" / "config.json").read_text()) and refs(new) == []
    assert move(fleet, "a", new).exit_code == 0
    assert move(fleet, "b", new).exit_code == 0                                                       # it follows
    for n in "abab":
        assert fleet.sync(n, "now").exit_code == 0, n


def test_a_stranger_is_not_waited_for(fleet):
    settled(fleet)
    fleet.now("x")                                                                                    # x pushes its branch: a host nobody trusts
    for n in "abc":
        assert fleet.now(n).exit_code == 0
    new = new_remote(fleet)
    assert move(fleet, "a", new).exit_code == 0
    assert status(fleet, "a")["sync"]["previous_hub"] == {"pending": 2}                               # b and c, not x
    for n in "cb":
        assert move(fleet, n, new).exit_code == 0
    for n in "abcabc":
        assert fleet.sync(n, "now").exit_code == 0, n
    assert status(fleet, "a")["sync"]["previous_hub"] is None
