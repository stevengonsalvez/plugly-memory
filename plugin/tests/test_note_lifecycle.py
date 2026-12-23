"""Tombstones in notes, DB lifecycle rebuilt from notes, and the kb_import reindex call."""

from __future__ import annotations

import subprocess
import sys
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


def test_retiring_a_learning_writes_a_tombstone_and_keeps_the_note(docs, conn):
    note = _note(docs, "retire-me", "lrn-retire-aaaaaa")
    lid = reflect_db.add_learning("retire me", content_hash="lrn-retire-aaaaaa", conn=conn)

    reflect_db.update_learning_status(lid, "reverted", revert_reason="wrong", conn=conn)

    assert note.exists() and _keys(note, "status") == {"status": "retired"}
    assert "body" in note.read_text()


def test_a_contradiction_supersedes_the_older_note_by_the_uid_of_the_newer(docs, conn):
    old = _note(docs, "old", "lrn-old-aaaaaa")
    new = _note(docs, "new", "lrn-new-bbbbbb")          # no uid yet
    reflect_db.add_learning("use foo", content_hash="lrn-old-aaaaaa", conn=conn)

    reflect_db.add_learning("never use foo", content_hash="lrn-new-bbbbbb", conn=conn)

    new_uid = _keys(new, "uid")["uid"]
    assert okf_profile.is_uid(new_uid)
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


def test_retiring_a_learning_tombstones_every_live_copy_and_keeps_dead_ones(docs, conn):
    dead = _note(docs, "a-dead", "lrn-dup-654321", status="superseded", superseded_by=okf_profile.new_uid())
    live1 = _note(docs, "b-live", "lrn-dup-654321")
    live2 = _note(docs, "c-live", "lrn-dup-654321")
    lid = reflect_db.add_learning("duplicated", content_hash="lrn-dup-654321", conn=conn)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert _keys(live1, "status") == {"status": "retired"}
    assert _keys(live2, "status") == {"status": "retired"}
    assert _keys(dead, "status")["status"] == "superseded"


def test_retire_through_an_artifact_path_on_a_superseded_copy_retires_the_live_note(docs, conn):
    u_mid, u_live = okf_profile.new_uid(), okf_profile.new_uid()
    dead = _note(docs, "dead", "lrn-old-111111", status="superseded", superseded_by=u_mid)
    _note(docs, "mid", "lrn-mid-222222", uid=u_mid, status="superseded", superseded_by=u_live)
    live = _note(docs, "live", "lrn-live-333333", uid=u_live)
    lid = reflect_db.add_learning("moved on", content_hash="lrn-old-111111", artifact_path=str(dead), conn=conn)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert _keys(live, "status") == {"status": "retired"}
    assert _keys(dead, "status")["status"] == "superseded"


# ── concertmaster round 1 ───────────────────────────────────────────────────


def test_retire_ignores_an_artifact_path_outside_the_notes_folder(docs, conn, tmp_path):
    outside = tmp_path / "elsewhere" / "note.md"
    outside.parent.mkdir()
    outside.write_text("---\nid: lrn-out-111111\ntitle: out\n---\nbody\n")
    lid = reflect_db.add_learning("outside", content_hash="lrn-out-111111", artifact_path=str(outside), conn=conn)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert "status" not in outside.read_text()


def test_retire_only_touches_a_note_that_is_the_one_meant(docs, conn):
    other = _note(docs, "other", "lrn-other-222222")
    lid = reflect_db.add_learning("meant another", content_hash="lrn-meant-333333", artifact_path=str(other), conn=conn)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert "status" not in other.read_text()


def test_a_retirement_whose_note_write_failed_is_kept_and_tried_again(docs, conn, monkeypatch):
    note = _note(docs, "retry", "lrn-retry-444444")
    lid = reflect_db.add_learning("retry me", content_hash="lrn-retry-444444", conn=conn)
    real = note_lifecycle._write
    monkeypatch.setattr(note_lifecycle, "_write", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only")))

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert "status" not in note.read_text()
    assert note_lifecycle.pending_count(conn) == 1
    monkeypatch.setattr(note_lifecycle, "_write", real)
    assert note_lifecycle.retry_pending(conn, docs) == 1
    assert _keys(note, "status") == {"status": "retired"} and note_lifecycle.pending_count(conn) == 0


def test_rebuild_also_retries_pending_tombstones(docs, conn, monkeypatch):
    note = _note(docs, "retry2", "lrn-retry-555555")
    lid = reflect_db.add_learning("retry too", content_hash="lrn-retry-555555", conn=conn)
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


def test_the_status_readers_agree_on_every_note_shape():
    sys_path = str(SCRIPTS)
    assert sys_path in sys.path
    from reflect_kb import note_identity

    shapes = [
        "---\nstatus: superseded\nsuperseded_by: 01ARZ3NDEKTSV4RRFFQ69G5FAV\n---\nb\n",
        '---\nstatus: "retired"\n---\nb\n',
        "---\nstatus: stable\nsuperseded_by: null\n---\nb\n",
        "---\nstatus: Superseded  # moved\n---\nb\n",
        "---\ntitle: x\n---\nb\n",
        "---\nstatus: stable\nsuperseded_by: ''\n---\nb\n",
    ]
    for text in shapes:
        assert note_lifecycle._is_tombstoned(text) == note_identity.is_tombstoned(note_identity.parse(text)), text


def test_rebuild_does_not_add_a_table_to_a_db_that_has_no_pending_retirements(docs, conn):
    note_lifecycle.rebuild_lifecycle(conn, docs)

    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "note_tombstone_pending" not in tables


# ── lead review of cm round 1 ───────────────────────────────────────────────


def _pending_row(conn):
    return conn.execute("SELECT learning_id, docs_dir FROM note_tombstone_pending").fetchall()


def test_a_missing_notes_folder_keeps_the_retirement_and_retry_uses_the_folder_it_was_made_for(tmp_path, conn, monkeypatch):
    gone = tmp_path / "later" / "documents"
    monkeypatch.setenv("REFLECT_LEARNINGS_DIR", str(gone))
    lid = reflect_db.add_learning("folder not there yet", content_hash="lrn-late-777777", conn=conn)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert note_lifecycle.pending_count(conn) == 1
    assert note_lifecycle.retry_pending(conn, tmp_path / "unrelated") == 0       # still missing: kept
    assert note_lifecycle.pending_count(conn) == 1
    gone.mkdir(parents=True)
    note = _note(gone, "late", "lrn-late-777777")
    monkeypatch.setenv("REFLECT_LEARNINGS_DIR", str(tmp_path / "somewhere-else"))   # env moved on
    assert note_lifecycle.retry_pending(conn) == 1
    assert _keys(note, "status") == {"status": "retired"} and note_lifecycle.pending_count(conn) == 0


def test_a_read_error_keeps_the_retirement(docs, conn, monkeypatch):
    note = _note(docs, "unreadable", "lrn-read-888888")
    lid = reflect_db.add_learning("read fails", content_hash="lrn-read-888888", conn=conn)
    monkeypatch.setattr(note_lifecycle, "_is_tombstoned", lambda text: (_ for _ in ()).throw(OSError("EIO")))

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert note_lifecycle.pending_count(conn) == 1
    monkeypatch.undo()
    monkeypatch.setenv("REFLECT_LEARNINGS_DIR", str(docs))
    assert note_lifecycle.retry_pending(conn) == 1 and _keys(note, "status") == {"status": "retired"}


def test_a_failed_uid_write_on_the_replacing_note_keeps_the_retirement(docs, conn, monkeypatch):
    old = _note(docs, "old", "lrn-old-999999")
    new = _note(docs, "new", "lrn-new-aaaaaa")                       # no uid yet
    reflect_db.add_learning("use foo", content_hash="lrn-old-999999", conn=conn)
    monkeypatch.setattr(note_lifecycle, "ensure_uid", lambda path: None)

    reflect_db.add_learning("never use foo", content_hash="lrn-new-aaaaaa", conn=conn)

    assert "status" not in old.read_text()                           # not half-tombstoned without its link
    assert note_lifecycle.pending_count(conn) == 1
    monkeypatch.undo()
    monkeypatch.setenv("REFLECT_LEARNINGS_DIR", str(docs))
    assert note_lifecycle.retry_pending(conn) == 1
    assert _keys(old, "status")["status"] == "superseded" and okf_profile.is_uid(_keys(new, "uid")["uid"])


def test_a_note_that_does_not_exist_is_done_not_kept(docs, conn):
    lid = reflect_db.add_learning("db only", content_hash="lrn-none-bbbbbb", conn=conn)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert note_lifecycle.pending_count(conn) == 0


def test_a_retire_during_a_held_kb_write_lock_is_kept_not_interleaved(docs, conn, monkeypatch):
    import fcntl

    note = _note(docs, "locked", "lrn-lock-cccccc")
    lid = reflect_db.add_learning("locked out", content_hash="lrn-lock-cccccc", conn=conn)
    with open(docs.parent / note_lifecycle.LOCK_NAME, "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        monkeypatch.setattr(note_lifecycle, "LOCK_WAIT_S", 0.2)
        reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert "status" not in note.read_text() and note_lifecycle.pending_count(conn) == 1


def test_resolve_live_reads_status_like_every_other_reader(docs):
    live = _note(docs, "live", "lrn-live-dddddd", uid=(u := okf_profile.new_uid()))
    shapes = {
        "Superseded": ("status: Superseded", True),
        "quoted": ('status: "retired"', True),
        "comment": ("status: superseded  # moved", True),
        "null link": ("superseded_by: null", False),
        "stable": ("status: stable", False),
    }
    for name, (line, dead) in shapes.items():
        path = docs / f"shape-{name.replace(' ', '-')}.md"
        link = f"superseded_by: {u}\n" if dead else ""
        path.write_text(f"---\nid: lrn-shape-{name[:3]}\n{line}\n{link}---\nb\n")
        expected = live if dead else path
        assert note_lifecycle.resolve_live(docs, path) == expected, name


def test_resolve_live_does_not_stop_at_a_status_only_tombstone(docs):
    u_mid = okf_profile.new_uid()
    start = _note(docs, "start", "lrn-start-eeeeee", status="superseded", superseded_by=u_mid)
    _note(docs, "mid", "lrn-mid-ffffff", uid=u_mid, status="Superseded")        # dead, no link onward

    assert note_lifecycle.resolve_live(docs, start) == start                    # a dead end, not the dead middle note


# ── lead review of cm round 1b ──────────────────────────────────────────────


def test_an_unreadable_note_keeps_the_retirement_instead_of_reporting_no_note(docs, conn, monkeypatch):
    note = _note(docs, "locked-away", "lrn-unread-111aaa")
    lid = reflect_db.add_learning("unreadable for a moment", content_hash="lrn-unread-111aaa", conn=conn)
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
    """The unreadable file could be the one meant, so no verdict of "no note" is possible."""
    _note(docs, "target", "lrn-target-222bbb")
    other = _note(docs, "other", "lrn-other-333ccc")
    lid = reflect_db.add_learning("target", content_hash="lrn-target-222bbb", conn=conn)
    other.chmod(0)
    try:
        reflect_db.update_learning_status(lid, "reverted", conn=conn)
        assert note_lifecycle.pending_count(conn) == 1
    finally:
        other.chmod(0o644)


def test_an_unreadable_folder_listing_keeps_the_retirement(docs, conn):
    _note(docs, "inside", "lrn-list-444ddd")
    lid = reflect_db.add_learning("listing fails", content_hash="lrn-list-444ddd", conn=conn)
    docs.chmod(0o300)                                    # searchable, not listable
    try:
        reflect_db.update_learning_status(lid, "reverted", conn=conn)
        assert note_lifecycle.pending_count(conn) == 1
    finally:
        docs.chmod(0o755)


def test_a_note_that_is_not_utf8_keeps_the_retirement(docs, conn):
    _note(docs, "fine", "lrn-utf-555eee")
    (docs / "broken.md").write_bytes(b"---\nid: x\n---\n\xff\xfe\n")
    lid = reflect_db.add_learning("bad bytes", content_hash="lrn-utf-555eee", conn=conn)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert note_lifecycle.pending_count(conn) == 1


def test_the_stored_folder_is_absolute_so_a_retry_from_another_cwd_hits_the_same_kb(tmp_path, conn, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REFLECT_LEARNINGS_DIR", "relative/documents")
    lid = reflect_db.add_learning("relative folder", content_hash="lrn-rel-666fff", conn=conn)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    (row,) = _pending_row(conn)
    assert Path(row[1]).is_absolute() and row[1] == str((tmp_path / "relative" / "documents").resolve())


def test_the_notes_are_picked_again_under_the_lock(docs, conn, monkeypatch):
    first = _note(docs, "first", "lrn-late-777ggg")
    lid = reflect_db.add_learning("a copy shows up while waiting", content_hash="lrn-late-777ggg", conn=conn)
    real = note_lifecycle._kb_write_lock
    from contextlib import contextmanager

    @contextmanager
    def lock_then_copy_appears(folder):
        with real(folder):
            _note(docs, "late-copy", "lrn-late-777ggg")        # written by someone holding the lock before us
            yield

    monkeypatch.setattr(note_lifecycle, "_kb_write_lock", lock_then_copy_appears)

    reflect_db.update_learning_status(lid, "reverted", conn=conn)

    assert _keys(first, "status") == {"status": "retired"}
    assert _keys(docs / "late-copy.md", "status") == {"status": "retired"}


def test_the_plugin_lock_helper_is_the_engine_one():
    engine = Path(__file__).resolve().parents[2] / "src" / "reflect_kb" / "_filelock.py"
    assert (SCRIPTS / "_filelock.py").read_bytes() == engine.read_bytes(), "re-copy src/reflect_kb/_filelock.py"
