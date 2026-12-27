"""Slice 4b, part two: pulling from the stored remote. The hub's main is fetched into quarantine and moves into
refs/sync/main only when its tip is accepted; a pull larger than the caps, or from a hub that does not answer, changes
nothing. Every hub here is a local bare repository."""

from __future__ import annotations

import shutil
import subprocess
import sys

import pytest
from test_sync_now import Fleet, fleet, md, plain_git  # noqa: F401  (fleet is a fixture)
from test_sync_trust import make, tree_with

from reflect_kb import outbox, outbox_sync, outbox_trust

pytestmark = pytest.mark.skipif(shutil.which("git") is None or sys.platform == "win32", reason="needs git")


def store_remote(f: Fleet, name: str, hub) -> None:
    f.use(name)
    path = outbox.sync_dir() / "config.json"
    cfg = outbox._read_json(path, {})
    cfg["remote"] = str(hub)
    cfg.pop("hub", None)
    path.write_text(__import__("json").dumps(cfg))


def ref(repo, name: str) -> str:
    return plain_git(repo, "rev-parse", "-q", "--verify", name, check=False).strip()


def test_the_stored_remote_is_pulled_when_no_hub_is_given(fleet):
    make(fleet, "a", "b")
    for n in ("a", "b"):
        store_remote(fleet, n, fleet.hub)
    fleet.add("a", "From a")
    assert fleet.sync("a", "now").exit_code == 0
    assert fleet.sync("b", "now").exit_code == 0
    assert md(fleet, "b") == md(fleet, "a") != []
    fleet.use("b")
    assert "hub" not in outbox._read_json(outbox.sync_dir() / "config.json", {})        # the remote is not copied into the hub setting


def test_no_hub_and_no_remote_says_what_to_do(fleet):
    make(fleet, "a")
    result = fleet.sync("a", "now")
    assert result.exit_code != 0 and "sync remote set" in result.output


def test_a_main_nobody_trusts_waits_in_quarantine_and_is_never_accepted(fleet):
    make(fleet, "a")
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0
    repo = fleet.outbox_dir("a")
    accepted = ref(repo, "refs/sync/main")
    tree = tree_with(fleet, fleet.hub, "main", "documents/rejected.md", "REJECTEDTEXT\n")
    rejected = plain_git(fleet.hub, "commit-tree", tree, "-p", "main", "-m", "nobody signed this").strip()
    plain_git(fleet.hub, "update-ref", "refs/heads/main", rejected)
    assert fleet.now("a").exit_code == 1
    assert ref(repo, outbox_sync.QUARANTINE) == rejected
    assert ref(repo, "refs/sync/main") == accepted
    assert "REJECTEDTEXT" not in plain_git(repo, "grep", "-l", "REJECTEDTEXT", "HEAD", check=False)


def test_a_pull_over_the_cap_changes_nothing(fleet, monkeypatch):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    fleet.add("a", "Second from a")
    assert fleet.now("a").exit_code == 0
    before = fleet.digest("b")
    head = ref(fleet.outbox_dir("b"), "HEAD")
    monkeypatch.setattr(outbox_sync, "MAX_RANGE_COMMITS", 1)
    result = fleet.now("b")
    assert result.exit_code == 1 and "bigger than a pull may be" in result.output
    assert ref(fleet.outbox_dir("b"), "HEAD") == head and fleet.digest("b") == before
    monkeypatch.setattr(outbox_sync, "MAX_RANGE_COMMITS", 50_000)
    assert fleet.now("b").exit_code == 0                                           # the cap is only a stop, not a state


def test_a_pull_over_the_byte_cap_changes_nothing(fleet, monkeypatch):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    before = fleet.digest("b")
    monkeypatch.setattr(outbox_sync, "MAX_RANGE_BYTES", 10)
    assert fleet.now("b").exit_code == 1
    assert fleet.digest("b") == before


def test_a_hub_that_does_not_answer_changes_nothing(fleet, monkeypatch):
    make(fleet, "a")
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0
    repo = fleet.outbox_dir("a")
    head = ref(repo, "HEAD")
    real = outbox_sync._transfer

    def silent(repo_, op, hub, *refspecs):
        if op == "ls-remote":
            return subprocess.CompletedProcess(["git"], 128, "", "no answer")
        return real(repo_, op, hub, *refspecs)

    monkeypatch.setattr(outbox_sync, "_transfer", silent)
    result = fleet.now("a")
    assert result.exit_code != 0 and "did not answer" in result.output
    assert ref(repo, "HEAD") == head


def test_a_transfer_that_runs_too_long_is_stopped(fleet):
    make(fleet, "a")
    seen = []
    real = outbox._run_git

    def spy(repo, args, **kw):
        if args and args[0] in ("fetch", "push", "ls-remote"):
            seen.append(kw.get("timeout"))
        return real(repo, args, **kw)

    outbox_run = outbox._run_git
    outbox._run_git = spy
    try:
        fleet.add("a", "First")
        assert fleet.now("a").exit_code == 0
    finally:
        outbox._run_git = outbox_run
    assert seen and all(t == outbox_sync.FETCH_TIMEOUT_S for t in seen)


def test_a_tip_the_hub_names_as_ours_counts_only_when_this_machine_pushed_it(fleet, monkeypatch):
    make(fleet, "a")
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0
    repo = fleet.outbox_dir("a")
    pushed = ref(repo, "HEAD")
    (repo / "unpushed.txt").write_text("x")
    plain_git(repo, "add", "-f", "unpushed.txt")
    plain_git(repo, "commit", "-q", "-m", "never pushed")
    unpushed = ref(repo, "HEAD")
    monkeypatch.setattr(outbox_trust, "own_commit_signed", lambda *a, **k: True)
    fleet.use("a")
    assert unpushed not in outbox_sync._build_on(repo, unpushed)
    assert pushed in outbox_sync._build_on(repo, pushed)


def bare(path):
    subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=main", str(path)], check=True)
    return path


def test_a_remote_set_after_a_local_hub_is_used_and_named(fleet):
    make(fleet, "a")
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0                                          # the folder is saved as the hub
    two = bare(fleet.tmp / "two.git")
    store_remote(fleet, "a", two)
    result = fleet.sync("a", "now")
    assert "syncing with: remote" in result.output and "new, empty remote" in result.output    # moving to a new remote is part 5; the message says so
    assert plain_git(two, "for-each-ref").strip()                                  # but the branch went to the remote, not to the old folder
    assert str(two) not in result.output


def test_a_folder_given_on_the_command_line_wins_for_that_run(fleet):
    make(fleet, "a")
    fleet.add("a", "First")
    two = bare(fleet.tmp / "two.git")
    store_remote(fleet, "a", two)
    result = fleet.now("a")
    assert result.exit_code == 0 and "syncing with: folder" in result.output
    assert plain_git(fleet.hub, "for-each-ref").strip() and not plain_git(two, "for-each-ref").strip()


def other_machines_branch(fleet, commits: int) -> None:
    work = fleet.tmp / "w"
    subprocess.run(["git", "clone", "-q", str(fleet.hub), str(work)], check=True)
    plain_git(work, "config", "user.name", "x")
    plain_git(work, "config", "user.email", "x@x.invalid")
    for i in range(commits):
        plain_git(work, "commit", "-q", "--allow-empty", "-m", str(i))
    plain_git(work, "push", "-q", "origin", "HEAD:refs/heads/host/0123456789abcdef")


def test_the_caps_count_other_machines_branches_too_and_nothing_is_kept(fleet, monkeypatch):
    make(fleet, "a")
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0
    other_machines_branch(fleet, 30)
    monkeypatch.setattr(outbox_sync, "MAX_RANGE_COMMITS", 10)
    repo = fleet.outbox_dir("a")
    result = fleet.now("a")
    assert result.exit_code == 1 and "bigger than a pull may be" in result.output
    assert plain_git(repo, "for-each-ref", "refs/sync/quarantine").strip() == ""      # nothing stays for git to keep
    assert ref(repo, f"{outbox_trust.HOST_REFS}/0123456789abcdef") == ""              # and the branch was not taken
    monkeypatch.setattr(outbox_sync, "MAX_RANGE_COMMITS", 50_000)
    assert fleet.now("a").exit_code == 0
    assert ref(repo, f"{outbox_trust.HOST_REFS}/0123456789abcdef") != ""              # under the cap it is kept as data


def test_a_pull_over_the_cap_leaves_no_quarantine_refs(fleet, monkeypatch):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    monkeypatch.setattr(outbox_sync, "MAX_RANGE_COMMITS", 1)
    assert fleet.now("b").exit_code == 1
    assert plain_git(fleet.outbox_dir("b"), "for-each-ref", "refs/sync/quarantine").strip() == ""


def test_revoke_still_warns_that_main_stays_closed_when_the_rejected_tip_is_in_quarantine(fleet):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0                                           # a is the first machine: it writes main
    assert fleet.now("b").exit_code == 1                                           # b does not trust it: the tip waits in quarantine
    repo = fleet.outbox_dir("b")
    assert ref(repo, "refs/sync/quarantine/main") != "" and ref(repo, "refs/sync/main") == ""
    fleet.use("a")
    aid = outbox.host_id()
    done = fleet.sync("b", "revoke", aid)
    assert done.exit_code == 0 and "main stays closed" in done.output


def test_the_help_of_sync_now_and_remote_set_say_the_remote_is_used(fleet):
    from click.testing import CliRunner

    from reflect_kb.cli.learnings_cli import cli

    for args in (["sync", "now", "--help"], ["sync", "remote", "set", "--help"]):
        text = CliRunner().invoke(cli, args).output
        assert "Local only, no network" not in text and "comes in a later part" not in text
        assert "stored remote" in text or "sync now without --hub" in text
