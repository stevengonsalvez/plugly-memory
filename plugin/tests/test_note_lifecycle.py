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
