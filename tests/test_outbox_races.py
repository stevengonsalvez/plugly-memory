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
