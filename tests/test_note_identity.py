"""Stable note ids: uid on every write path, edit in place, tombstones, migration.

Every test runs on a throwaway KB (GLOBAL_LEARNINGS_PATH + HOME under tmp_path).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from reflect_kb import note_identity, okf
from reflect_kb.cli import learnings_cli
from reflect_kb.cli.learnings_cli import cli, generate_document_id
from reflect_kb.fleet import importer as importer_mod

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "plugin" / "scripts"
FIXTURES = Path(__file__).parent / "fixtures" / "fleet"
STEM = re.compile(r"^[a-z0-9-]+-[0-9a-hjkmnp-tv-z]{8}$")


@pytest.fixture
def kb(tmp_path, monkeypatch):
    home = tmp_path / "home"
    root = tmp_path / "kb"
    (root / "documents").mkdir(parents=True)
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(root))
    monkeypatch.setenv("REFLECT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("REFLECT_LEARNINGS_DIR", raising=False)
    monkeypatch.delenv("PLUGLY_MEMORY_LEARNINGS_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(learnings_cli, "DEFAULT_REPO_PATH", home / ".learnings")
    monkeypatch.setattr(learnings_cli, "_sync_qmd", lambda: None)

    class Engine:
        def insert_document(self, content, entities_formatted=None):
            pass

    monkeypatch.setattr(learnings_cli, "_get_graph_engine", lambda: Engine())
    return root


def _note(title: str, body: str = "body", **extra) -> str:
    fm = {"title": title, "category": "patterns", "key_insight": "k", **extra}
    return "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + body + "\n"


def _add(tmp_path: Path, text: str, name: str = "src.md", *args: str):
    src = tmp_path / name
    src.write_text(text)
    result = CliRunner().invoke(cli, ["add", str(src), "--force", *args])
    assert result.exit_code == 0, result.output
    return src


def _files(kb: Path) -> list[Path]:
    return sorted((kb / "documents").glob("*.md"))


def _fm(path: Path) -> dict:
    return okf.parse_note(path.read_text())[0]


# ── uid on every write path ─────────────────────────────────────────────────


def test_add_gives_a_new_note_a_uid_and_a_uid_file_name(kb, tmp_path):
    _add(tmp_path, _note("Retry on 429"))

    (note,) = _files(kb)
    uid = _fm(note)["uid"]
    assert okf.is_uid(uid)
    assert note.stem == f"retry-on-429-{uid[-8:].lower()}"
    assert STEM.match(note.stem)


def test_fleet_import_writes_uid_names_and_does_not_duplicate_on_reimport(kb):
    first = importer_mod.ingest(FIXTURES, ["patterns", "discoveries", "corrections"])
    notes = _files(kb)
    assert first.imported == len(notes) > 0
    for note in notes:
        fm = _fm(note)
        assert okf.is_uid(fm["uid"]) and note.stem == fm["name"] and STEM.match(note.stem)

    again = importer_mod.ingest(FIXTURES, ["patterns", "discoveries", "corrections"])

    assert again.imported == 0 and again.deduped == first.imported
    assert _files(kb) == notes


def test_drain_note_carries_a_uid_and_a_re_drain_updates_the_same_file(kb, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import drain_extract

    learning = {"title": "Pin the engine version", "category": "ops", "key_insight": "k",
                "rule": "Always pin", "problem": "p", "fix": "f", "body": "## Problem\nfirst"}
    _add(tmp_path, drain_extract.render_md(learning, source_path="", session_id="s1"))
    (note,) = _files(kb)
    uid = _fm(note)["uid"]
    assert _fm(note)["id"].startswith("lrn-pin-the-engine-version-")

    _add(tmp_path, drain_extract.render_md({**learning, "body": "## Problem\nsecond"},
                                           source_path="", session_id="s2"))

    assert _files(kb) == [note]
    assert _fm(note)["uid"] == uid and "second" in note.read_text()


# ── edits rewrite the same file (#19) ───────────────────────────────────────


def test_edit_by_uid_rewrites_the_same_file_even_when_title_and_body_change(kb, tmp_path):
    _add(tmp_path, _note("Original title", "old body"))
    (note,) = _files(kb)
    uid = _fm(note)["uid"]

    _add(tmp_path, _note("A better title", "new body", uid=uid), "edit.md")

    assert _files(kb) == [note]
    assert _fm(note)["title"] == "A better title" and "new body" in note.read_text()
    assert _fm(note)["uid"] == uid


def test_edit_in_place_in_documents_does_not_make_a_second_file(kb, tmp_path):
    _add(tmp_path, _note("Edit me", "v1"))
    (note,) = _files(kb)
    note.write_text(note.read_text().replace("v1", "v2"))

    result = CliRunner().invoke(cli, ["add", str(note)])  # no --force: an edit needs no overwrite prompt

    assert result.exit_code == 0, result.output
    assert _files(kb) == [note] and "v2" in note.read_text()


def test_note_without_a_uid_is_found_by_its_id_and_keeps_its_name(kb, tmp_path):
    legacy = kb / "documents" / "old-note-abc123.md"
    legacy.write_text(_note("Old note", "v1", id="lrn-old-note-abc123"))

    _add(tmp_path, _note("Old note, reworded", "v2", id="lrn-old-note-abc123"))

    assert _files(kb) == [legacy]
    assert okf.is_uid(_fm(legacy)["uid"]) and "v2" in legacy.read_text()


def test_note_with_a_pre_uid_content_name_is_found_by_that_name(kb, tmp_path):
    text = _note("Same words", "same body")
    body = okf.parse_note(text)[1].strip()
    legacy = kb / "documents" / f"{generate_document_id('Same words', body)}.md"
    legacy.write_text(text)

    _add(tmp_path, text)

    assert _files(kb) == [legacy] and okf.is_uid(_fm(legacy)["uid"])


def test_an_edit_does_not_revive_a_tombstoned_note(kb, tmp_path):
    _add(tmp_path, _note("Retired idea", "v1"))
    (note,) = _files(kb)
    uid = _fm(note)["uid"]
    note.write_text(okf.tombstone_note(note.read_text(), status="superseded", superseded_by="01ARZ3NDEKTSV4RRFFQ69G5FAV"))

    _add(tmp_path, _note("Retired idea", "v2", uid=uid), "edit.md")

    fm = _fm(note)
    assert fm["status"] == "superseded" and fm["superseded_by"] == "01ARZ3NDEKTSV4RRFFQ69G5FAV"


# ── tombstones ──────────────────────────────────────────────────────────────


def test_tombstone_sets_status_and_superseded_by_and_nothing_else():
    text = _note("T", "body line\n\nsecond", uid="01ARZ3NDEKTSV4RRFFQ69G5FAV", superseded_by=None)
    before_fm, before_body = okf.parse_note(text)

    out = okf.tombstone_note(text, status="superseded", superseded_by="01BX5ZZKBKACTAV9WEVGEMMVRZ")

    fm, body = okf.parse_note(out)
    assert fm == {**before_fm, "status": "superseded", "superseded_by": "01BX5ZZKBKACTAV9WEVGEMMVRZ"}
    assert body == before_body


def test_retire_writes_status_only_and_keeps_crlf():
    text = "---\r\ntitle: T\r\ncategory: c\r\n---\r\nbody\r\n"

    out = okf.tombstone_note(text, status="retired")

    assert out == "---\r\ntitle: T\r\ncategory: c\r\nstatus: retired\r\n---\r\nbody\r\n"


def test_tombstone_refuses_a_multi_line_value_and_a_bad_status():
    with pytest.raises(ValueError):
        okf.tombstone_note("---\ntitle: T\nstatus:\n  - a\n---\nb\n", status="retired")
    with pytest.raises(ValueError):
        okf.tombstone_note("---\ntitle: T\n---\nb\n", status="deleted")


def test_tombstoned_note_is_dropped_by_recall():
    sys.path.insert(0, str(REPO / "plugin" / "skills" / "recall" / "scripts"))
    import recall

    for status in ("superseded", "retired"):
        lrn = recall.Learning.__new__(recall.Learning)
        lrn.frontmatter = {"status": status}
        assert recall.is_superseded_in_frontmatter(lrn)


# ── migration ───────────────────────────────────────────────────────────────


@pytest.fixture
def copy(kb, tmp_path):
    """A KB that is not the live one (GLOBAL_LEARNINGS_PATH points at `kb`)."""
    root = tmp_path / "copy"
    (root / "documents").mkdir(parents=True)
    return root


def _seed_kb(root: Path) -> dict[str, Path]:
    docs = root / "documents"
    spec = {
        # same id and same trimmed body: the only thing that folds
        "dupe-old": _note("Cache invalidation", "same body  ", id="lrn-cache-aaaaaa", created="2026-01-01T00:00:00Z"),
        "dupe-mid": _note("Cache invalidation rewritten", "\nsame body\n\n", id="lrn-cache-aaaaaa", created="2026-02-01T00:00:00Z"),
        "dupe-new": _note("Cache invalidation final", "same body", id="lrn-cache-aaaaaa", created="2026-03-01T00:00:00Z"),
        # same id, another body: owner's list, nothing changes
        "split-a": _note("Split one", "first body", id="lrn-split-bbbbbb", created="2026-01-01T00:00:00Z"),
        "split-b": _note("Split two", "second body", id="lrn-split-bbbbbb", created="2026-02-01T00:00:00Z"),
        # same title, no shared id: owner's list, nothing changes
        "t-old": _note("Use  Retries!", "a", created="2026-01-01T00:00:00Z"),
        "t-new": _note("use retries", "b", created="2026-02-01T00:00:00Z"),
        # hook captures never fold, even with the same id and body
        "hook-1": _note("Mini-learning: Bash correction", "x", id="lrn-mini-1-aaaaaaaa", source="posttooluse-minilearning"),
        "hook-2": _note("Mini-learning: Bash correction", "x", id="lrn-mini-1-aaaaaaaa", source="posttooluse-minilearning"),
        "hook-3": _note("Permission decision: allow", "y", id="lrn-perm-3-cccccccc"),
        "hook-4": _note("Permission decision: allow", "y", id="lrn-perm-3-cccccccc"),
        "solo": _note("Only one of me", "z"),
        "has-uid": _note("Already migrated", "q", uid="01ARZ3NDEKTSV4RRFFQ69G5FAV"),
        "gone": _note("Already superseded", "w", status="superseded", superseded_by="01ARZ3NDEKTSV4RRFFQ69G5FAV"),
    }
    paths = {}
    for name, text in spec.items():
        paths[name] = docs / f"{name}.md"
        paths[name].write_text(text)
    (docs / "plain.md").write_text("no frontmatter here\n")
    (docs / "solo.entities.yaml").write_text("entities: []\n")
    return paths


def _snapshot(root: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((root / "documents").iterdir())}


def _migrate(root: Path, *args: str):
    return CliRunner().invoke(cli, ["migrate-ids", "--kb", str(root), *args])


def _counts(output: str) -> dict[str, int]:
    return {m.group(1): int(m.group(2)) for m in re.finditer(r"^([a-z ]+): (\d+)$", output, re.MULTILINE)}


def test_dry_run_reports_and_writes_nothing(copy):
    _seed_kb(copy)
    before = _snapshot(copy)

    result = _migrate(copy)

    assert result.exit_code == 0, result.output
    counts = _counts(result.output)
    assert counts["files before"] == counts["files after"] == 15
    assert counts["notes given a uid"] == 13     # every note with frontmatter but the one that has a uid
    assert counts["groups folded"] == 1          # only dupe-old/mid/new: same id AND same trimmed body
    assert counts["notes superseded"] == 2
    assert counts["groups for the owner to review"] == 2   # same id other body; same title
    assert "mode: dry-run" in result.output
    assert _snapshot(copy) == before


def test_apply_folds_only_same_id_and_same_body_and_is_idempotent(copy):
    paths = _seed_kb(copy)

    result = _migrate(copy, "--apply")

    assert result.exit_code == 0, result.output
    counts = _counts(result.output)
    assert counts["files before"] == counts["files after"] == len(_files(copy)) == 15

    fm = {name: _fm(p) for name, p in paths.items()}
    assert all(okf.is_uid(f["uid"]) for f in fm.values())
    assert fm["has-uid"]["uid"] == "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    live = fm["dupe-new"]
    assert "status" not in live
    for old in ("dupe-old", "dupe-mid"):
        assert fm[old]["status"] == "superseded" and fm[old]["superseded_by"] == live["uid"]
    for untouched in ("split-a", "split-b", "t-old", "t-new", "hook-1", "hook-2", "hook-3", "hook-4", "solo"):
        assert "status" not in fm[untouched], untouched
    assert fm["gone"]["status"] == "superseded"

    after = _snapshot(copy)
    second = _migrate(copy)
    assert {k: v for k, v in _counts(second.output).items() if k.startswith(("notes", "groups"))} == {
        "notes given a uid": 0, "groups folded": 0, "notes superseded": 0, "groups for the owner to review": 2}
    assert _migrate(copy, "--apply").exit_code == 0
    assert _snapshot(copy) == after


def test_different_unicode_forms_of_a_body_are_not_the_same_body(copy):
    docs = copy / "documents"
    (docs / "a.md").write_text(_note("A", "caf\u00e9", id="lrn-uni-111111"))
    (docs / "b.md").write_text(_note("B", "cafe\u0301", id="lrn-uni-111111"))

    counts = _counts(_migrate(copy, "--apply").output)

    assert counts["groups folded"] == 0 and counts["groups for the owner to review"] == 1


def test_report_file_has_titles_review_list_and_the_output_has_none(copy, tmp_path):
    _seed_kb(copy)
    listing = tmp_path / "report.txt"

    result = _migrate(copy, "--apply", "--folded-list", str(listing))

    assert "Cache invalidation" not in result.output and "retries" not in result.output.lower()
    assert re.search(r"^  [0-9a-z]{8}/[0-9a-f]{8} <- [0-9a-z]{8}/[0-9a-f]{8}, ", result.output, re.MULTILINE)
    text = listing.read_text()
    assert "Cache invalidation final" in text and "REVIEW" in text and "Split one" in text
    assert listing.stat().st_mode & 0o777 == 0o600


def test_report_is_created_exclusively_and_never_inside_a_notes_folder(copy, tmp_path):
    _seed_kb(copy)
    before = _snapshot(copy)
    inside = copy / "documents" / "report.txt"
    existing = tmp_path / "taken.txt"
    existing.write_text("keep me")
    target = tmp_path / "target.txt"
    link = tmp_path / "link.txt"
    link.symlink_to(target)

    for path in (inside, existing, link):
        result = _migrate(copy, "--apply", "--folded-list", str(path))
        assert result.exit_code == 2, (path, result.output)
    assert _snapshot(copy) == before                 # refused before any write
    assert existing.read_text() == "keep me" and not target.exists() and not inside.exists()


def test_refuses_the_live_kb_unless_told_it_is_backed_up(kb):
    _seed_kb(kb)
    before = _snapshot(kb)

    for args in ((), ("--apply",)):                       # GLOBAL_LEARNINGS_PATH resolves to kb
        result = _migrate(kb, *args)
        assert result.exit_code == 2 and "refusing" in result.output
    assert _snapshot(kb) == before

    assert _migrate(kb, "--apply", "--i-have-a-backup").exit_code == 0
    assert _snapshot(kb) != before


def test_refuses_the_default_home_kb(kb, tmp_path, monkeypatch):
    home_kb = tmp_path / "home" / ".learnings"
    (home_kb / "documents").mkdir(parents=True)
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(tmp_path / "elsewhere"))

    assert _migrate(home_kb).exit_code == 2



# ── schema ──────────────────────────────────────────────────────────────────


def test_schema_accepts_uid_and_tombstone_and_rejects_a_malformed_uid():
    from jsonschema import Draft202012Validator, FormatChecker

    schema = json.loads((REPO / "schemas" / "frontmatter.schema.json").read_text())
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    base = {"title": "x", "created": "2026-01-01", "confidence": "high"}

    assert validator.is_valid({**base, "uid": "01ARZ3NDEKTSV4RRFFQ69G5FAV", "status": "superseded",
                               "superseded_by": "01BX5ZZKBKACTAV9WEVGEMMVRZ"})
    assert validator.is_valid({**base, "status": "retired"})
    assert not validator.is_valid({**base, "uid": "not-a-ulid"})
    assert not validator.is_valid({**base, "status": "deleted"})


# ── review round 1 ──────────────────────────────────────────────────────────


def test_symlinked_documents_dir_of_the_live_kb_is_refused(kb, tmp_path):
    _seed_kb(kb)
    before = _snapshot(kb)
    sneaky = tmp_path / "sneaky"
    sneaky.mkdir()
    (sneaky / "documents").symlink_to(kb / "documents", target_is_directory=True)

    for args in ((), ("--apply",)):
        result = _migrate(sneaky, *args)
        assert result.exit_code == 2 and "refusing" in result.output
    assert _snapshot(kb) == before


def test_add_after_a_fold_updates_the_live_note_not_a_superseded_copy(kb, tmp_path, copy, monkeypatch):
    paths = _seed_kb(copy)
    assert _migrate(copy, "--apply").exit_code == 0
    dead_before = paths["dupe-mid"].read_text()
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(copy))   # `dupe-mid` sorts first and is a tombstone

    _add(tmp_path, _note("Cache invalidation final", "fresh text", id="lrn-cache-aaaaaa"))

    assert len(_files(copy)) == 15
    assert "fresh text" in paths["dupe-new"].read_text()
    assert "status" not in _fm(paths["dupe-new"])
    assert paths["dupe-mid"].read_text() == dead_before and _fm(paths["dupe-mid"])["status"] == "superseded"


def test_find_note_follows_superseded_by_when_every_copy_is_a_tombstone(kb):
    docs = kb / "documents"
    live = docs / "live.md"
    live.write_text(_note("L", "x", id="other", uid="01ARZ3NDEKTSV4RRFFQ69G5FAV"))
    (docs / "dead.md").write_text(_note("D", "y", id="lrn-shared", status="superseded",
                                        superseded_by="01ARZ3NDEKTSV4RRFFQ69G5FAV"))

    assert note_identity.find_note(docs, note_id="lrn-shared") == live


def test_an_edit_keeps_a_tombstone_even_when_the_source_says_superseded_by_null(kb, tmp_path):
    _add(tmp_path, _note("Retired idea", "v1"))
    (note,) = _files(kb)
    uid = _fm(note)["uid"]
    note.write_text(okf.tombstone_note(note.read_text(), status="superseded", superseded_by="01ARZ3NDEKTSV4RRFFQ69G5FAV"))

    _add(tmp_path, _note("Retired idea", "v2", uid=uid, superseded_by=None), "edit.md")

    assert _fm(note)["status"] == "superseded" and _fm(note)["superseded_by"] == "01ARZ3NDEKTSV4RRFFQ69G5FAV"


def test_find_note_follows_a_multi_hop_superseded_by_chain(kb):
    docs = kb / "documents"
    u2, u3 = okf.new_uid(), okf.new_uid()
    (docs / "a.md").write_text(_note("A", "x", id="lrn-chain", status="superseded", superseded_by=u2))
    (docs / "b.md").write_text(_note("B", "y", id="other", uid=u2, status="superseded", superseded_by=u3))
    live = docs / "c.md"
    live.write_text(_note("C", "z", id="other2", uid=u3))

    assert note_identity.find_note(docs, note_id="lrn-chain") == live


def test_find_note_survives_a_superseded_by_cycle(kb):
    docs = kb / "documents"
    u1, u2 = okf.new_uid(), okf.new_uid()
    first = docs / "a.md"
    first.write_text(_note("A", "x", id="lrn-loop", uid=u1, status="superseded", superseded_by=u2))
    (docs / "b.md").write_text(_note("B", "y", uid=u2, status="superseded", superseded_by=u1))

    assert note_identity.find_note(docs, note_id="lrn-loop") == first


# ── concertmaster round 1 ───────────────────────────────────────────────────


def test_guard_also_refuses_the_folder_the_hooks_really_use(kb, tmp_path, copy, monkeypatch):
    """Hooks get REFLECT_LEARNINGS_DIR from Claude settings, which a CLI shell may not see."""
    _seed_kb(copy)
    before = _snapshot(copy)
    settings = tmp_path / "home" / ".claude"
    settings.mkdir(parents=True)
    (settings / "settings.json").write_text(json.dumps({"env": {"REFLECT_LEARNINGS_DIR": str(copy / "documents")}}))

    result = _migrate(copy, "--apply")

    assert result.exit_code == 2 and "refusing" in result.output
    assert _snapshot(copy) == before


def test_guard_also_refuses_the_canonical_hooks_variable(kb, copy, monkeypatch):
    _seed_kb(copy)
    monkeypatch.setenv("PLUGLY_MEMORY_LEARNINGS_DIR", str(copy / "documents"))

    assert _migrate(copy).exit_code == 2


class _Killed(BaseException):
    """Stands in for a SIGKILL between two writes."""


def _tree(root: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted((root / "documents").iterdir())}


def _assert_ends_right(root: Path, paths: dict[str, Path]) -> None:
    fm = {name: _fm(p) for name, p in paths.items()}
    assert all(okf.is_uid(f["uid"]) for f in fm.values())
    live = fm["dupe-new"]
    assert "status" not in live
    for old in ("dupe-old", "dupe-mid"):
        assert fm[old]["status"] == "superseded" and fm[old]["superseded_by"] == live["uid"]
    assert len(_files(root)) == 15
    again = _counts(_migrate(root).output)
    assert again["notes given a uid"] == again["groups folded"] == again["notes superseded"] == 0


def test_a_run_killed_after_any_write_can_be_run_again_and_ends_right(copy, monkeypatch):
    paths = _seed_kb(copy)
    seed = _tree(copy)
    writes: list[Path] = []
    real = note_identity.write_note

    def spy(path, data, **kw):
        writes.append(path)
        return real(path, data, **kw)

    monkeypatch.setattr(note_identity, "write_note", spy)
    assert _migrate(copy, "--apply").exit_code == 0
    total = len(writes)
    assert total >= 13
    # winners are written before the losers they are referenced by
    first_loser = min(i for i, p in enumerate(writes) if p.name in ("dupe-old.md", "dupe-mid.md"))
    assert writes.index(paths["dupe-new"]) < first_loser

    for kill_at in range(1, total + 1):
        for p in _files(copy):
            p.unlink()
        for name, data in seed.items():
            (copy / "documents" / name).write_bytes(data)
        count = {"n": 0}

        def killing(path, data, _real=real, _count=count, _kill_at=kill_at, **kw):
            _real(path, data, **kw)
            _count["n"] += 1
            if _count["n"] == _kill_at:
                raise _Killed

        monkeypatch.setattr(note_identity, "write_note", killing)
        with pytest.raises(_Killed):
            _migrate(copy, "--apply")
        monkeypatch.setattr(note_identity, "write_note", real)

        assert _migrate(copy, "--apply").exit_code == 0, kill_at
        _assert_ends_right(copy, paths)


def test_a_member_changed_between_scan_and_write_keeps_the_whole_group_untouched(copy, monkeypatch):
    from reflect_kb import note_id_migration

    paths = _seed_kb(copy)
    target = paths["dupe-old"]                      # a loser, not the winner
    reads: dict[Path, int] = {}
    real = note_identity.read_text

    def racing(path):
        reads[path] = reads.get(path, 0) + 1
        text = real(path)
        return text + "edited elsewhere\n" if path == target and reads[path] > 1 and text else text

    monkeypatch.setattr(note_id_migration.note_identity, "read_text", racing)

    report = note_id_migration.migrate(copy / "documents", apply=True)

    assert report.groups_folded == 0 and report.skipped
    for name in ("dupe-old", "dupe-mid", "dupe-new"):
        assert _fm(paths[name]).get("status") != "superseded"
    assert okf.is_uid(_fm(paths["solo"])["uid"])        # unrelated notes still migrate


def test_a_second_migration_cannot_run_while_one_holds_the_lock(copy):
    from reflect_kb import _filelock

    _seed_kb(copy)
    before = _snapshot(copy)
    with open(copy / note_identity.LOCK_NAME, "a+") as held:
        _filelock.lock(held)
        result = _migrate(copy, "--apply")

    assert result.exit_code == 2 and "already running" in result.output
    assert _snapshot(copy) == before


def test_an_edit_never_revives_a_retired_note_only_restore_does(kb, tmp_path):
    _add(tmp_path, _note("Retired idea", "v1"))
    (note,) = _files(kb)
    uid = _fm(note)["uid"]
    note.write_text(okf.tombstone_note(note.read_text(), status="retired"))

    _add(tmp_path, _note("Retired idea", "v2", uid=uid, status="stable"), "edit.md")
    assert _fm(note)["status"] == "retired" and "v2" in note.read_text()

    _add(tmp_path, _note("Retired idea", "v3", uid=uid, status="stable"), "edit2.md", "--restore")
    assert _fm(note)["status"] == "stable"


def test_a_file_from_outside_naming_an_existing_uid_needs_force(kb, tmp_path):
    _add(tmp_path, _note("Mine", "v1"))
    (note,) = _files(kb)
    uid = _fm(note)["uid"]
    outside = tmp_path / "outside.md"
    outside.write_text(_note("Hijack", "v2", uid=uid))

    refused = CliRunner().invoke(cli, ["add", str(outside)])          # no TTY, no --force
    assert refused.exit_code == 2 and "v1" in note.read_text()

    forced = CliRunner().invoke(cli, ["add", str(outside), "--force"])
    assert forced.exit_code == 0 and "v2" in note.read_text()


def test_the_same_source_text_added_twice_is_one_note(kb, tmp_path):
    text = _note("Twice", "same words")
    _add(tmp_path, text)
    _add(tmp_path, text, "again.md")

    assert len(_files(kb)) == 1


def test_a_new_note_never_overwrites_a_file_that_appears_under_its_name(kb, tmp_path, monkeypatch):
    """The name is free at the check and taken at the create: exclusive create must refuse and retry."""
    fixed = okf.new_uid()
    taken = kb / "documents" / f"{okf.note_stem('Collide', fixed)}.md"
    real_resolve = learnings_cli._resolve_note_target
    calls = {"n": 0}

    def racing(docs_dir, source, frontmatter, body):
        calls["n"] += 1
        if calls["n"] == 1:
            taken.write_text("someone else's note\n")        # appears after the free-name check
            return fixed, taken, "new"
        return real_resolve(docs_dir, source, frontmatter, body)

    monkeypatch.setattr(learnings_cli, "_resolve_note_target", racing)

    _add(tmp_path, _note("Collide", "mine"))

    assert taken.read_text() == "someone else's note\n"
    others = [p for p in _files(kb) if p != taken]
    assert len(others) == 1 and "mine" in others[0].read_text()


def test_fleet_update_goes_through_an_atomic_replace(kb, monkeypatch):
    first = importer_mod.ingest(FIXTURES, ["patterns"])
    docs = kb / "documents"
    swaps = []
    real = os.replace

    def spy(src, dst, *a, **k):
        if Path(dst).parent == docs:
            swaps.append(Path(dst))
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", spy)
    again = importer_mod.ingest(FIXTURES, ["patterns"])
    monkeypatch.undo()

    assert first.imported > 0 and again.deduped == first.imported and again.errors == 0
    assert sorted(swaps) == sorted(_files(kb))                  # every update was a swap of a temp file
    assert not [p for p in docs.iterdir() if p.name.endswith(".tmp")]


def test_fleet_new_files_are_created_exclusively(kb, monkeypatch):
    real = okf.new_uid
    fixed = real()
    seq = {"n": 0}

    def fake(*a, **k):
        seq["n"] += 1
        return fixed if seq["n"] == 1 else real()

    monkeypatch.setattr(okf, "new_uid", fake)
    stem = importer_mod.ingest(FIXTURES, ["patterns"], dry_run=True).new_doc_ids[0]
    seq["n"] = 0
    taken = kb / "documents" / f"{stem}.md"
    taken.write_text("someone else's note\n")

    result = importer_mod.ingest(FIXTURES, ["patterns"])
    monkeypatch.setattr(okf, "new_uid", real)

    assert taken.read_text() == "someone else's note\n"
    assert result.imported > 0 and result.errors == 0


# ── lead review of cm round 1 ───────────────────────────────────────────────


def test_add_during_a_held_migration_lock_refuses_and_never_interleaves(copy, kb, tmp_path, monkeypatch):
    from reflect_kb import note_id_migration

    paths = _seed_kb(copy)
    monkeypatch.setattr(learnings_cli, "WRITE_LOCK_WAIT_S", 0.2)
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(copy))
    seen: dict = {}
    real = note_identity.write_note

    def spy(path, data, **kw):
        if "result" not in seen:                       # the migration is mid-run and holds the lock
            src = tmp_path / "edit.md"
            src.write_text(_note("Only one of me", "edited meanwhile", uid=_fm(paths["solo"]).get("uid") or okf.new_uid()))
            seen["result"] = CliRunner().invoke(cli, ["add", str(src), "--force"])
            seen["solo"] = paths["solo"].read_text()
        return real(path, data, **kw)

    monkeypatch.setattr(note_identity, "write_note", spy)
    monkeypatch.setattr(note_id_migration.note_identity, "write_note", spy)
    note_id_migration.migrate(copy / "documents", apply=True)

    assert seen["result"].exit_code == 2 and "edited meanwhile" not in seen["solo"]
    assert "edited meanwhile" not in paths["solo"].read_text()


def test_the_migration_lock_name_is_shared_with_the_plugin_side():
    sys.path.insert(0, str(SCRIPTS))
    import note_lifecycle

    assert note_lifecycle.LOCK_NAME == note_identity.LOCK_NAME


def test_find_same_text_prefers_the_live_copy(kb):
    docs = kb / "documents"
    live_uid = okf.new_uid()
    (docs / "a-dead.md").write_text(_note("Same", "words", status="superseded", superseded_by=live_uid))
    live = docs / "b-live.md"
    live.write_text(_note("Same", "words", uid=live_uid))

    assert note_identity.find_same_text(docs, "Same", "words") == live


def test_a_name_clash_that_resolves_to_an_existing_note_still_needs_confirmation(kb, tmp_path, monkeypatch):
    _add(tmp_path, _note("Existing", "v1"))
    (existing,) = _files(kb)
    fixed = okf.new_uid()
    taken = kb / "documents" / f"{okf.note_stem('Clash', fixed)}.md"
    real_create = note_identity.create_note

    def appears_then_create(path, data):
        taken.write_text("someone else's note\n")        # taken between the free-name check and the create
        real_create(path, data)

    monkeypatch.setattr(note_identity, "create_note", appears_then_create)
    real_resolve = learnings_cli._resolve_note_target
    calls = {"n": 0}

    def racing(docs_dir, source, frontmatter, body):
        calls["n"] += 1
        return (fixed, taken, "new") if calls["n"] == 1 else (okf.new_uid(), existing, "text")

    monkeypatch.setattr(learnings_cli, "_resolve_note_target", racing)
    src = tmp_path / "clash.md"
    src.write_text(_note("Clash", "v2"))

    result = CliRunner().invoke(cli, ["add", str(src)])             # no --force, no TTY

    assert result.exit_code == 2 and "v1" in existing.read_text()
    monkeypatch.setattr(learnings_cli, "_resolve_note_target", real_resolve)


def test_the_fleet_ledger_names_the_file_that_was_finally_written(kb, monkeypatch):
    from reflect_kb.fleet import ledger as ledger_mod

    real = okf.new_uid
    fixed = real()
    seq = {"n": 0}

    def fake(*a, **k):
        seq["n"] += 1
        return fixed if seq["n"] == 1 else real()

    monkeypatch.setattr(okf, "new_uid", fake)
    stem = importer_mod.ingest(FIXTURES, ["patterns"], dry_run=True).new_doc_ids[0]
    seq["n"] = 0
    (kb / "documents" / f"{stem}.md").write_text("someone else's note\n")

    importer_mod.ingest(FIXTURES, ["patterns"])
    monkeypatch.setattr(okf, "new_uid", real)

    recorded = {e["doc_id"] for e in ledger_mod.load_ledger()["entries"].values()}
    written = {p.stem for p in _files(kb)} - {stem}
    assert recorded == written


def test_a_busy_migration_leaves_no_report_file_behind(copy, tmp_path):
    from reflect_kb import _filelock

    _seed_kb(copy)
    report = tmp_path / "report.txt"
    with open(copy / note_identity.LOCK_NAME, "a+") as held:
        _filelock.lock(held)
        result = _migrate(copy, "--apply", "--folded-list", str(report))

    assert result.exit_code == 2 and not report.exists()
    assert _migrate(copy, "--apply", "--folded-list", str(report)).exit_code == 0 and report.exists()


def test_fleet_dedupe_update_takes_the_kb_write_lock(kb, monkeypatch):
    from reflect_kb import _filelock

    first = importer_mod.ingest(FIXTURES, ["patterns"])
    before = {p: p.read_bytes() for p in _files(kb)}
    monkeypatch.setattr(learnings_cli, "WRITE_LOCK_WAIT_S", 0.2)
    with open(kb / note_identity.LOCK_NAME, "a+") as held:
        _filelock.lock(held)
        again = importer_mod.ingest(FIXTURES, ["patterns"])

    assert first.imported > 0 and again.errors == first.imported
    assert {p: p.read_bytes() for p in _files(kb)} == before
    assert importer_mod.ingest(FIXTURES, ["patterns"]).errors == 0       # lock free again


def test_init_ignores_the_write_lock_file(kb, monkeypatch, tmp_path):
    fresh = tmp_path / "fresh-kb"
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(fresh))

    assert CliRunner().invoke(cli, ["init"]).exit_code == 0

    ignored = subprocess.run(["git", "check-ignore", "-q", note_identity.LOCK_NAME], cwd=fresh, check=False)
    assert ignored.returncode == 0
