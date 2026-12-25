"""Slice 3a follow-ups (#93): races between local writers, each forced with a hook that lands the
second writer at the exact point the first one reads its inputs."""

from __future__ import annotations

import pytest  # noqa: F401
from test_outbox import Box, box, config, shared_notes, status_json  # noqa: F401  (box is a fixture)

from reflect_kb import outbound, outbox
from reflect_kb.plugin_scripts import plugin_module


def queued_note(box: Box, title: str):
    """A note that is written and queued (git is down), then git comes back."""
    box.fail_all_flag.write_text("")
    box.add(title)
    box.fail_all_flag.unlink()
    return box.note_for(title)


def test_a_lock_timeout_does_not_arm_a_note_that_was_refused_meanwhile(box, monkeypatch):
    box.enable()
    box.init()
    box.add("Shared first")
    note = box.note_for("Shared first")
    note.write_text(note.read_text() + "\nan edit\n")

    def time_out_after_a_refusal_appears(*args, **kw):
        monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "x")     # the refusal lands while the writer waits
        raise outbox.OutboxError("another writer holds the outbox lock")

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "_locked", time_out_after_a_refusal_appears)
        assert outbox.commit_on_write(box.kb, note) == "refused"

    monkeypatch.delenv("REFLECT_SYNC_EXCLUDE_PROJECTS")
    report = status_json(box)
    assert report["pending"] == 0 and report["refused"]["reason"] == "env"


def test_a_refusal_that_needs_no_lock_is_decided_before_the_lock(box, monkeypatch):
    box.enable()
    box.init()
    box.add("Shared first")
    note = box.note_for("Shared first")
    note.write_text(note.read_text() + "\nan edit\n")
    monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "x")

    def always_busy(*args, **kw):
        raise outbox.OutboxError("another writer holds the outbox lock")

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "_locked", always_busy)
        assert outbox.commit_on_write(box.kb, note) == "refused"
    monkeypatch.delenv("REFLECT_SYNC_EXCLUDE_PROJECTS")
    assert status_json(box)["pending"] == 0


def test_a_note_suspended_after_it_was_checked_is_not_committed(box, monkeypatch):
    box.enable()
    box.init()
    note = queued_note(box, "Refused after the check")
    queue = plugin_module("sync_queue")
    assert queue.pending() == [note]
    real_git = outbox.git
    suspended = []

    def suspend_just_before_the_commit(repo, *args, **kw):
        if args[:2] == ("diff", "--cached") and not suspended:
            suspended.append(1)
            queue.suspend(note)                                      # notify lands after the eligibility check
        return real_git(repo, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "git", suspend_just_before_the_commit)
        result = outbox.commit_on_write(box.kb, note, from_queue=True)

    assert result == "skipped"
    assert shared_notes(box) == []                                   # the refused version was not committed
    assert [e.suspended for e in queue.entries()] == [True]          # and the suspended marker was not deleted
    assert box.git("status", "--porcelain").strip() == ""            # nothing staged, no refused copy left behind
    assert not (box.outbox_dir / "documents" / note.name).exists()


def test_a_concurrent_refresh_cannot_restore_an_older_policy(box, monkeypatch):
    config(box)
    box.init()
    config(box, exclude="one")
    real_locked = outbox._locked
    raced = []

    def second_refresh_lands_first(*args, **kw):
        if not raced:
            raced.append(1)
            config(box, exclude="two")                               # the user changed the config again
            assert box.sync("policy", "--refresh").exit_code == 0    # and another refresh finished
        return real_locked(*args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "_locked", second_refresh_lands_first)
        outbox.refresh_policy(box.kb)

    stored = plugin_module("sync_queue").read_policy()
    assert stored["exclude_projects"] == ["two"]                     # the config was read under the lock
    assert outbound.policy_digest(outbound.load_policy(user_only=True)) == stored["hash"]


def test_a_suspend_waits_for_a_commit_that_is_publishing_and_cannot_delete_it(box, monkeypatch):
    import threading
    import time

    box.enable()
    box.init()
    box.add("Published while a refusal arrives")
    note = box.note_for("Published while a refusal arrives")
    note.write_text(note.read_text() + "\nedited so a commit is needed\n")
    queue = plugin_module("sync_queue")
    queue.enqueue(note)
    box.slow_flag.write_text("")                                     # the commit itself takes 8 s
    seen = len(box.git_calls())
    result: dict = {}
    thread = threading.Thread(target=lambda: result.setdefault("r", outbox.commit_on_write(box.kb, note)), daemon=True)
    thread.start()
    while not any(" commit " in f" {c} " for c in box.git_calls()[seen:]):
        time.sleep(0.1)
    started = time.monotonic()
    queue.suspend(note)                                              # a refusal lands while git is committing
    waited = time.monotonic() - started
    thread.join(60)
    assert waited > 2                                                # it waited for the publish: no gap between check and commit
    assert result["r"] == "committed" and "edited so a commit is needed" in box.shown(f"documents/{note.name}")
    assert all(e.suspended for e in queue.entries())                 # never armed again: suspended, or done and gone


def test_a_failed_claim_schedules_a_retry(box, monkeypatch):
    box.enable()
    box.init()
    box.add("Claim fails")
    note = box.note_for("Claim fails")
    note.write_text(note.read_text() + "\nedit\n")
    queue = plugin_module("sync_queue")

    def broken(*args, **kw):
        raise OSError("queue lock unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(queue, "claim", broken)
        assert outbox.commit_on_write(box.kb, note) == "queued"
    assert queue.pending() == [note]


def test_a_failed_claim_leaves_a_suspended_marker_suspended(box, monkeypatch):
    box.enable()
    box.init()
    box.add("Suspended then claim fails")
    note = box.note_for("Suspended then claim fails")
    note.write_text(note.read_text() + "\nedit\n")
    queue = plugin_module("sync_queue")
    queue.enqueue(note)
    queue.suspend(note)

    def broken(*args, **kw):
        raise OSError("queue lock unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(queue, "claim", broken)
        outbox.commit_on_write(box.kb, note)
    assert [e.suspended for e in queue.entries()] == [True]


def test_file_names_are_literal_not_patterns(box):
    box.enable()
    box.init()
    for name in ("a.md", "[ab].md"):
        path = box.docs / name
        path.write_text(f"---\ntitle: 'note {name}'\ncreated: 2026-01-01T00:00:00Z\n---\n\nbody\n")
        assert outbox.commit_on_write(box.kb, path) == "committed"
    assert {"documents/a.md", "documents/[ab].md"} <= set(box.tracked())
    held = box.docs / "[ab].md"
    held.write_text("---\ntitle: held\nvisibility: local\ncreated: 2026-01-01T00:00:00Z\n---\n\nbody\n")
    assert outbox.commit_on_write(box.kb, held) == "committed"
    tracked = set(box.tracked())
    assert "documents/a.md" in tracked and "documents/[ab].md" not in tracked


def test_the_git_runner_reads_every_path_literally(box):
    box.enable()
    box.init()
    path = box.docs / "a.md"
    path.write_text("---\ntitle: a\ncreated: 2026-01-01T00:00:00Z\n---\n\nbody\n")
    assert outbox.commit_on_write(box.kb, path) == "committed"
    # a held note named [ab].md was never shared: no file of that exact name is tracked, and a.md is not it
    assert outbox.git(box.outbox_dir, "ls-files", "--", "documents/[ab].md").stdout.strip() == ""
    assert outbox.git(box.outbox_dir, "ls-files", "--", "documents/*.md").stdout.strip() == ""
