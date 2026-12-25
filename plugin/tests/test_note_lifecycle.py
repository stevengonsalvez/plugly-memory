"""Tombstones in notes, DB lifecycle rebuilt from notes, and the kb_import reindex call."""

from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import kb_export  # noqa: E402
import kb_import  # noqa: E402
import note_lifecycle  # noqa: E402
import okf_profile  # noqa: E402
import reflect_db  # noqa: E402

UID_RE = r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$"


@pytest.fixture
def docs(tmp_path, monkeypatch):
    d = tmp_path / "learnings" / "documents"
    d.mkdir(parents=True)
    monkeypatch.setenv("REFLECT_LEARNINGS_DIR", str(d))
    return d


@pytest.fixture
def conn(tmp_path):
    connection = reflect_db.init_db(tmp_path / "reflect.db")
    yield connection
    reflect_db.close_all()


def _note(docs: Path, name: str, note_id: str, **extra) -> Path:
    lines = ["---", "type: learning", f"id: {note_id}", f"title: {name}", *(f"{k}: {v}" for k, v in extra.items()), "---", "", "body", ""]
    path = docs / f"{name}.md"
    path.write_text("\n".join(lines))
    return path


def _keys(path: Path, *keys: str) -> dict:
    return note_lifecycle.read_keys(path.read_text(), *keys)


def _learn(conn, docs: Path, name: str, note_id: str, title: str | None = None, **extra):
    """A note with a uid and the learning row that points at it (the one way a retire finds a note)."""
    uid = okf_profile.new_uid()
    note = _note(docs, name, note_id, uid=uid, **extra)
    lid = reflect_db.add_learning(title or name, content_hash=note_id, artifact_path=str(note), conn=conn)
    return note, lid, uid


def test_retiring_a_learning_writes_a_tombstone_and_keeps_the_note(docs, conn):
    note, lid, _ = _learn(conn, docs, "retire-me", "lrn-retire-aaaaaa", "retire me")

    reflect_db.update_learning_status(lid, "reverted", revert_reason="wrong", conn=conn)

    assert note.exists() and _keys(note, "status") == {"status": "retired"}
    assert "body" in note.read_text() and note_lifecycle.pending_count(conn) == 0


def test_a_contradiction_supersedes_the_older_note_by_the_uid_of_the_newer(docs, conn):
    old, _, _ = _learn(conn, docs, "old", "lrn-old-aaaaaa", "use foo")

    new, _, new_uid = _learn(conn, docs, "new", "lrn-new-bbbbbb", "never use foo")

    assert _keys(old, "status", "superseded_by") == {"status": "superseded", "superseded_by": new_uid}
    assert "status" not in _keys(new, "status")


def test_rebuild_copies_note_tombstones_to_the_db_and_leaves_counters_alone(docs, conn):
    live_uid = okf_profile.new_uid()
    _note(docs, "live", "lrn-live-cccccc", uid=live_uid)
    _note(docs, "gone", "lrn-gone-dddddd", status="superseded", superseded_by=live_uid)
    _note(docs, "retired", "lrn-ret-eeeeee", status="retired")
    live = reflect_db.add_learning("live one", content_hash="lrn-live-cccccc", conn=conn)
    gone = reflect_db.add_learning("quite different words here", content_hash="lrn-gone-dddddd", conn=conn)
    ret = reflect_db.add_learning("unrelated third entry", content_hash="lrn-ret-eeeeee", conn=conn)
    conn.execute("UPDATE learnings SET recall_count = 7 WHERE id = ?", (gone,))
    conn.commit()

    summary = note_lifecycle.rebuild_lifecycle(conn, docs)

    assert summary["rows_updated"] == 2
    gone_row, ret_row, live_row = (reflect_db.get_learning(i, conn=conn) for i in (gone, ret, live))
    assert (gone_row["status"], gone_row["is_latest"], gone_row["superseded_by_learning_id"]) == ("superseded", 0, live)
    assert (ret_row["status"], ret_row["is_latest"]) == ("reverted", 0)
    assert live_row["is_latest"] == 1 and live_row["status"] != "superseded"
    assert gone_row["recall_count"] == 7
    assert note_lifecycle.rebuild_lifecycle(conn, docs)["rows_updated"] == 0


def test_rebuild_does_not_revive_a_row_the_db_alone_retired(docs, conn):
    _note(docs, "plain", "lrn-plain-ffffff")
    lid = reflect_db.add_learning("db only retirement", content_hash="lrn-plain-ffffff", conn=conn)
    conn.execute("UPDATE learnings SET status = 'superseded', is_latest = 0 WHERE id = ?", (lid,))
    conn.commit()

    note_lifecycle.rebuild_lifecycle(conn, docs)

    row = reflect_db.get_learning(lid, conn=conn)
    assert (row["status"], row["is_latest"]) == ("superseded", 0)


def test_kb_import_brings_the_restored_db_in_line_with_the_notes(tmp_path):
    home = tmp_path / "src" / ".learnings"
    (home / "documents").mkdir(parents=True)
    db = tmp_path / "src" / "reflect.db"
    c = reflect_db.init_db(db)
    lid = reflect_db.add_learning("was live in the db", content_hash="lrn-x-111111", conn=c)
    _note(home / "documents", "x", "lrn-x-111111", status="retired")
    reflect_db.close_all()
    tarball = tmp_path / "kb.tar"
    kb_export.export_kb(tarball, db_path=db, learnings_home=home)

    dst_db = tmp_path / "dst" / "reflect.db"
    kb_import.import_kb(tarball, db_path=dst_db, learnings_home=tmp_path / "dst" / ".learnings", reindex=False)

    restored = reflect_db.init_db(dst_db)
    try:
        row = reflect_db.get_learning(lid, conn=restored)
        assert (row["status"], row["is_latest"]) == ("reverted", 0)
    finally:
        reflect_db.close_all()


def test_kb_import_reindexes_with_a_command_the_cli_has(tmp_path, monkeypatch):
    import identity_env
    from reflect_kb.cli.learnings_cli import cli

    calls = []
    monkeypatch.setattr(identity_env, "find_cli", lambda: "fake-cli")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)))

    assert kb_import._reindex(tmp_path) is True

    (cmd, kw), = calls
    assert cmd == ["fake-cli", "reindex"]
    assert cli.get_command(None, cmd[1]) is not None, "kb_import calls a command that does not exist"
    assert kw["env"]["GLOBAL_LEARNINGS_PATH"] == str(tmp_path)


def test_rebuild_command_reports_counts(docs, tmp_path, capsys):
    db = tmp_path / "cmd.db"
    c = reflect_db.init_db(db)
    reflect_db.add_learning("cmd entry", content_hash="lrn-cmd-999999", conn=c)
    c.commit()
    reflect_db.close_all()
    _note(docs, "cmd", "lrn-cmd-999999", status="retired")

    assert note_lifecycle.main(["rebuild", "--db", str(db), "--learnings", str(docs.parent)]) == 0

    assert "tombstoned_notes=1 rows_updated=1" in capsys.readouterr().out


# ── review round 1 ──────────────────────────────────────────────────────────


def test_rebuild_after_a_fold_keeps_the_live_learning_live(docs, conn):
    live_uid = okf_profile.new_uid()
    _note(docs, "live-copy", "lrn-shared-123456", uid=live_uid)
    _note(docs, "folded-copy", "lrn-shared-123456", status="superseded", superseded_by=live_uid)
    lid = reflect_db.add_learning("one learning, two copies", content_hash="lrn-shared-123456", conn=conn)

    summary = note_lifecycle.rebuild_lifecycle(conn, docs)

    row = reflect_db.get_learning(lid, conn=conn)
    assert summary["rows_updated"] == 0
    assert row["is_latest"] == 1 and row["status"] != "superseded" and row["superseded_by_learning_id"] is None


def test_retiring_a_learning_tombstones_only_the_note_of_the_known_uid_not_copies_sharing_its_id(docs, conn):
    uid = okf_profile.new_uid()
    meant = _note(docs, "b-meant", "lrn-dup-654321", uid=uid)
    copy_ = _note(docs, "c-copy", "lrn-dup-654321", uid=okf_profile.new_uid())
    lid = reflect_db.add_learning("duplicated", content_hash=uid, artifact_path=str(meant), conn=conn)
    copy_before = copy_.read_bytes()

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert _keys(meant, "status") == {"status": "retired"}
    assert copy_.read_bytes() == copy_before                 # same old id is not an identity


def test_retire_never_follows_superseded_by_to_another_note(docs, conn):
    u_live = okf_profile.new_uid()
    live = _note(docs, "live", "lrn-live-333333", uid=u_live)
    dead = _note(docs, "dead", "lrn-old-111111", uid=okf_profile.new_uid(), status="superseded", superseded_by=u_live)
    lid = reflect_db.add_learning("moved on", content_hash="lrn-old-111111", artifact_path=str(dead), conn=conn)
    live_before = live.read_bytes()

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert live.read_bytes() == live_before                  # the replacing note is never touched
    assert _keys(dead, "status")["status"] == "superseded" and note_lifecycle.pending_count(conn) == 0


# ── concertmaster round 1 ───────────────────────────────────────────────────


def test_retire_ignores_an_artifact_path_outside_the_notes_folder(docs, conn, tmp_path):
    outside = tmp_path / "elsewhere" / "note.md"
    outside.parent.mkdir()
    outside.write_text("---\nid: lrn-out-111111\nuid: " + okf_profile.new_uid() + "\ntitle: out\n---\nbody\n")
    lid = reflect_db.add_learning("outside", content_hash="lrn-out-111111", artifact_path=str(outside), conn=conn)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert "status" not in outside.read_text()
    assert note_lifecycle.pending_count(conn) == 1            # nothing found by a known uid: kept and listed


def test_retire_only_touches_a_note_that_is_the_one_meant(docs, conn):
    other = _note(docs, "other", "lrn-other-222222", uid=okf_profile.new_uid())
    lid = reflect_db.add_learning("meant another", content_hash="lrn-meant-333333", artifact_path=str(other), conn=conn)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert "status" not in other.read_text() and note_lifecycle.pending_count(conn) == 1


def test_a_retirement_whose_note_write_failed_is_kept_and_tried_again(docs, conn, monkeypatch):
    note, lid, _ = _learn(conn, docs, "retry", "lrn-retry-444444", "retry me")
    real = note_lifecycle._write
    monkeypatch.setattr(note_lifecycle, "_write", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only")))

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert "status" not in note.read_text()
    assert note_lifecycle.pending_count(conn) == 1
    monkeypatch.setattr(note_lifecycle, "_write", real)
    assert note_lifecycle.retry_pending(conn, docs) == 1
    assert _keys(note, "status") == {"status": "retired"} and note_lifecycle.pending_count(conn) == 0


def test_rebuild_also_retries_pending_tombstones(docs, conn, monkeypatch):
    note, lid, _ = _learn(conn, docs, "retry2", "lrn-retry-555555", "retry too")
    real = note_lifecycle._write
    monkeypatch.setattr(note_lifecycle, "_write", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only")))
    reflect_db.update_learning_status(lid, "reverted", conn=conn)
    monkeypatch.setattr(note_lifecycle, "_write", real)

    note_lifecycle.rebuild_lifecycle(conn, docs)

    assert _keys(note, "status") == {"status": "retired"}


def test_rebuild_also_matches_rows_by_uid(docs, conn):
    uid = okf_profile.new_uid()
    _note(docs, "byuid", "lrn-note-id-666666", uid=uid, status="retired")
    lid = reflect_db.add_learning("row keyed by uid", content_hash=uid, conn=conn)

    note_lifecycle.rebuild_lifecycle(conn, docs)

    assert reflect_db.get_learning(lid, conn=conn)["is_latest"] == 0


def test_the_plugin_reads_notes_with_the_one_shared_reader():
    assert note_lifecycle.read_keys is okf_profile.read_top_level_keys
    from reflect_kb import note_identity, okf

    assert okf.read_keys.__code__.co_code == okf_profile.read_top_level_keys.__code__.co_code   # vendored twin
    text = '---\n"status": "Retired"  # moved\nsuperseded_by: null\n---\nb\n'
    assert note_lifecycle._is_tombstoned(text) == note_identity.is_tombstoned(note_identity.identity(text)) is True


def test_rebuild_does_not_add_a_table_to_a_db_that_has_no_pending_retirements(docs, conn):
    note_lifecycle.rebuild_lifecycle(conn, docs)

    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "note_tombstone_pending" not in tables


# ── lead review of cm round 1 ───────────────────────────────────────────────


def _pending_row(conn):
    return conn.execute("SELECT learning_id, docs_dir FROM note_tombstone_pending").fetchall()


def test_a_missing_notes_folder_keeps_the_retirement_and_it_acts_only_on_the_folder_it_was_made_for(tmp_path, conn, monkeypatch):
    gone = tmp_path / "later" / "documents"
    monkeypatch.setenv("REFLECT_LEARNINGS_DIR", str(gone))
    uid = okf_profile.new_uid()
    lid = reflect_db.add_learning("folder not there yet", content_hash=uid, conn=conn)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert note_lifecycle.pending_count(conn) == 1
    assert note_lifecycle.retry_pending(conn, tmp_path / "unrelated") == 0       # still missing: kept
    gone.mkdir(parents=True)
    note = _note(gone, "late", "lrn-late-777777", uid=uid)
    elsewhere = tmp_path / "somewhere-else" / "documents"
    elsewhere.mkdir(parents=True)
    other = _note(elsewhere, "late", "lrn-late-777777", uid=uid)
    monkeypatch.setenv("REFLECT_LEARNINGS_DIR", str(elsewhere))                   # env moved on
    assert note_lifecycle.retry_pending(conn) == 0
    assert "status" not in note.read_text() and "status" not in other.read_text()   # set aside, nothing written
    assert note_lifecycle.pending_count(conn) == 1
    monkeypatch.setenv("REFLECT_LEARNINGS_DIR", str(gone))
    assert note_lifecycle.retry_pending(conn) == 1
    assert _keys(note, "status") == {"status": "retired"} and note_lifecycle.pending_count(conn) == 0


def test_a_read_error_keeps_the_retirement(docs, conn, monkeypatch):
    note, lid, _ = _learn(conn, docs, "unreadable", "lrn-read-888888", "read fails")
    monkeypatch.setattr(note_lifecycle, "_is_tombstoned", lambda text: (_ for _ in ()).throw(OSError("EIO")))

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert note_lifecycle.pending_count(conn) == 1
    monkeypatch.undo()
    monkeypatch.setenv("REFLECT_LEARNINGS_DIR", str(docs))
    assert note_lifecycle.retry_pending(conn) == 1 and _keys(note, "status") == {"status": "retired"}


def test_a_replacing_note_without_a_uid_keeps_the_retirement_pending(docs, conn, monkeypatch):
    old, _, _ = _learn(conn, docs, "old", "lrn-old-999999", "use foo")
    new = _note(docs, "new", "lrn-new-aaaaaa")                       # no uid yet: nothing is minted for it
    reflect_db.add_learning("never use foo", content_hash="lrn-new-aaaaaa", artifact_path=str(new), conn=conn)

    assert "status" not in old.read_text()                           # not half-tombstoned without its link
    assert "uid" not in _keys(new, "uid")                            # the replacing note is never written
    assert note_lifecycle.pending_count(conn) == 1
    new_uid = okf_profile.new_uid()
    note_lifecycle._write(new, new.read_text().replace("type: learning", f"type: learning\nuid: {new_uid}", 1))   # migrate-ids did it
    monkeypatch.setenv("REFLECT_LEARNINGS_DIR", str(docs))
    assert note_lifecycle.retry_pending(conn) == 1
    assert _keys(old, "status", "superseded_by") == {"status": "superseded", "superseded_by": new_uid}


def test_a_learning_with_no_note_of_a_known_uid_stays_pending_and_is_listed(docs, conn):
    lid = reflect_db.add_learning("db only", content_hash="lrn-none-bbbbbb", conn=conn)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    (row,) = note_lifecycle.pending_rows(conn, docs)
    assert row["learning_id"] == lid and row["status"] == "retired" and not row["set_aside"]
    assert "known uid" in row["error"]


def test_a_retire_during_a_held_kb_write_lock_is_kept_not_interleaved(docs, conn, monkeypatch):
    import fcntl

    note, lid, _ = _learn(conn, docs, "locked", "lrn-lock-cccccc", "locked out")
    with open(docs.parent / note_lifecycle.LOCK_NAME, "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        monkeypatch.setattr(note_lifecycle, "LOCK_WAIT_S", 0.2)
        reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert "status" not in note.read_text() and note_lifecycle.pending_count(conn) == 1


# ── lead review of cm round 1b ──────────────────────────────────────────────


def test_an_unreadable_note_keeps_the_retirement_instead_of_reporting_no_note(docs, conn, monkeypatch):
    note, lid, _ = _learn(conn, docs, "locked-away", "lrn-unread-111aaa", "unreadable for a moment")
    note.chmod(0)
    try:
        reflect_db.update_learning_status(lid, "reverted", conn=conn)
        assert note_lifecycle.pending_count(conn) == 1
        assert note_lifecycle.retry_pending(conn) == 0 and note_lifecycle.pending_count(conn) == 1
    finally:
        note.chmod(0o644)
    monkeypatch.setenv("REFLECT_LEARNINGS_DIR", str(docs))
    assert note_lifecycle.retry_pending(conn) == 1 and _keys(note, "status") == {"status": "retired"}


def test_an_unreadable_other_note_also_keeps_the_retirement(docs, conn):
    """Found by uid, the unreadable file could be the one meant, so no verdict of "no note" is possible."""
    uid = okf_profile.new_uid()
    _note(docs, "target", "lrn-target-222bbb", uid=uid)
    other = _note(docs, "other", "lrn-other-333ccc")
    lid = reflect_db.add_learning("target", content_hash=uid, conn=conn)
    other.chmod(0)
    try:
        reflect_db.update_learning_status(lid, "reverted", conn=conn)
        assert note_lifecycle.pending_count(conn) == 1
    finally:
        other.chmod(0o644)


def test_an_unreadable_folder_listing_keeps_the_retirement(docs, conn):
    uid = okf_profile.new_uid()
    _note(docs, "inside", "lrn-list-444ddd", uid=uid)
    lid = reflect_db.add_learning("listing fails", content_hash=uid, conn=conn)
    docs.chmod(0o300)                                    # searchable, not listable
    try:
        reflect_db.update_learning_status(lid, "reverted", conn=conn)
        assert note_lifecycle.pending_count(conn) == 1
    finally:
        docs.chmod(0o755)


def test_a_note_that_is_not_utf8_keeps_the_retirement(docs, conn):
    uid = okf_profile.new_uid()
    _note(docs, "fine", "lrn-utf-555eee", uid=uid)
    (docs / "broken.md").write_bytes(b"---\nid: x\n---\n\xff\xfe\n")
    lid = reflect_db.add_learning("bad bytes", content_hash=uid, conn=conn)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert note_lifecycle.pending_count(conn) == 1


def test_the_stored_folder_is_absolute_so_a_retry_from_another_cwd_hits_the_same_kb(tmp_path, conn, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REFLECT_LEARNINGS_DIR", "relative/documents")
    lid = reflect_db.add_learning("relative folder", content_hash="lrn-rel-666fff", conn=conn)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    (row,) = _pending_row(conn)
    assert Path(row[1]).is_absolute() and row[1] == str((tmp_path / "relative" / "documents").resolve())


def test_the_note_is_looked_up_again_under_the_lock(docs, conn, monkeypatch):
    uid = okf_profile.new_uid()
    lid = reflect_db.add_learning("the note shows up while waiting", content_hash=uid, conn=conn)
    real = note_lifecycle._kb_write_lock
    from contextlib import contextmanager

    @contextmanager
    def lock_then_note_appears(folder):
        with real(folder):
            _note(docs, "late", "lrn-late-777ggg", uid=uid)    # written by whoever held the lock before us
            yield

    monkeypatch.setattr(note_lifecycle, "_kb_write_lock", lock_then_note_appears)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert _keys(docs / "late.md", "status") == {"status": "retired"} and note_lifecycle.pending_count(conn) == 0


def test_the_plugin_lock_helper_is_the_engine_one():
    engine = Path(__file__).resolve().parents[2] / "src" / "reflect_kb" / "_filelock.py"
    assert (SCRIPTS / "_filelock.py").read_bytes() == engine.read_bytes(), "re-copy src/reflect_kb/_filelock.py"

# ── concertmaster round 2 ───────────────────────────────────────────────────


def test_a_note_whose_keys_cannot_be_read_keeps_the_retirement_pending(docs, conn):
    uid = okf_profile.new_uid()
    note = docs / "odd.md"
    note.write_text(f"---\nid: lrn-odd-111111\nuid: {uid}\nstatus: [stable]\n---\nbody\n")   # a flow value
    before = note.read_bytes()
    lid = reflect_db.add_learning("odd", content_hash="lrn-odd-111111", artifact_path=str(note), conn=conn)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert note.read_bytes() == before                        # nothing guessed
    (row,) = note_lifecycle.pending_rows(conn, docs)
    assert "cannot be read safely" in row["error"]


def test_a_late_finish_does_not_clear_a_newer_request_for_the_same_learning(docs, conn, monkeypatch):
    note, lid, _ = _learn(conn, docs, "same", "lrn-same-111111", "same request")
    with conn:
        first = note_lifecycle.stage_pending(conn, lid, "retired", None, docs)

    def a_newer_request_lands_during_the_write(c, learning_id, status, superseded_by, folder, *rest, **kw):
        with c:
            note_lifecycle.stage_pending(c, learning_id, "superseded", None, docs)
        return "tombstoned"

    monkeypatch.setattr(note_lifecycle, "tombstone_learning", a_newer_request_lands_during_the_write)

    note_lifecycle.finish_pending(conn, lid, first)

    (row,) = note_lifecycle.pending_rows(conn, docs)
    assert row["status"] == "superseded"                      # the old request did not erase the new one


def test_a_database_that_came_with_a_foreign_folder_in_a_pending_row_never_writes_there(tmp_path, docs, conn):
    foreign = tmp_path / "other-kb" / "documents"
    foreign.mkdir(parents=True)
    uid = okf_profile.new_uid()
    theirs = _note(foreign, "theirs", "lrn-foreign-111111", uid=uid)
    mine = _note(docs, "mine", "lrn-foreign-111111", uid=uid)
    lid = reflect_db.add_learning("restored", content_hash=uid, conn=conn)
    with conn:
        conn.execute("UPDATE learnings SET status = 'reverted', is_latest = 0 WHERE id = ?", (lid,))
        note_lifecycle.stage_pending(conn, lid, "retired", None, foreign)

    assert note_lifecycle.retry_pending(conn, docs) == 0 and note_lifecycle.rebuild_lifecycle(conn, docs)["pending"] == 1

    assert "status" not in theirs.read_text() and "status" not in mine.read_text()
    (row,) = note_lifecycle.pending_rows(conn, docs)
    assert row["set_aside"] is True
    assert note_lifecycle.rebind_pending(conn, docs) == 1      # the owner's explicit choice
    assert note_lifecycle.retry_pending(conn, docs) == 1
    assert _keys(mine, "status") == {"status": "retired"} and "status" not in theirs.read_text()


def test_the_pending_command_lists_what_is_waiting(docs, tmp_path, capsys):
    db = tmp_path / "list.db"
    c = reflect_db.init_db(db)
    lid = reflect_db.add_learning("no note", content_hash="lrn-list-111111", conn=c)
    reflect_db.update_learning_status(lid, "reverted", conn=c)
    reflect_db.close_all()

    assert note_lifecycle.main(["pending", "--db", str(db), "--learnings", str(docs.parent)]) == 0

    out = capsys.readouterr().out
    assert out.startswith("pending=1") and lid in out and "known uid" in out


_KILLED_RETIRE = textwrap.dedent('''
    import os, signal, sys
    sys.path.insert(0, sys.argv[1])
    import note_lifecycle, okf_profile, reflect_db
    from pathlib import Path
    db, docs, where = Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
    die = lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)
    conn = reflect_db.init_db(db)

    def learn(name, title):
        uid = okf_profile.new_uid()
        note = docs / (name + ".md")
        note.write_text(f"---\\ntype: learning\\nid: lrn-{name}\\nuid: {uid}\\ntitle: {title}\\n---\\n\\nbody\\n")
        return reflect_db.add_learning(title, content_hash=f"lrn-{name}", artifact_path=str(note), conn=conn)

    if where.startswith("contradiction"):
        old = learn("old", "use foo")
        conn.commit()
        print(old, flush=True)
        note_lifecycle.tombstone_learning = die
        learn("new", "never use foo")
    else:
        lid = learn("kill", "kill me")
        conn.commit()
        print(lid, flush=True)
        if where == "status-before-note":
            note_lifecycle.tombstone_learning = die
        else:
            note_lifecycle.os.replace = die
        reflect_db.update_learning_status(lid, "reverted", conn=conn)
''')


@pytest.mark.parametrize("where,note_name", [
    ("status-before-note", "kill"),
    ("status-mid-write", "kill"),
    ("contradiction-before-note", "old"),
], ids=lambda v: v)
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links and signals")
def test_a_process_killed_with_sigkill_between_the_database_and_the_note_loses_no_retirement(tmp_path, where, note_name):
    docs = tmp_path / "kb" / "documents"
    docs.mkdir(parents=True)
    db = tmp_path / "reflect.db"
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "REFLECT_LEARNINGS_DIR": str(docs),
           "REFLECT_STATE_DIR": str(tmp_path / "state")}

    proc = subprocess.run([sys.executable, "-c", _KILLED_RETIRE, str(SCRIPTS), str(db), str(docs), where],
                          capture_output=True, text=True, env=env, timeout=120)

    assert proc.returncode == -9, (proc.returncode, proc.stderr[-800:])
    lid = proc.stdout.split()[0]
    conn = reflect_db.init_db(db)
    try:
        row = reflect_db.get_learning(lid, conn=conn)
        assert row["is_latest"] == 0 or row["status"] == "reverted"        # the DB side committed
        assert "status" not in (docs / f"{note_name}.md").read_text()       # the note side never ran
        assert note_lifecycle.pending_count(conn) == 1                     # and the retirement was not lost
        assert note_lifecycle.retry_pending(conn, docs) == 1
        assert "status" in _keys(docs / f"{note_name}.md", "status") and note_lifecycle.pending_count(conn) == 0
    finally:
        reflect_db.close_all()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links and signals")
def test_write_never_goes_through_a_link_planted_at_a_predictable_name(tmp_path):
    note = tmp_path / "n.md"
    note.write_text("---\nuid: x\n---\nbody\n")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    for guess in (f".{note.name}.{os.getpid()}.tmp", f".{note.name}.tmp"):
        (tmp_path / guess).symlink_to(victim)

    note_lifecycle._write(note, "---\nuid: y\n---\nnew\n")

    assert victim.read_text() == "keep me" and "new" in note.read_text()
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".n.md.") and not p.is_symlink()] == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links and signals")
def test_the_lock_belongs_to_the_resolved_folder(tmp_path):
    real = tmp_path / "real-kb" / "documents"
    real.mkdir(parents=True)
    alias = tmp_path / "alias-kb"
    alias.mkdir()
    (alias / "documents").symlink_to(real, target_is_directory=True)

    assert note_lifecycle.lock_path(alias / "documents") == note_lifecycle.lock_path(real)
    assert note_lifecycle.lock_path(real).parent == real.parent.resolve()


# ── lead round 3 ────────────────────────────────────────────────────────────


def test_a_pending_retirement_of_a_learning_that_was_approved_again_writes_nothing(docs, conn, monkeypatch):
    note, lid, _ = _learn(conn, docs, "revived", "lrn-revived-111111", "revived")
    real = note_lifecycle._write
    monkeypatch.setattr(note_lifecycle, "_write", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only")))
    reflect_db.update_learning_status(lid, "reverted", conn=conn)
    assert note_lifecycle.pending_count(conn) == 1
    monkeypatch.setattr(note_lifecycle, "_write", real)
    reflect_db.update_learning_status(lid, "approved", conn=conn)        # the owner changed their mind

    note_lifecycle.retry_pending(conn, docs)

    assert "status" not in note.read_text() and note_lifecycle.pending_count(conn) == 0


def test_a_failed_staging_step_aborts_the_retirement_instead_of_losing_it(docs, conn, monkeypatch):
    note, lid, _ = _learn(conn, docs, "stage-fail", "lrn-stage-111111", "stage fails")
    before = reflect_db.get_learning(lid, conn=conn)["status"]

    def boom(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(note_lifecycle, "stage_pending", boom)

    with pytest.raises(sqlite3.Error):
        reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert reflect_db.get_learning(lid, conn=conn)["status"] == before    # rolled back: nothing half done
    assert "status" not in note.read_text()


def test_an_unresolvable_row_is_not_retried_until_the_folder_changes_and_takes_no_lock(docs, conn, monkeypatch):
    uid = okf_profile.new_uid()
    lid = reflect_db.add_learning("no note yet", content_hash=uid, conn=conn)
    reflect_db.update_learning_status(lid, "reverted", conn=conn)
    assert note_lifecycle.pending_count(conn) == 1
    locks = []
    real = note_lifecycle._kb_write_lock

    from contextlib import contextmanager

    @contextmanager
    def counting(folder):
        locks.append(folder)
        with real(folder):
            yield

    monkeypatch.setattr(note_lifecycle, "_kb_write_lock", counting)

    assert note_lifecycle.retry_pending(conn, docs) == 0                  # one look: still nothing
    first = len(locks)
    assert note_lifecycle.retry_pending(conn, docs) == 0 and note_lifecycle.retry_pending(conn, docs) == 0
    assert len(locks) == first                                            # nothing changed: no more lock, no reread

    note = _note(docs, "arrives", "lrn-arrives-111111", uid=uid)          # the folder changed
    assert note_lifecycle.retry_pending(conn, docs) == 1
    assert _keys(note, "status") == {"status": "retired"}


def test_the_owner_can_drop_a_pending_retirement(docs, conn, tmp_path, capsys):
    db = tmp_path / "drop.db"
    c = reflect_db.init_db(db)
    lid = reflect_db.add_learning("never gets a note", content_hash="lrn-drop-111111", conn=c)
    reflect_db.update_learning_status(lid, "reverted", conn=c)
    reflect_db.close_all()
    args = ["--db", str(db), "--learnings", str(docs.parent)]
    assert note_lifecycle.main(["pending", *args]) == 0 and "pending=1" in capsys.readouterr().out

    assert note_lifecycle.main(["pending", *args, "--drop", lid]) == 0

    assert "dropped=1" in capsys.readouterr().out
    assert note_lifecycle.main(["pending", *args]) == 0 and "pending=0" in capsys.readouterr().out


def test_a_row_without_a_stored_folder_uses_the_folder_it_is_retried_in(tmp_path, conn, monkeypatch):
    here = tmp_path / "here" / "documents"
    elsewhere = tmp_path / "elsewhere" / "documents"
    here.mkdir(parents=True)
    elsewhere.mkdir(parents=True)
    monkeypatch.setenv("REFLECT_LEARNINGS_DIR", str(elsewhere))           # the process env points somewhere else
    note, lid, _ = _learn(conn, here, "bare", "lrn-bare-111111", "bare row")
    with conn:
        conn.execute("UPDATE learnings SET status = 'reverted', is_latest = 0 WHERE id = ?", (lid,))
        note_lifecycle.stage_pending(conn, lid, "retired", None, here)
        conn.execute("UPDATE note_tombstone_pending SET docs_dir = ''")

    assert note_lifecycle.retry_pending(conn, here) == 1

    assert _keys(note, "status") == {"status": "retired"}


# ── concertmaster final list ────────────────────────────────────────────────


def test_a_legacy_id_shared_by_two_notes_never_binds_a_row_to_either(docs, conn):
    first = _note(docs, "first", "lrn-shared-777777", uid=okf_profile.new_uid())
    second = _note(docs, "second", "lrn-shared-777777", uid=okf_profile.new_uid())
    lid = reflect_db.add_learning("shared", content_hash="lrn-shared-777777", artifact_path=str(first), conn=conn)
    before = (first.read_bytes(), second.read_bytes())

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert (first.read_bytes(), second.read_bytes()) == before         # exactly one match is needed
    (row,) = note_lifecycle.pending_rows(conn, docs)
    assert "carry" in row["error"]


def test_a_retirement_stays_bound_to_the_note_it_was_made_for(docs, conn, monkeypatch):
    note, lid, bound_uid = _learn(conn, docs, "bound", "lrn-bound-111111", "bound")
    real = note_lifecycle._write
    monkeypatch.setattr(note_lifecycle, "_write", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only")))
    reflect_db.update_learning_status(lid, "reverted", conn=conn)
    monkeypatch.setattr(note_lifecycle, "_write", real)
    other_uid = okf_profile.new_uid()
    note_lifecycle._write(note, f"---\ntype: learning\nid: lrn-bound-111111\nuid: {other_uid}\ntitle: bound\n---\n\nanother note\n")

    note_lifecycle.retry_pending(conn, docs, force=True)

    assert "status" not in note.read_text()                            # a different note at the path is not retired
    assert note_lifecycle.pending_count(conn) == 1


def test_the_request_and_the_status_are_read_inside_the_lock_that_approval_waits_on(docs, conn, tmp_path, monkeypatch):
    note, lid, _ = _learn(conn, docs, "race", "lrn-race-111111", "race")
    with conn:
        conn.execute("UPDATE learnings SET status = 'reverted', is_latest = 0 WHERE id = ?", (lid,))
        request = note_lifecycle.stage_pending(conn, lid, "retired", None, docs)
    seen = {}
    real = note_lifecycle.tombstone

    def approval_tries_to_get_in(path, status, superseded_by=None):
        other = sqlite3.connect(tmp_path / "reflect.db", timeout=0.3)
        try:
            other.execute("UPDATE learnings SET status = 'approved' WHERE id = ?", (lid,))
            other.commit()
            seen["approval_got_in"] = True
        except sqlite3.OperationalError:
            seen["approval_got_in"] = False
        finally:
            other.close()
        return real(path, status, superseded_by)

    monkeypatch.setattr(note_lifecycle, "tombstone", approval_tries_to_get_in)

    assert note_lifecycle.finish_pending(conn, lid, request, docs) is True

    assert seen["approval_got_in"] is False                            # no approval between the check and the write


def test_rebuild_links_a_successor_only_through_a_unique_uid(docs, conn):
    succ_uid = okf_profile.new_uid()
    _note(docs, "succ", "lrn-succ-111111", uid=succ_uid)
    _note(docs, "old", "lrn-oldie-111111", status="superseded", superseded_by=succ_uid)
    reflect_db.add_learning("alpha topic words", content_hash="lrn-succ-111111", conn=conn)
    reflect_db.add_learning("completely different beta", content_hash="lrn-succ-111111", conn=conn)   # two rows, one hash
    old = reflect_db.add_learning("the older gamma entry", content_hash="lrn-oldie-111111", conn=conn)

    summary = note_lifecycle.rebuild_lifecycle(conn, docs)

    row = reflect_db.get_learning(old, conn=conn)
    assert row["is_latest"] == 1 and row["superseded_by_learning_id"] is None      # ambiguous: left as it is
    assert summary["rows_ambiguous"] == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links")
def test_a_symlinked_note_is_never_turned_into_a_regular_file_by_a_retirement(docs, conn, tmp_path):
    uid = okf_profile.new_uid()
    target = _note(tmp_path, "target", "lrn-link-111111", uid=uid)
    (docs / "link.md").symlink_to(target)
    lid = reflect_db.add_learning("through a link", content_hash=uid, conn=conn)
    before = target.read_bytes()

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert (docs / "link.md").is_symlink() and target.read_bytes() == before
    assert note_lifecycle.pending_count(conn) == 1


def _spy_syncs(monkeypatch, module):
    events = []
    real_replace, real_fsync, real_link = os.replace, os.fsync, os.link

    def fsync(fd):
        events.append("dirsync" if stat.S_ISDIR(os.fstat(fd).st_mode) else "filesync")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", lambda *a, **k: (events.append("replace"), real_replace(*a, **k))[1])
    monkeypatch.setattr(os, "link", lambda *a, **k: (events.append("link"), real_link(*a, **k))[1])
    return events


@pytest.mark.skipif(sys.platform == "win32", reason="a directory cannot be opened for fsync")
def test_the_folder_is_synced_after_the_rename_before_the_request_is_cleared(tmp_path, monkeypatch):
    note = tmp_path / "n.md"
    note.write_text("---\nuid: x\n---\nbody\n")
    events = _spy_syncs(monkeypatch, note_lifecycle)

    note_lifecycle._write(note, "---\nuid: y\n---\nnew\n")

    assert "dirsync" in events and events.index("dirsync") > events.index("replace")


def test_a_note_edited_during_the_write_is_not_overwritten_and_the_retirement_stays_pending(docs, conn, monkeypatch):
    note, lid, _ = _learn(conn, docs, "edited", "lrn-edited-111111", "edited")
    real_copymode = note_lifecycle.shutil.copymode

    def editor_saves_now(src, dst):
        real_copymode(src, dst)
        note.write_text(note.read_text() + "\nan editor's line\n")

    monkeypatch.setattr(note_lifecycle.shutil, "copymode", editor_saves_now)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert "an editor's line" in note.read_text() and "status" not in _keys(note, "status")
    assert note_lifecycle.pending_count(conn) == 1


# ── codex round 1 ───────────────────────────────────────────────────────────


def test_codex1_a_drained_learning_is_recorded_with_the_uid_so_its_retirement_finds_the_note(docs, conn, tmp_path, monkeypatch):
    import stat as stat_mod
    import drain_extract

    kb_home = docs.parent
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(kb_home))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setattr(reflect_db, "get_conn", lambda *a, **k: conn)   # the drain writes to this DB, whatever ran before
    wrapper = tmp_path / "reflect-wrapper"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} -c 'from reflect_kb.cli.learnings_cli import cli; cli()' \"$@\"\n")
    wrapper.chmod(wrapper.stat().st_mode | stat_mod.S_IXUSR)
    learning = {"title": "Pin the engine version", "category": "ops", "key_insight": "k", "rule": "Always pin",
                "problem": "p", "fix": "f", "body": "## Problem\nfirst"}

    ok, warn = drain_extract.execute_create(learning, source_path="s", session_id="s1", reflect_bin=str(wrapper))
    assert ok, warn
    ok, warn = drain_extract.execute_create({**learning, "body": "## Problem\nsecond"}, source_path="s",
                                            session_id="s2", reflect_bin=str(wrapper))   # a re-drain adopts the uid
    assert ok, warn

    (note,) = list(docs.glob("*.md"))
    uid = _keys(note, "uid")["uid"]
    c = conn
    rows = c.execute("SELECT id, content_hash, artifact_path FROM learnings").fetchall()
    assert rows and all(r[1] == uid and Path(r[2]).resolve() == note.resolve() for r in rows)
    reflect_db.update_learning_status(rows[0][0], "reverted", conn=c)
    assert _keys(note, "status") == {"status": "retired"} and note_lifecycle.pending_count(c) == 0


def test_codex2_a_uid_carried_by_two_notes_keeps_the_retirement_pending(docs, conn):
    uid = okf_profile.new_uid()
    a = _note(docs, "a-copy", "lrn-twin-111111", uid=uid)
    b = _note(docs, "b-copy", "lrn-twin-111111", uid=uid)
    lid = reflect_db.add_learning("twin", content_hash=uid, conn=conn)
    before = (a.read_bytes(), b.read_bytes())

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert (a.read_bytes(), b.read_bytes()) == before
    (row,) = note_lifecycle.pending_rows(conn, docs)
    assert "several notes" in row["error"]


def test_codex7_reindex_gets_an_absolute_path_for_a_relative_import_target(tmp_path, monkeypatch):
    import identity_env

    calls = []
    monkeypatch.setattr(identity_env, "find_cli", lambda: "fake-cli")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "restored").mkdir()

    assert kb_import._reindex(Path("restored")) is True

    (cmd, kw), = calls
    assert kw["env"]["GLOBAL_LEARNINGS_PATH"] == str((tmp_path / "restored").resolve())
    assert Path(kw["cwd"]).is_absolute()


# ── codex round 2 ───────────────────────────────────────────────────────────


def _drain_wrapper(tmp_path, monkeypatch, docs, conn):
    import stat as stat_mod

    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(docs.parent))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(exist_ok=True)
    monkeypatch.setattr(reflect_db, "get_conn", lambda *a, **k: conn)
    wrapper = tmp_path / "reflect-wrapper"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} -c 'from reflect_kb.cli.learnings_cli import cli; cli()' \"$@\"\n")
    wrapper.chmod(wrapper.stat().st_mode | stat_mod.S_IXUSR)
    return str(wrapper)


_FAKE = "01BX5ZZKBKACTAV9WEVGEMMVRZ"


@pytest.mark.parametrize("env,title", [
    ({}, "x" * 70 + " uid: " + _FAKE),                 # the title wraps and a line starts with "uid: <ulid>"
    ({"COLUMNS": "20"}, "Narrow terminal title"),      # the uid itself splits across lines
    ({"FORCE_COLOR": "1"}, "Colourful title"),         # an escape code sits before "uid:"
], ids=["wrapping title", "narrow columns", "forced colour"])
def test_codex2_1_the_drain_binds_the_row_to_the_stored_note_whatever_the_terminal_does(
        docs, conn, tmp_path, monkeypatch, env, title):
    import drain_extract

    for k, v in env.items():
        monkeypatch.setenv(k, v)
    wrapper = _drain_wrapper(tmp_path, monkeypatch, docs, conn)
    learning = {"title": title, "category": "ops", "key_insight": "k", "rule": "Always",
                "problem": "p", "fix": "f", "body": "## Problem\nfirst"}

    ok, warn = drain_extract.execute_create(learning, source_path="s", session_id="s1", reflect_bin=wrapper)

    assert ok, warn
    (note,) = list(docs.glob("*.md"))
    uid = _keys(note, "uid")["uid"]
    (row,) = conn.execute("SELECT id, content_hash, artifact_path FROM learnings").fetchall()
    assert row[1] == uid and Path(row[2]).resolve() == note.resolve()
    reflect_db.update_learning_status(row[0], "reverted", conn=conn)
    assert _keys(note, "status") == {"status": "retired"} and note_lifecycle.pending_count(conn) == 0


def test_codex2_1_a_cli_that_reports_no_note_fails_loudly_and_records_no_legacy_row(docs, conn, tmp_path, monkeypatch):
    import drain_extract
    import stat as stat_mod

    monkeypatch.setattr(reflect_db, "get_conn", lambda *a, **k: conn)
    silent = tmp_path / "reflect-silent"
    silent.write_text("#!/bin/sh\nexit 0\n")
    silent.chmod(silent.stat().st_mode | stat_mod.S_IXUSR)

    ok, warn = drain_extract.execute_create({"title": "T", "category": "c", "key_insight": "k", "rule": "r"},
                                            source_path="s", session_id="s", reflect_bin=str(silent))

    assert ok is False and "did not report" in warn
    assert conn.execute("SELECT COUNT(*) FROM learnings").fetchone()[0] == 0     # no legacy-id row


def test_codex2_2_a_copied_drained_note_keeps_the_retirement_pending_even_through_artifact_path(docs, conn):
    uid = okf_profile.new_uid()
    note = _note(docs, "orig", "lrn-orig-111111", uid=uid)
    lid = reflect_db.add_learning("orig", content_hash=uid, artifact_path=str(note), conn=conn)   # bound by uid
    copy_ = docs / "copy.md"
    copy_.write_bytes(note.read_bytes())               # copied before the retirement: two notes, one uid
    before = (note.read_bytes(), copy_.read_bytes())

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert (note.read_bytes(), copy_.read_bytes()) == before        # neither is tombstoned
    (row,) = note_lifecycle.pending_rows(conn, docs)
    assert "several notes" in row["error"]
