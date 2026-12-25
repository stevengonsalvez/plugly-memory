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
    assert "groups folded" not in counts and "notes superseded" not in counts   # nothing is ever folded
    assert counts["groups for the owner to review"] == 3   # same id+body; same id other body; same title
    assert "mode: dry-run" in result.output
    assert _snapshot(copy) == before


def test_apply_only_adds_a_uid_line_folds_nothing_and_is_idempotent(copy):
    paths = _seed_kb(copy)
    before = {name: p.read_text() for name, p in paths.items()}

    result = _migrate(copy, "--apply")

    assert result.exit_code == 0, result.output
    counts = _counts(result.output)
    assert counts["files before"] == counts["files after"] == len(_files(copy)) == 15
    assert "groups folded" not in counts and "notes superseded" not in counts

    for name, p in paths.items():
        fm = _fm(p)
        assert okf.is_uid(fm["uid"]), name
        old = before[name].splitlines()
        new = p.read_text().splitlines()
        added = [l for l in new if l not in old]
        removed = [l for l in old if l not in new]
        # a note that had no uid gains exactly one line, a note with a uid is byte-identical
        assert removed == [] and len(added) == (0 if name == "has-uid" else 1), (name, added, removed)
        if added:
            assert added[0].startswith("uid: ")
    for name in ("dupe-old", "dupe-mid", "dupe-new", "split-a", "t-old", "hook-1", "solo"):
        fm = _fm(paths[name])
        assert "status" not in fm and "superseded_by" not in fm, name   # no tombstone is ever written
    assert _fm(paths["has-uid"])["uid"] == "01ARZ3NDEKTSV4RRFFQ69G5FAV"

    after = _snapshot(copy)
    second = _migrate(copy)
    assert _counts(second.output)["notes given a uid"] == 0
    assert _counts(second.output)["groups for the owner to review"] == 3
    assert _migrate(copy, "--apply").exit_code == 0
    assert _snapshot(copy) == after


def test_exact_duplicates_are_only_listed_for_the_owner(copy, tmp_path):
    _seed_kb(copy)
    listing = tmp_path / "list.txt"

    result = _migrate(copy, "--apply", "--review-list", str(listing))

    assert result.exit_code == 0, result.output
    text = listing.read_text()
    assert "same id, same body" in text and "Cache invalidation final" in text
    assert "same id, other body" in text and "same title" in text
    assert "Cache invalidation" not in result.output          # titles never reach the output


def test_different_unicode_forms_of_a_body_are_not_the_same_body(copy):
    docs = copy / "documents"
    (docs / "a.md").write_text(_note("A", "caf\u00e9", id="lrn-uni-111111"))
    (docs / "b.md").write_text(_note("B", "cafe\u0301", id="lrn-uni-111111"))

    counts = _counts(_migrate(copy, "--apply").output)

    assert counts["groups for the owner to review"] == 1


def test_report_file_has_titles_review_list_and_the_output_has_none(copy, tmp_path):
    _seed_kb(copy)
    listing = tmp_path / "report.txt"

    result = _migrate(copy, "--apply", "--review-list", str(listing))

    assert "Cache invalidation" not in result.output and "retries" not in result.output.lower()
    assert re.search(r"^  same id, same body: [0-9a-z]{8}/[0-9a-f]{8}, ", result.output, re.MULTILINE)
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
        result = _migrate(copy, "--apply", "--review-list", str(path))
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


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links, locks and signals")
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


def test_an_edit_keeps_a_tombstone_even_when_the_source_says_superseded_by_null(kb, tmp_path):
    _add(tmp_path, _note("Retired idea", "v1"))
    (note,) = _files(kb)
    uid = _fm(note)["uid"]
    note.write_text(okf.tombstone_note(note.read_text(), status="superseded", superseded_by="01ARZ3NDEKTSV4RRFFQ69G5FAV"))

    _add(tmp_path, _note("Retired idea", "v2", uid=uid, superseded_by=None), "edit.md")

    assert _fm(note)["status"] == "superseded" and _fm(note)["superseded_by"] == "01ARZ3NDEKTSV4RRFFQ69G5FAV"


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


def _assert_ends_right(root: Path, paths: dict[str, Path], seed: dict[str, bytes]) -> None:
    fm = {name: _fm(p) for name, p in paths.items()}
    assert all(okf.is_uid(f["uid"]) for f in fm.values())
    assert all("superseded_by" not in f for name, f in fm.items() if name != "gone")
    assert len(_files(root)) == 15
    for name, p in paths.items():       # each note differs from its seed by at most the one uid line
        old = seed[p.name].decode().splitlines()
        assert [l for l in old if l not in p.read_text().splitlines()] == [], name
    again = _counts(_migrate(root).output)
    assert again["notes given a uid"] == 0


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
    assert total == 13          # one write per note that has no uid, nothing else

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
        _assert_ends_right(copy, paths, seed)


def test_a_note_changed_between_scan_and_write_is_left_alone(copy, monkeypatch):
    from reflect_kb import note_id_migration

    paths = _seed_kb(copy)
    target = paths["dupe-old"]
    reads: dict[Path, int] = {}
    real = note_identity.read_text

    def racing(path):
        reads[path] = reads.get(path, 0) + 1
        text = real(path)
        return text + "edited elsewhere\n" if path == target and reads[path] > 1 and text else text

    monkeypatch.setattr(note_id_migration.note_identity, "read_text", racing)

    report = note_id_migration.migrate(copy / "documents", apply=True)

    assert report.skipped
    assert "uid" not in _fm(target)                       # the changed note is not written over
    assert okf.is_uid(_fm(paths["solo"])["uid"])          # the others still migrate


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
        result = _migrate(copy, "--apply", "--review-list", str(report))

    assert result.exit_code == 2 and not report.exists()
    assert _migrate(copy, "--apply", "--review-list", str(report)).exit_code == 0 and report.exists()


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


# ── concertmaster round 2: cuts ─────────────────────────────────────────────


def _two_notes_with_one_id(kb: Path) -> tuple[Path, Path]:
    docs = kb / "documents"
    a, b = docs / "a.md", docs / "b.md"
    a.write_text(_note("Shared one", "first", id="lrn-shared-111111", uid=okf.new_uid()))
    b.write_text(_note("Shared two", "second", id="lrn-shared-111111", uid=okf.new_uid()))
    return a, b


def test_an_id_shared_by_several_notes_is_refused_even_with_force(kb, tmp_path):
    a, b = _two_notes_with_one_id(kb)
    before = {p: p.read_bytes() for p in _files(kb)}
    src = tmp_path / "src.md"
    src.write_text(_note("Shared one", "third", id="lrn-shared-111111"))

    for args in ((), ("--force",)):
        result = CliRunner().invoke(cli, ["add", str(src), *args])
        assert result.exit_code == 2, result.output

    assert {p: p.read_bytes() for p in _files(kb)} == before     # nothing written, no new file


def test_a_file_without_the_uid_updates_a_note_by_old_id_only_with_force(kb, tmp_path):
    docs = kb / "documents"
    note = docs / "old-note.md"
    note.write_text(_note("Old", "v1", id="lrn-old-222222"))
    src = tmp_path / "src.md"
    src.write_text(_note("Old", "v2", id="lrn-old-222222"))

    refused = CliRunner().invoke(cli, ["add", str(src)])             # no TTY, no --force
    assert refused.exit_code == 2 and "v1" in note.read_text()

    forced = CliRunner().invoke(cli, ["add", str(src), "--force"])
    assert forced.exit_code == 0 and "v2" in note.read_text() and len(_files(kb)) == 1


@pytest.mark.parametrize("how", ["id", "name", "text"])
def test_a_yes_at_a_prompt_is_not_the_uid(kb, how, monkeypatch):
    note = kb / "documents" / "old-note.md"
    note.write_text(_note("Old", "v1"))

    class Tty:
        def isatty(self):
            return True

    monkeypatch.setattr(learnings_cli.sys, "stdin", Tty())
    monkeypatch.setattr(learnings_cli.click, "confirm", lambda *a, **k: True)

    with pytest.raises(SystemExit) as stop:
        learnings_cli._confirm_overwrite(note, how, force=False)
    assert stop.value.code == 2
    learnings_cli._confirm_overwrite(note, how, force=True)          # --force is the only way


def test_an_old_id_is_not_followed_through_superseded_by(kb, tmp_path):
    docs = kb / "documents"
    live_uid = okf.new_uid()
    live = docs / "live.md"
    live.write_text(_note("Live", "live text", id="lrn-live-444444", uid=live_uid))
    dead = docs / "dead.md"
    dead.write_text(_note("Dead", "dead text", id="lrn-dead-555555", status="superseded", superseded_by=live_uid))
    live_before = live.read_bytes()
    src = tmp_path / "src.md"
    src.write_text(_note("Dead", "new text", id="lrn-dead-555555"))

    result = CliRunner().invoke(cli, ["add", str(src), "--force"])

    assert result.exit_code == 0, result.output
    assert live.read_bytes() == live_before                           # the replacing note is never the target
    assert "new text" in dead.read_text() and _fm(dead)["status"] == "superseded"   # the tombstone kept its note
    assert len(_files(kb)) == 2


def test_the_same_text_in_two_notes_is_refused_even_with_force(kb, tmp_path):
    docs = kb / "documents"
    (docs / "a.md").write_text(_note("Twin", "same words", uid=okf.new_uid()))
    (docs / "b.md").write_text(_note("Twin", "same words", uid=okf.new_uid()))
    before = {p: p.read_bytes() for p in _files(kb)}
    src = tmp_path / "src.md"
    src.write_text(_note("Twin", "same words"))

    result = CliRunner().invoke(cli, ["add", str(src), "--force"])

    assert result.exit_code == 2 and {p: p.read_bytes() for p in _files(kb)} == before


def test_the_lookup_helpers_never_follow_a_chain():
    assert not hasattr(note_identity, "follow_to_live") and not hasattr(note_identity, "find_note")


def test_a_note_whose_keys_cannot_be_read_is_never_overwritten_from_elsewhere(kb, tmp_path):
    uid = okf.new_uid()
    note = kb / "documents" / "odd.md"
    note.write_text("---\ntitle: Odd\nuid: " + uid + "\nstatus: stable\nstatus: retired\n---\n\nv1\n")
    before = note.read_bytes()
    src = tmp_path / "src.md"
    src.write_text(_note("Odd", "v2", uid=uid))

    result = CliRunner().invoke(cli, ["add", str(src), "--force"])

    assert result.exit_code == 2 and note.read_bytes() == before     # a guessed tombstone could revive it


# ── concertmaster round 2: fixes ────────────────────────────────────────────

_HOLD_LOCK = '''
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
which, docs = sys.argv[2], Path(sys.argv[3])
if which == "engine":
    from reflect_kb import note_identity
    ctx = note_identity.kb_write_lock(docs, 0.0)
else:
    import note_lifecycle
    ctx = note_lifecycle._kb_write_lock(docs)
with ctx:
    print("held", flush=True)
    sys.stdin.readline()
'''


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links, locks and signals")
@pytest.mark.parametrize("holder", ["engine", "plugin"])
@pytest.mark.parametrize("via", ["same path", "symlinked documents"])
def test_two_processes_exclude_each_other_through_the_shared_lock(tmp_path, holder, via):
    real = tmp_path / "real-kb" / "documents"
    real.mkdir(parents=True)
    alias = tmp_path / "alias-kb"
    alias.mkdir()
    (alias / "documents").symlink_to(real, target_is_directory=True)
    contender = real if via == "same path" else alias / "documents"
    proc = subprocess.Popen([sys.executable, "-c", _HOLD_LOCK, str(SCRIPTS), holder, str(real)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                            env={**os.environ, "PYTHONPATH": str(REPO / "src")})
    try:
        assert proc.stdout.readline().strip() == "held"
        sys.path.insert(0, str(SCRIPTS))
        import note_lifecycle

        if holder == "engine":                       # the plugin side must wait out the engine's lock
            note_lifecycle.LOCK_WAIT_S = 0.3
            with pytest.raises(note_lifecycle.TombstoneWriteError):
                with note_lifecycle._kb_write_lock(contender):
                    pytest.fail("the plugin took a lock the engine holds")
        else:                                        # and the engine the plugin's
            with pytest.raises(note_identity.KbBusy):
                note_identity.acquire_kb_write_lock(contender, 0.3)
    finally:
        proc.stdin.write("\n")
        proc.stdin.close()
        proc.wait(timeout=20)
    note_identity.release_kb_write_lock(note_identity.acquire_kb_write_lock(contender, 1.0))   # free again


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links, locks and signals")
def test_the_engine_lock_belongs_to_the_resolved_folder(tmp_path):
    real = tmp_path / "real-kb" / "documents"
    real.mkdir(parents=True)
    alias = tmp_path / "alias-kb"
    alias.mkdir()
    (alias / "documents").symlink_to(real, target_is_directory=True)

    assert note_identity.lock_path(alias / "documents") == note_identity.lock_path(real)
    assert note_identity.lock_path(real).parent == real.parent.resolve()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links, locks and signals")
def test_a_note_write_never_goes_through_a_link_planted_at_a_predictable_name(tmp_path):
    note = tmp_path / "n.md"
    note.write_text("old")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    for guess in (f".{note.name}.{os.getpid()}.tmp", f".{note.name}.tmp"):
        (tmp_path / guess).symlink_to(victim)

    note_identity.write_note(note, b"new")

    assert victim.read_text() == "keep me" and note.read_bytes() == b"new"


def test_a_new_note_is_complete_or_absent_never_half_written(tmp_path, monkeypatch):
    path = tmp_path / "new-note.md"
    real_fsync = os.fsync

    def dies_while_writing(fd):
        raise _Killed

    monkeypatch.setattr(os, "fsync", dies_while_writing)
    with pytest.raises(_Killed):
        note_identity.create_note(path, b"x" * 100_000)
    monkeypatch.setattr(os, "fsync", real_fsync)

    assert not path.exists()                                                  # never seen half written
    assert [p.name for p in tmp_path.iterdir()] == []                         # and no litter

    note_identity.create_note(path, b"whole")
    assert path.read_bytes() == b"whole"


def test_a_new_note_never_replaces_a_file_that_is_already_there(tmp_path):
    path = tmp_path / "taken.md"
    path.write_text("someone else's")

    with pytest.raises(FileExistsError):
        note_identity.create_note(path, b"mine")

    assert path.read_text() == "someone else's" and [p.name for p in tmp_path.iterdir()] == ["taken.md"]


def test_fleet_import_checks_for_the_same_text_again_under_the_lock(kb, monkeypatch):
    first = importer_mod.ingest(FIXTURES, ["patterns"])
    planted = {p.name: p.read_bytes() for p in _files(kb)}
    for p in _files(kb):
        p.unlink()
    real_lock = note_identity.kb_write_lock
    state = {"done": False}

    from contextlib import contextmanager

    @contextmanager
    def other_writer_got_there_first(docs_dir, wait_s=0.0):
        with real_lock(docs_dir, wait_s):
            if not state["done"]:
                state["done"] = True
                for name, data in planted.items():        # another import wrote the same text while we waited
                    (Path(docs_dir) / name).write_bytes(data)
            yield

    monkeypatch.setattr(note_identity, "kb_write_lock", other_writer_got_there_first)

    again = importer_mod.ingest(FIXTURES, ["patterns"])

    assert first.imported > 0 and again.errors == 0
    assert {p.name for p in _files(kb)} == set(planted)                        # no second copy
    assert again.deduped >= 1


def _settings(path: Path, env: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"env": env}))


@pytest.mark.parametrize("hidden_by", ["settings.local.json", "settings.json"])
def test_the_live_folder_guard_reads_every_settings_file_on_its_own(copy, tmp_path, monkeypatch, hidden_by):
    """A later file that sets the same variable must not hide an earlier file's live folder."""
    _seed_kb(copy)
    before = _snapshot(copy)
    project = tmp_path / "project"
    cfg = tmp_path / "claude-config"
    monkeypatch.chdir(project if project.exists() else (project.mkdir() or project))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    live = {"REFLECT_LEARNINGS_DIR": str(copy / "documents")}
    other = {"REFLECT_LEARNINGS_DIR": str(tmp_path / "somewhere-else")}
    if hidden_by == "settings.local.json":
        _settings(cfg / "settings.json", live)
        _settings(project / ".claude" / "settings.local.json", other)
    else:
        _settings(project / ".claude" / "settings.local.json", live)
        _settings(project / ".claude" / "settings.json", other)

    for args in ((), ("--apply",)):
        result = _migrate(copy, *args)
        assert result.exit_code == 2 and "refusing" in result.output, (hidden_by, args, result.output)
    assert _snapshot(copy) == before


# ── lead round 3 ────────────────────────────────────────────────────────────

_OLD_UID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


@pytest.mark.parametrize("odd", ["status: [draft]", "id: lrn-a\nid: lrn-b", "status: stable\nstatus: retired"],
                         ids=["flow status", "duplicated id", "duplicated status"])
def test_migrate_ids_never_replaces_an_existing_uid_of_a_note_it_cannot_read(copy, odd):
    docs = copy / "documents"
    odd_note = docs / "odd.md"
    odd_note.write_text(f"---\ntitle: Odd\nuid: {_OLD_UID}\n{odd}\n---\n\nbody\n")
    fine = docs / "fine.md"
    fine.write_text(_note("Fine", "x"))
    before = odd_note.read_bytes()

    result = _migrate(copy, "--apply")

    assert result.exit_code == 0, result.output
    assert odd_note.read_bytes() == before and _OLD_UID in odd_note.read_text()   # identity is permanent
    assert okf.is_uid(_fm(fine)["uid"])                                           # the rest still migrates
    assert "skipped (frontmatter not safe to edit, or changed during the run): 1" in result.output


def test_set_uid_refuses_to_replace_a_different_valid_uid():
    text = f"---\ntitle: t\nuid: {_OLD_UID}\n---\nb\n"

    assert okf.set_uid(text, _OLD_UID) == text
    with pytest.raises(ValueError):
        okf.set_uid(text, okf.new_uid())


def test_a_new_note_follows_the_umask_not_the_private_temp_file_mode(tmp_path):
    old = os.umask(0o022)
    try:
        created, written = tmp_path / "created.md", tmp_path / "written.md"
        note_identity.create_note(created, b"x")
        note_identity.write_note(written, b"x")                 # a new file through the replace path
    finally:
        os.umask(old)

    assert created.stat().st_mode & 0o777 == 0o644 and written.stat().st_mode & 0o777 == 0o644


# ── concertmaster final list ────────────────────────────────────────────────


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links")
def test_a_symlinked_note_is_skipped_and_reported_never_turned_into_a_regular_file(copy, tmp_path):
    docs = copy / "documents"
    outside = tmp_path / "outside.md"
    outside.write_text(_note("Outside", "x"))
    (docs / "link.md").symlink_to(outside)
    (docs / "real.md").write_text(_note("Real", "y"))

    result = _migrate(copy, "--apply")

    assert result.exit_code == 0, result.output
    assert (docs / "link.md").is_symlink() and outside.read_text() == _note("Outside", "x")
    assert "symlinked notes (left as is): 1" in result.output
    assert okf.is_uid(_fm(docs / "real.md")["uid"])


def test_add_stores_the_bytes_it_parsed_not_a_second_read(kb, tmp_path, monkeypatch):
    src = tmp_path / "src.md"
    src.write_text(_note("First title", "first body"))
    real = learnings_cli.parse_frontmatter

    def parse_then_the_file_changes(content):
        out = real(content)
        src.write_text(_note("Second title", "second body"))
        return out

    monkeypatch.setattr(learnings_cli, "parse_frontmatter", parse_then_the_file_changes)

    result = CliRunner().invoke(cli, ["add", str(src), "--force"])

    assert result.exit_code == 0, result.output
    (note,) = _files(kb)
    assert "first body" in note.read_text() and "second body" not in note.read_text()


def test_without_hard_links_a_new_note_fails_instead_of_being_published_half_written(tmp_path, monkeypatch):
    import errno

    monkeypatch.setattr(os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EPERM, "no hard links")))
    path = tmp_path / "new.md"

    with pytest.raises(OSError):
        note_identity.create_note(path, b"whole text")

    assert not path.exists() and list(tmp_path.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="a directory cannot be opened for fsync")
def test_the_folder_is_synced_after_a_note_is_replaced_or_created(tmp_path, monkeypatch):
    import stat as stat_mod

    events = []
    real_replace, real_fsync, real_link = os.replace, os.fsync, os.link
    monkeypatch.setattr(os, "fsync", lambda fd: (events.append("dirsync" if stat_mod.S_ISDIR(os.fstat(fd).st_mode) else "filesync"), real_fsync(fd))[1])
    monkeypatch.setattr(os, "replace", lambda *a, **k: (events.append("replace"), real_replace(*a, **k))[1])
    monkeypatch.setattr(os, "link", lambda *a, **k: (events.append("link"), real_link(*a, **k))[1])
    note = tmp_path / "n.md"
    note.write_text("old")

    note_identity.write_note(note, b"new")
    assert "dirsync" in events and events.index("dirsync") > events.index("replace")
    events.clear()
    note_identity.create_note(tmp_path / "fresh.md", b"x")
    assert "dirsync" in events and events.index("dirsync") > events.index("link")


def test_files_that_cannot_be_read_are_their_own_count(copy):
    docs = copy / "documents"
    (docs / "bad.md").write_bytes(b"---\ntitle: x\n---\n\xff\xfe\n")
    (docs / "plain.md").write_text("no frontmatter here\n")
    (docs / "fine.md").write_text(_note("Fine", "x"))

    out = _migrate(copy).output

    assert "files that cannot be read (left as is): 1" in out
    assert "notes without frontmatter (left as is): 1" in out


def test_a_uid_is_shown_only_once_it_is_written(copy, monkeypatch):
    from reflect_kb import note_id_migration

    docs = copy / "documents"
    (docs / "a.md").write_text(_note("A", "same", id="lrn-same-111111"))
    (docs / "b.md").write_text(_note("B", "same", id="lrn-same-111111"))
    target = docs / "a.md"
    reads: dict[Path, int] = {}
    real = note_identity.read_text

    def racing(path):
        reads[path] = reads.get(path, 0) + 1
        text = real(path)
        return text + "edited elsewhere\n" if path == target and reads[path] > 1 and text else text

    monkeypatch.setattr(note_id_migration.note_identity, "read_text", racing)

    report = note_id_migration.migrate(docs, apply=True)

    tags = {line.split(": ")[1] for line in report.anonymous_review_lines()}
    (line,) = report.anonymous_review_lines()
    first, second = (t.strip() for t in line.split(": ", 1)[1].split(","))
    assert "uid" not in _fm(target) and first.startswith("f:")          # not written: no uid shown for it
    assert not second.startswith("f:")                                   # written: its real uid8


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs a read-only directory that is enforced")
def test_the_report_file_is_opened_before_the_first_change(copy, tmp_path):
    _seed_kb(copy)
    before = _snapshot(copy)
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        result = _migrate(copy, "--apply", "--review-list", str(ro / "report.txt"))
    finally:
        ro.chmod(0o700)

    assert result.exit_code == 2
    assert _snapshot(copy) == before                                     # a report that cannot be made stops the run first


def test_write_note_compares_the_bytes_right_before_the_replace(tmp_path, monkeypatch):
    note = tmp_path / "n.md"
    note.write_bytes(b"old")
    real_copymode = note_identity.shutil.copymode

    def editor_saves_now(src, dst):
        real_copymode(src, dst)
        note.write_bytes(b"old plus an editor's line")

    monkeypatch.setattr(note_identity.shutil, "copymode", editor_saves_now)

    with pytest.raises(note_identity.NoteChanged):
        note_identity.write_note(note, b"new", expect=b"old")

    assert note.read_bytes() == b"old plus an editor's line" and [p.name for p in tmp_path.iterdir()] == ["n.md"]


def test_a_note_an_editor_saves_during_the_run_is_left_alone_by_migrate_ids(copy, monkeypatch):
    from reflect_kb import note_id_migration

    docs = copy / "documents"
    mine, other = docs / "mine.md", docs / "other.md"
    mine.write_text(_note("Mine", "m"))
    other.write_text(_note("Other", "o"))
    real_copymode = note_identity.shutil.copymode

    def editor_saves_now(src, dst):
        real_copymode(src, dst)
        if Path(dst).name.startswith(".mine.md."):
            mine.write_text(mine.read_text() + "an editor's line\n")

    monkeypatch.setattr(note_identity.shutil, "copymode", editor_saves_now)

    report = note_id_migration.migrate(docs, apply=True)

    assert "an editor's line" in mine.read_text() and "uid" not in _fm(mine)
    assert report.skipped and okf.is_uid(_fm(other)["uid"])


def test_migrate_ids_help_says_to_close_editors_and_take_a_backup():
    out = CliRunner().invoke(cli, ["migrate-ids", "--help"]).output

    flat = " ".join(out.lower().split())
    assert "close any editor" in flat and "backup" in flat


# ── codex round 1 ───────────────────────────────────────────────────────────

_UID_A, _UID_B = "01ARZ3NDEKTSV4RRFFQ69G5FAV", "01BX5ZZKBKACTAV9WEVGEMMVRZ"


def test_codex2_two_notes_with_one_uid_refuse_an_external_edit_even_with_force(kb, tmp_path):
    docs = kb / "documents"
    (docs / "a-copy.md").write_text(_note("Twin", "x", uid=_UID_A))
    (docs / "b-copy.md").write_text(_note("Twin", "x", uid=_UID_A))
    before = {p: p.read_bytes() for p in _files(kb)}
    src = tmp_path / "src.md"
    src.write_text(_note("Twin", "edited", uid=_UID_A))

    result = CliRunner().invoke(cli, ["add", str(src), "--force"])

    assert result.exit_code == 2, result.output
    assert {p: p.read_bytes() for p in _files(kb)} == before


def test_codex3_an_overwrite_that_cannot_keep_the_destination_uid_is_refused(kb, tmp_path):
    docs = kb / "documents"
    dest = docs / "old-note.md"
    dest.write_text(_note("Old", "v1", id="lrn-old-909090", uid=_UID_A))
    before = dest.read_bytes()
    src = tmp_path / "src.md"
    src.write_text("---\ntitle: Old\ncategory: patterns\nkey_insight: k\nid: lrn-old-909090\n"
                   f"uid: |\n  {_UID_B}\n---\n\nv2\n")

    result = CliRunner().invoke(cli, ["add", str(src), "--force"])

    assert result.exit_code == 2, result.output
    assert dest.read_bytes() == before and _UID_A in dest.read_text()      # identity is permanent


def test_codex4_an_in_place_edit_made_stale_while_waiting_for_the_lock_is_refused(kb, monkeypatch):
    note = kb / "documents" / "mine.md"
    note.write_text(_note("Mine", "v1", uid=_UID_A))
    real_acquire = note_identity.acquire_kb_write_lock

    def edit_arrives_while_we_wait(docs_dir, wait_s):
        handle = real_acquire(docs_dir, wait_s)
        note.write_text(_note("Mine", "v1 plus an intervening edit", uid=_UID_A))   # someone got in first
        return handle

    monkeypatch.setattr(note_identity, "acquire_kb_write_lock", edit_arrives_while_we_wait)

    result = CliRunner().invoke(cli, ["add", str(note)])        # read before the lock, written after it

    assert result.exit_code == 2, result.output
    assert "intervening edit" in note.read_text()               # the intervening edit survived


def test_codex5_a_symlinked_legacy_name_is_never_the_target_of_an_add(kb, tmp_path):
    docs = kb / "documents"
    real = tmp_path / "elsewhere.md"
    real.write_text(_note("Linked", "body", uid=_UID_A))
    legacy = docs / f"{generate_document_id('Linked', 'body')}.md"
    legacy.symlink_to(real)
    src = tmp_path / "src.md"
    src.write_text(_note("Linked", "body"))

    result = CliRunner().invoke(cli, ["add", str(src), "--force"])

    assert result.exit_code == 0, result.output
    assert legacy.is_symlink() and real.read_text() == _note("Linked", "body", uid=_UID_A)
    assert len([p for p in _files(kb) if not p.is_symlink()]) == 1       # a new note was made instead


def test_codex5_a_symlinked_legacy_name_is_never_the_target_of_a_fleet_import(kb, tmp_path):
    docs = kb / "documents"
    importer_mod.ingest(FIXTURES, ["patterns"])
    notes = _files(kb)
    assert notes
    outside = tmp_path / "outside"
    outside.mkdir()
    links = {}
    for p in notes:                          # every imported note becomes a link at its own legacy-style name
        target = outside / p.name
        target.write_bytes(p.read_bytes())
        p.unlink()
    for doc in importer_mod._iter_docs(FIXTURES, ["patterns"], importer_mod.ImportResult()):
        link = docs / f"{generate_document_id(doc.title, doc.body)}.md"
        link.symlink_to(next(iter(outside.iterdir())))
        links[link] = next(iter(outside.iterdir()))

    importer_mod.ingest(FIXTURES, ["patterns"])

    assert links and all(link.is_symlink() for link in links)               # a link is never replaced by a file


def test_codex6_a_fleet_import_does_not_reread_the_whole_kb_for_every_document(kb, tmp_path, monkeypatch):
    n = 40
    src = tmp_path / "fleet-many"
    src.mkdir()
    (src / "discoveries.jsonl").write_text("\n".join(json.dumps({
        "id": f"d{i}", "agent": "bot", "ts": "2026-06-01T12:00:00+00:00",
        "problem": f"Distinct problem number {i} with its own words {i * 7919}",
        "solution": f"A distinct solution {i} that is long enough to count", "tags": ["x"], "confidence": 0.8,
    }) for i in range(n)) + "\n")
    reads = {"n": 0}
    real = note_identity.read_text

    def counting(path):
        reads["n"] += 1
        return real(path)

    monkeypatch.setattr(note_identity, "read_text", counting)

    result = importer_mod.ingest(src, ["discoveries"])

    assert result.imported == n and result.errors == 0
    assert reads["n"] < 4 * n, reads["n"]                                  # not about n*n/2


def test_codex6_a_note_another_writer_adds_during_a_fleet_import_is_still_seen(kb, tmp_path, monkeypatch):
    src = tmp_path / "fleet-two"
    src.mkdir()
    (src / "discoveries.jsonl").write_text("\n".join(json.dumps({
        "id": f"d{i}", "agent": "bot", "ts": "2026-06-01T12:00:00+00:00",
        "problem": f"Problem {i} {i * 31}", "solution": f"Solution text {i} long enough", "tags": ["x"], "confidence": 0.8,
    }) for i in range(2)) + "\n")
    importer_mod.ingest(src, ["discoveries"])
    planted = {p.name: p.read_bytes() for p in _files(kb)}
    for p in _files(kb):
        p.unlink()
    real_lock = note_identity.kb_write_lock
    done = {"x": False}
    from contextlib import contextmanager

    @contextmanager
    def other_writer(docs_dir, wait_s=0.0):
        with real_lock(docs_dir, wait_s):
            if not done["x"]:
                done["x"] = True
                for name, data in planted.items():
                    (Path(docs_dir) / name).write_bytes(data)
            yield

    monkeypatch.setattr(note_identity, "kb_write_lock", other_writer)

    again = importer_mod.ingest(src, ["discoveries"])

    assert {p.name for p in _files(kb)} == set(planted) and again.errors == 0


# ── codex round 2 ───────────────────────────────────────────────────────────


def _two_doc_source(tmp_path):
    src = tmp_path / "fleet-window"
    src.mkdir()
    rows = [{"id": f"w{i}", "agent": "bot", "ts": "2026-06-01T12:00:00+00:00",
             "problem": f"Window problem {i} {i * 4099}", "solution": f"Window solution text {i} long enough",
             "tags": ["x"], "confidence": 0.8} for i in range(2)]
    (src / "discoveries.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return src


def test_codex2_3_a_note_another_importer_creates_after_our_lock_is_released_is_still_seen(kb, tmp_path, monkeypatch):
    src = _two_doc_source(tmp_path)
    docs = list(importer_mod._iter_docs(src, ["discoveries"], importer_mod.ImportResult()))
    second = docs[1]
    real_lock = note_identity.kb_write_lock
    state = {"locks": 0}
    from contextlib import contextmanager

    @contextmanager
    def other_writer_after_release(docs_dir, wait_s=0.0):
        with real_lock(docs_dir, wait_s):
            yield
        state["locks"] += 1
        if state["locks"] == 1:      # right after our first create's lock is released
            uid = okf.new_uid()
            stem = okf.note_stem(second.title, uid)
            (Path(docs_dir) / f"{stem}.md").write_bytes(second.render(stem, 1, uid).encode("utf-8"))

    monkeypatch.setattr(note_identity, "kb_write_lock", other_writer_after_release)
    monkeypatch.setattr(importer_mod, "_write_sidecar", lambda *a, **k: None)   # a sidecar write would move the folder by luck

    result = importer_mod.ingest(src, ["discoveries"])

    assert result.errors == 0 and len(_files(kb)) == 2          # the second document found the planted note
    assert result.imported == 1 and result.deduped == 1


def test_codex2_3_the_index_sees_a_same_size_replace_that_keeps_the_timestamps(kb):
    docs_dir = kb / "documents"
    first = docs_dir / "a.md"
    first.write_text("---\ncontent_hash: aaaaaaaa\n---\nx\n")
    index = importer_mod._HashIndex(docs_dir)
    assert index.get("aaaaaaaa") == first and index.get("bbbbbbbb") is None
    st = first.stat()
    folder = docs_dir.stat()
    tmp = docs_dir / ".swap"
    tmp.write_text("---\ncontent_hash: bbbbbbbb\n---\nx\n")     # same size, a different hash
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(tmp, first)
    os.utime(docs_dir, ns=(folder.st_atime_ns, folder.st_mtime_ns))   # a coarse clock: nothing else moved

    index.refresh()

    assert index.get("bbbbbbbb") == first and index.get("aaaaaaaa") is None


def test_codex2_3_lookups_by_hash_follow_creates_replaces_and_removals(kb):
    docs_dir = kb / "documents"
    for i in range(30):
        (docs_dir / f"n{i}.md").write_text(f"---\ncontent_hash: h{i}\n---\nx\n")
    index = importer_mod._HashIndex(docs_dir)
    assert [index.get(f"h{i}") for i in range(30)] == [docs_dir / f"n{i}.md" for i in range(30)]

    (docs_dir / "n7.md").unlink()                                        # removed
    (docs_dir / "n8.md.tmp").write_text("---\ncontent_hash: h8x\n---\nx\n")
    os.replace(docs_dir / "n8.md.tmp", docs_dir / "n8.md")               # replaced by another note
    (docs_dir / "n99.md").write_text("---\ncontent_hash: h99\n---\nx\n")   # added by someone else
    index.refresh()

    assert index.get("h7") is None and index.get("h8") is None
    assert index.get("h8x") == docs_dir / "n8.md" and index.get("h99") == docs_dir / "n99.md"
    assert index.get("h9") == docs_dir / "n9.md"


def test_codex2_4_a_retry_that_lands_on_an_existing_note_never_overwrites_an_edit_made_meanwhile(
        kb, tmp_path, monkeypatch):
    docs = kb / "documents"
    existing = docs / "existing.md"
    existing.write_text(_note("Clash", "v1", uid=_UID_A))
    real_resolve = learnings_cli._resolve_note_target
    calls = {"n": 0}

    def racing(docs_dir, source, frontmatter, body):
        calls["n"] += 1
        if calls["n"] == 1:      # first a free name, which is then taken meanwhile
            return (okf.new_uid(), docs / "taken-name.md", "new")
        return (_UID_A, existing, "uid")

    monkeypatch.setattr(learnings_cli, "_resolve_note_target", racing)
    real_stored = learnings_cli._stored_text

    def editor_saves_first(*args, **kw):
        out = real_stored(*args, **kw)
        existing.write_text(existing.read_text() + "\nan editor's line\n")     # after the target was read
        return out

    monkeypatch.setattr(learnings_cli, "_stored_text", editor_saves_first)
    (docs / "taken-name.md").write_text("someone else's")
    src = tmp_path / "src.md"
    src.write_text(_note("Clash", "v2", uid=_UID_A))

    result = CliRunner().invoke(cli, ["add", str(src), "--force"])

    assert result.exit_code == 2, result.output
    assert "an editor's line" in existing.read_text() and "v2" not in existing.read_text()


def test_codex2_4_a_destination_that_cannot_be_read_is_never_overwritten(kb, tmp_path, monkeypatch):
    docs = kb / "documents"
    dest = docs / "dest.md"
    dest.write_text(_note("Dest", "v1", uid=_UID_A))
    before = dest.read_bytes()
    real = note_identity.read_bytes
    monkeypatch.setattr(note_identity, "read_bytes", lambda p: None if Path(p).name == "dest.md" else real(p))
    src = tmp_path / "src.md"
    src.write_text(_note("Dest", "v2", uid=_UID_A))

    result = CliRunner().invoke(cli, ["add", str(src), "--force"])

    assert result.exit_code == 2, result.output
    assert dest.read_bytes() == before


def test_codex2_5_an_in_place_add_of_a_copied_note_is_refused(kb):
    docs = kb / "documents"
    a = docs / "a.md"
    a.write_text(_note("Copied", "x", uid=_UID_A))
    b = docs / "b.md"
    b.write_bytes(a.read_bytes())              # cp a.md b.md
    before = (a.read_bytes(), b.read_bytes())

    result = CliRunner().invoke(cli, ["add", str(b)])

    assert result.exit_code == 2, result.output
    assert (a.read_bytes(), b.read_bytes()) == before


def test_codex2_6_an_in_place_add_never_ends_with_a_uid_it_could_not_write(kb):
    docs = kb / "documents"
    note = docs / "odd.md"
    text = okf.normalize_note(_note("Odd", "x", uid=_UID_A), actor="t/1", now="2026-01-01T00:00:00Z")
    note.write_text(text.replace(f"uid: {_UID_A}", f"uid: |\n  {_UID_A}"))
    before = note.read_bytes()

    result = CliRunner().invoke(cli, ["add", str(note)])

    assert result.exit_code == 2, result.output
    assert note.read_bytes() == before


def _same_text_source(tmp_path):
    src = tmp_path / "fleet-same"
    src.mkdir()
    row = {"agent": "bot", "ts": "2026-06-01T12:00:00+00:00", "problem": "The very same problem twice",
           "solution": "The very same solution, long enough to count", "tags": ["x"], "confidence": 0.8}
    (src / "discoveries.jsonl").write_text("\n".join(json.dumps({**row, "id": f"s{i}"}) for i in range(2)) + "\n")
    return src


def test_codex2_7_a_note_deleted_mid_batch_is_recreated_not_counted_as_a_duplicate(kb, tmp_path, monkeypatch):
    src = _same_text_source(tmp_path)
    real_create = note_identity.create_note
    first = {"done": False}

    def create_then_someone_deletes_it(path, data):
        real_create(path, data)
        if not first["done"]:
            first["done"] = True
            os.unlink(path)                   # gone before the second document is looked up

    monkeypatch.setattr(note_identity, "create_note", create_then_someone_deletes_it)
    result = importer_mod.ingest(src, ["discoveries"])
    monkeypatch.setattr(note_identity, "create_note", real_create)

    assert result.errors == 0
    assert result.deduped == 0 and result.imported == 2               # nothing was silently lost
    assert len(_files(kb)) == 1


def _one_doc_source(tmp_path, text="The one problem", name="one-doc"):
    src = tmp_path / name
    src.mkdir()
    row = {"id": "s0", "agent": "bot", "ts": "2026-06-01T12:00:00+00:00", "problem": text,
           "solution": "The one solution, long enough to count", "tags": ["x"], "confidence": 0.8}
    (src / "discoveries.jsonl").write_text(json.dumps(row) + "\n")
    return src


def test_codex2_7_an_edit_made_while_the_bump_is_building_its_text_is_kept(kb, tmp_path, monkeypatch):
    src = _one_doc_source(tmp_path)
    importer_mod.ingest(src, ["discoveries"])
    (note,) = _files(kb)
    real_dump = importer_mod.yaml.safe_dump
    fired = {"n": 0}

    def editor_saves_during_the_bump(*args, **kw):
        fired["n"] += 1
        if fired["n"] == 1:
            note.write_text(note.read_text() + "\nan editor's line\n")
        return real_dump(*args, **kw)

    monkeypatch.setattr(importer_mod.yaml, "safe_dump", editor_saves_during_the_bump)
    again = importer_mod.ingest(src, ["discoveries"])

    assert again.errors == 0 and again.deduped == 1
    assert "an editor's line" in note.read_text()
    assert _fm(note)["occurrences"] == 2


# ── codex round 3 ───────────────────────────────────────────────────────────


def _flat(output: str) -> str:
    return " ".join(output.split())


_MULTILINE_KI = "---\ntitle: {title}\ncategory: patterns\nkey_insight: >\n  long\n  text\n---\n\nbody\n"


def _uid_named_note(docs: Path, title: str, uid: str) -> Path:
    path = docs / f"{okf.note_stem(title, uid)}.md"
    path.write_text(okf.normalize_note(_note(title, "x", uid=uid), actor="t/1", now="2026-01-01T00:00:00Z"))
    return path


def test_codex3_2_a_note_replaced_by_another_mid_bump_is_never_bumped_for_the_wrong_text(kb, tmp_path, monkeypatch):
    src = _one_doc_source(tmp_path)
    importer_mod.ingest(src, ["discoveries"])
    (note,) = _files(kb)
    other = tmp_path / "other.md"
    other.write_text(_note("Another note", "another body", content_hash="deadbeef", occurrences=1))
    real_dump = importer_mod.yaml.safe_dump
    fired = {"n": 0}

    def editor_swaps_the_note(*args, **kw):
        fired["n"] += 1
        if fired["n"] == 1:
            os.replace(other, note)           # a different note now has this name
        return real_dump(*args, **kw)

    monkeypatch.setattr(importer_mod.yaml, "safe_dump", editor_swaps_the_note)
    again = importer_mod.ingest(src, ["discoveries"])
    monkeypatch.setattr(importer_mod.yaml, "safe_dump", real_dump)

    swapped = note.read_text()
    assert "content_hash: deadbeef" in swapped and "occurrences: 1" in swapped      # not bumped for our text
    assert again.errors == 0 and again.imported == 1 and len(_files(kb)) == 2     # our text imported again


def test_codex3_2_two_concurrent_imports_of_one_note_leave_the_note_and_the_ledger_equal(kb, tmp_path, monkeypatch):
    import threading
    from reflect_kb.fleet import ledger as ledger_mod

    src = _one_doc_source(tmp_path)
    ledger = tmp_path / "ledger.json"
    importer_mod.ingest(src, ["discoveries"], ledger_file=ledger)
    (note,) = _files(kb)
    barrier = threading.Barrier(2, timeout=1.5)
    seen = threading.local()
    real_load = ledger_mod.load_ledger

    def load_after_meeting_the_other_importer(path=None):
        if not getattr(seen, "done", False):
            seen.done = True
            try:
                barrier.wait()           # both read the count together, unless the lock keeps them apart
            except threading.BrokenBarrierError:
                pass
        return real_load(path)

    monkeypatch.setattr(ledger_mod, "load_ledger", load_after_meeting_the_other_importer)
    results = []
    threads = [threading.Thread(target=lambda: results.append(
        importer_mod.ingest(src, ["discoveries"], ledger_file=ledger))) for _ in range(2)]
    [th.start() for th in threads]
    [th.join(30) for th in threads]
    monkeypatch.setattr(ledger_mod, "load_ledger", real_load)

    assert len(results) == 2 and all(r.errors == 0 and r.deduped == 1 for r in results)
    (entry,) = real_load(ledger)["entries"].values()
    assert entry["count"] == 3 and _fm(note)["occurrences"] == 3
    assert len(_files(kb)) == 1


@pytest.mark.parametrize("breaker", [
    lambda text: "---\ntitle: [broken\n" + text[len("---\n"):],                 # a flow value in a title
    lambda text: re.sub(r"(?m)^uid: .*$", "uid: [oops", text, count=1),           # the uid line mid-edit
], ids=["broken title", "broken uid line"])
def test_codex3_3_a_note_with_broken_yaml_is_not_duplicated_and_the_reason_is_reported(kb, tmp_path, breaker):
    src = _one_doc_source(tmp_path)
    importer_mod.ingest(src, ["discoveries"])
    (note,) = _files(kb)
    note.write_text(breaker(note.read_text()))                                      # mid-edit, unreadable
    before = note.read_bytes()

    again = importer_mod.ingest(src, ["discoveries"])

    assert len(_files(kb)) == 1 and note.read_bytes() == before
    assert again.imported == 0 and again.errors == 1
    detail = again.error_details[0]
    assert note.name in detail and "vanished" not in detail and "cannot be read" in detail


def test_codex3_3_a_note_that_keeps_changing_is_reported_as_changing_not_as_vanished(kb, tmp_path, monkeypatch):
    src = _one_doc_source(tmp_path)
    importer_mod.ingest(src, ["discoveries"])
    (note,) = _files(kb)
    real_dump = importer_mod.yaml.safe_dump

    def editor_saves_every_time(*args, **kw):
        note.write_text(note.read_text() + "\n.\n")
        return real_dump(*args, **kw)

    monkeypatch.setattr(importer_mod.yaml, "safe_dump", editor_saves_every_time)
    again = importer_mod.ingest(src, ["discoveries"])
    monkeypatch.setattr(importer_mod.yaml, "safe_dump", real_dump)

    assert len(_files(kb)) == 1                                   # never a second note for the same text
    assert again.imported == 0 and again.errors == 1
    assert "vanished" not in again.error_details[0] and "changed" in again.error_details[0]


def test_codex3_8_a_note_renamed_to_a_dot_name_is_not_imported_again(kb, tmp_path):
    src = _one_doc_source(tmp_path)
    importer_mod.ingest(src, ["discoveries"])
    (note,) = _files(kb)
    hidden = note.with_name(".archived.md")
    note.rename(hidden)
    assert note_identity.note_files(kb / "documents") == [hidden]       # identity and lifecycle see it

    again = importer_mod.ingest(src, ["discoveries"])

    assert again.imported == 0 and again.deduped == 1
    assert note_identity.note_files(kb / "documents") == [hidden]


def test_codex3_4_adding_the_original_passes_and_only_the_copy_is_refused(kb):
    docs = kb / "documents"
    original = _uid_named_note(docs, "Orig", _UID_A)
    copy_ = docs / "orig-copy.md"
    copy_.write_bytes(original.read_bytes())               # cp, a sync-conflict copy, a template
    before = original.read_bytes()

    ok = CliRunner().invoke(cli, ["add", str(original)])
    bad = CliRunner().invoke(cli, ["add", str(copy_)])

    assert ok.exit_code == 0, ok.output
    assert "orig-copy.md" in _flat(ok.output)               # the other carrier is named
    assert bad.exit_code == 2, bad.output
    assert original.name in _flat(bad.output) and "remove the uid" in _flat(bad.output).lower()
    assert original.read_bytes() == before and copy_.read_bytes() == before


def test_codex3_4_a_hard_link_is_a_separate_carrier(kb):
    docs = kb / "documents"
    original = _uid_named_note(docs, "Linked", _UID_A)
    link = docs / "link.md"
    os.link(original, link)

    result = CliRunner().invoke(cli, ["add", str(link)])

    assert result.exit_code == 2, result.output
    assert os.path.samefile(original, link)                 # nothing was replaced


def test_codex3_5_an_in_place_add_of_a_note_without_a_uid_line_warns_and_keeps_it(kb):
    docs = kb / "documents"
    note = docs / "legacy.md"
    note.write_text(_MULTILINE_KI.format(title="Legacy"))   # no uid line, and keys that cannot be rewritten
    before = note.read_bytes()

    result = CliRunner().invoke(cli, ["add", str(note)])

    assert result.exit_code == 0, result.output
    assert "migrate-ids" in _flat(result.output)
    assert note.read_bytes() == before


def test_codex3_6_porcelain_never_reports_a_uid_the_stored_note_does_not_carry(kb, tmp_path):
    src = tmp_path / "fresh.md"
    src.write_text(_MULTILINE_KI.format(title="Fresh"))      # keys cannot be added: stored as it is
    plain = tmp_path / "plain.md"
    plain.write_text(_note("Plain", "x"))

    odd = CliRunner().invoke(cli, ["add", str(src), "--porcelain"])
    fine = CliRunner().invoke(cli, ["add", str(plain), "--porcelain"])

    assert odd.exit_code == 0 and fine.exit_code == 0, odd.output + fine.output
    by_title = {_fm(n)["title"]: n for n in _files(kb)}
    for out, title in ((odd, "Fresh"), (fine, "Plain")):
        reported = [json.loads(line) for line in out.stdout.splitlines() if line.startswith("{")]
        stored = _fm(by_title[title]).get("uid")
        assert all(r["uid"] == stored for r in reported), (title, reported, stored)
    assert [line for line in fine.stdout.splitlines() if line.startswith("{")]      # a good note is reported


# ── codex round 4 ───────────────────────────────────────────────────────────


def test_codex4_2_an_overwrite_that_would_erase_the_notes_uid_is_refused(kb, tmp_path):
    docs = kb / "documents"
    dest = docs / "kept-note.md"
    dest.write_text(okf.normalize_note(_note("Kept", "old body", uid=_UID_A, id="lrn-kept-1"),
                                       actor="t/1", now="2026-01-01T00:00:00Z"))
    before = dest.read_bytes()
    src = tmp_path / "incoming.md"
    src.write_text("---\nid: lrn-kept-1\ntitle: Kept\ncategory: patterns\nkey_insight: >\n  long\n  text\n---\n\nnew body\n")

    result = CliRunner().invoke(cli, ["add", str(src), "--force"])

    assert result.exit_code == 2, result.output
    assert dest.read_bytes() == before                  # the permanent uid is still there
    assert _UID_A in dest.read_text()


def test_codex4_4_a_note_that_lost_its_content_hash_is_not_bumped_for_other_text(kb, tmp_path, monkeypatch):
    src = _one_doc_source(tmp_path)
    importer_mod.ingest(src, ["discoveries"])
    (note,) = _files(kb)
    other = tmp_path / "other.md"
    other.write_text(_note("Another note", "another body"))          # no content_hash at all
    before = other.read_bytes()
    real_lock = note_identity.kb_write_lock
    swapped = {"done": False}

    import contextlib

    @contextlib.contextmanager
    def lock_after_someone_swaps_the_note(folder, wait):
        if not swapped["done"]:
            swapped["done"] = True
            os.replace(other, note)           # between the index lookup and the bump's read
        with real_lock(folder, wait):
            yield

    monkeypatch.setattr(note_identity, "kb_write_lock", lock_after_someone_swaps_the_note)
    again = importer_mod.ingest(src, ["discoveries"])
    monkeypatch.setattr(note_identity, "kb_write_lock", real_lock)

    assert note.read_bytes() == before                                  # not bumped for our text
    assert again.errors == 0 and again.imported == 1 and len(_files(kb)) == 2
