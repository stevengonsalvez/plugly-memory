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
