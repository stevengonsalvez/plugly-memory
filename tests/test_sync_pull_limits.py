"""Slice 4b, part two follow-up: the rows of the split on #79 that the pull PR did not show. Local bare hubs only."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time

import pytest
from test_sync_now import fleet, md, plain_git, signing  # noqa: F401  (fleet is a fixture)
from test_sync_trust import make, tree_with

from reflect_kb import outbound

pytestmark = pytest.mark.skipif(shutil.which("git") is None or sys.platform == "win32", reason="needs git")


def publish_as_a(fleet, tree: str) -> None:
    hub = fleet.hub
    parent = plain_git(hub, "rev-parse", "main").strip()
    tip = plain_git(hub, *signing(fleet, "a"), "commit-tree", "-S", tree, "-p", parent, "-m", "a publishes").strip()
    plain_git(hub, "update-ref", "refs/heads/main", tip)


def test_a_note_held_here_on_pull_stays_on_main_and_is_not_taken_into_this_machines_branch(fleet):
    fleet.make("a")
    fleet.make("b", exclude="secretproj")
    for n in "ab":
        fleet.init(n)
    fleet.add("a", "Held", project="secretproj")
    fleet.add("a", "Open")
    assert fleet.now("a").exit_code == 0
    result = fleet.now("b")
    assert result.exit_code == 0 and "not taken here: 0" not in result.output        # the note and its sidecar
    repo = fleet.outbox_dir("b")
    on_main = plain_git(repo, "ls-tree", "-r", "--name-only", "refs/sync/main").split()
    assert len([p for p in on_main if p.endswith(".md")]) == 2                    # main keeps it for the machines that may have it
    assert len(md(fleet, "b")) == 1                                                # this machine's own branch does not take it


def test_a_huge_note_on_the_hub_is_not_taken_and_the_sync_goes_on(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    before = fleet.digest("b")
    text = "---\nuid: U9999999\ntitle: Huge\n---\n\n" + "x" * (outbound.MAX_NOTE_BYTES + 10) + "\n"
    publish_as_a(fleet, tree_with(fleet, fleet.hub, "main", "documents/huge.md", text))
    result = fleet.now("b")
    assert result.exit_code == 0 and "not taken here: 1" in result.output
    assert not [p for p in fleet.tracked("b") if "huge" in p]
    assert fleet.digest("b") == before                                             # the KB of this machine is as it was
    assert fleet.now("b").exit_code == 0                                           # and the next sync is not stuck on it


def test_a_pull_of_5000_notes_and_2000_signed_commits_stays_in_bounds(fleet):
    """The plan's target is under 10 s (measured 9.8 s on the machine this was written on, tiny notes); the bound here only
    catches a blow-up. The slow part of a first catch-up with real notes is the per-note gate (#102)."""
    make(fleet, "a", "b")
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    hub = fleet.hub
    base = plain_git(hub, "rev-parse", "main").strip()
    stream = [f"commit refs/heads/big\ncommitter t <t@t> 1700000000 +0000\ndata 1\nc\nfrom {base}\n"]
    for k in range(5000):
        text = f"---\nuid: U{k:07d}\ntitle: Note {k}\ncategory: patterns\nkey_insight: k\n---\n\nbody {k}\n"
        stream.append(f"M 100644 inline documents/note-{k}.md\ndata {len(text)}\n{text}\n")
    subprocess.run([shutil.which("git"), "-C", str(hub), "fast-import", "--quiet"], input="".join(stream), text=True, check=True)
    parent = plain_git(hub, "rev-parse", "big").strip()
    tree = plain_git(hub, "rev-parse", "big^{tree}").strip()
    for c in range(2000):
        parent = plain_git(hub, *signing(fleet, "a"), "commit-tree", "-S", tree, "-p", parent, "-m", f"c{c}").strip()
    tip = plain_git(hub, *signing(fleet, "a"), "commit-tree", "-S", tree, "-p", parent, "-m", "a publishes").strip()
    plain_git(hub, "update-ref", "refs/heads/main", tip)
    started = time.perf_counter()
    result = fleet.now("b")
    took = time.perf_counter() - started
    assert result.exit_code == 0 and len(md(fleet, "b")) == 5001
    assert took < 60, took
