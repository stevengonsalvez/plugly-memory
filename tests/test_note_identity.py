"""Stable note ids: uid on every write path, edit in place, tombstones, migration.

Every test runs on a throwaway KB (GLOBAL_LEARNINGS_PATH + HOME under tmp_path).
"""

from __future__ import annotations

import hashlib
import json
import re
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
        "dupe-old": _note("Cache invalidation", "v1", id="lrn-cache-aaaaaa", created="2026-01-01T00:00:00Z"),
        "dupe-mid": _note("Cache invalidation rewritten", "v2", id="lrn-cache-aaaaaa", created="2026-02-01T00:00:00Z"),
        "dupe-new": _note("Cache invalidation final", "v3", id="lrn-cache-aaaaaa", created="2026-03-01T00:00:00Z"),
        "t-old": _note("Use  Retries!", "a", created="2026-01-01T00:00:00Z"),
        "t-new": _note("use retries", "b", created="2026-02-01T00:00:00Z"),
        "hook-1": _note("Mini-learning: Bash correction", "x", id="lrn-mini-1-aaaaaaaa", created="2026-01-01T00:00:00Z"),
        "hook-2": _note("Mini-learning: Bash correction", "y", id="lrn-mini-2-bbbbbbbb", created="2026-01-02T00:00:00Z"),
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
    assert counts["files before"] == counts["files after"] == 11
    assert counts["notes given a uid"] == 9      # every note with frontmatter but the one that has a uid
    assert counts["groups folded"] == 2          # id group of 3, title group of 2
    assert counts["notes superseded"] == 3
    assert "mode: dry-run" in result.output
    assert _snapshot(copy) == before


def test_apply_adds_uids_folds_duplicates_keeps_every_file_and_is_idempotent(copy):
    paths = _seed_kb(copy)

    result = _migrate(copy, "--apply")

    assert result.exit_code == 0, result.output
    counts = _counts(result.output)
    assert counts["files before"] == counts["files after"] == 11
    assert len(_files(copy)) == 11

    fm = {name: _fm(p) for name, p in paths.items()}
    assert all(okf.is_uid(f["uid"]) for f in fm.values())
    assert fm["has-uid"]["uid"] == "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    live = fm["dupe-new"]
    assert "status" not in live
    for old in ("dupe-old", "dupe-mid"):
        assert fm[old]["status"] == "superseded" and fm[old]["superseded_by"] == live["uid"]
    assert fm["t-old"]["status"] == "superseded" and fm["t-old"]["superseded_by"] == fm["t-new"]["uid"]
    for untouched in ("t-new", "hook-1", "hook-2", "solo"):
        assert "status" not in fm[untouched]
    assert fm["gone"]["status"] == "superseded"
    assert paths["dupe-new"].read_text().endswith("\n\nv3\n")

    after = _snapshot(copy)
    second = _migrate(copy)
    assert {k: v for k, v in _counts(second.output).items() if k.startswith(("notes", "groups"))} == {
        "notes given a uid": 0, "groups folded": 0, "notes superseded": 0}
    assert _migrate(copy, "--apply").exit_code == 0
    assert _snapshot(copy) == after


def test_folded_list_in_the_output_has_no_titles_and_the_list_file_has_them(copy, tmp_path):
    _seed_kb(copy)
    listing = tmp_path / "folded.txt"

    result = _migrate(copy, "--apply", "--folded-list", str(listing))

    assert "Cache invalidation" not in result.output and "retries" not in result.output.lower()
    assert re.search(r"^  [0-9a-z]{8}/[0-9a-f]{8} <- [0-9a-z]{8}/[0-9a-f]{8}, ", result.output, re.MULTILINE)
    assert "Cache invalidation final" in listing.read_text()
    assert listing.stat().st_mode & 0o777 == 0o600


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

    assert len(_files(copy)) == 11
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


def test_titles_fold_only_within_the_same_scope(copy):
    docs = copy / "documents"
    (docs / "a.md").write_text(_note("Shared words", "1", scope="project-a", created="2026-01-01T00:00:00Z"))
    (docs / "b.md").write_text(_note("Shared words", "2", scope="project-b", created="2026-02-01T00:00:00Z"))
    (docs / "c.md").write_text(_note("Shared words", "3", scope="project-a", created="2026-03-01T00:00:00Z"))

    counts = _counts(_migrate(copy, "--apply").output)

    assert counts["groups folded"] == 1 and counts["notes superseded"] == 1
    assert _fm(docs / "a.md")["status"] == "superseded" and "status" not in _fm(docs / "b.md")


def test_a_note_edited_during_the_run_is_left_alone(copy, monkeypatch):
    from reflect_kb import note_id_migration

    paths = _seed_kb(copy)
    target = paths["solo"]
    reads: dict[Path, int] = {}
    real = note_identity.read_text

    def racing(path):
        reads[path] = reads.get(path, 0) + 1
        text = real(path)
        return text + "edited elsewhere\n" if path == target and reads[path] > 1 and text else text

    monkeypatch.setattr(note_id_migration.note_identity, "read_text", racing)

    report = note_id_migration.migrate(copy / "documents", apply=True)

    assert "uid" not in _fm(target) and len(report.skipped) == 1
    assert okf.is_uid(_fm(paths["has-uid"])["uid"]) and okf.is_uid(_fm(paths["t-new"])["uid"])


def test_find_note_follows_a_multi_hop_superseded_by_chain(kb):
    docs = kb / "documents"
    u1, u2, u3 = okf.new_uid(), okf.new_uid(), okf.new_uid()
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
