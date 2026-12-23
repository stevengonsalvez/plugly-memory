"""Outbound privacy gate: what may leave a machine, and in what form."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from reflect_kb import okf, outbound
from reflect_kb.cli.learnings_cli import cli

NO_GITLEAKS = lambda text: None
Z = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4P5q6R7s8"  # 36 chars of key-looking body


def _yaml(value) -> str:
    return json.dumps(value)  # JSON is valid YAML


def make_note(kb: Path, name: str = "n.md", fm: dict | None = None, body: str = "Body.\n",
              sub: str | None = None, raw: str | None = None) -> Path:
    folder = kb / "documents" / (sub or "")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    if raw is None:
        head = {"title": "T", "created": "2026-01-01T00:00:00Z", **(fm or {})}
        raw = "---\n" + "".join(f"{k}: {_yaml(v)}\n" for k, v in head.items()) + "---\n\n" + body
    path.write_bytes(raw.encode("utf-8"))
    return path


def run_gate(path: Path, kb: Path, **kw):
    kw.setdefault("scan", NO_GITLEAKS)
    kw.setdefault("home", kb.parent / "home")
    return outbound.gate(path, kb, **kw)


@pytest.fixture
def kb(tmp_path: Path) -> Path:
    root = tmp_path / "kb"
    (root / "documents").mkdir(parents=True)
    return root


# ---------------------------------------------------------------- never shared

NEVER = {
    "reflect.db": "database",
    "reflect.db-wal": "database",
    "metrics.jsonl": "signals_history",
    "metrics-20261021T144825Z.jsonl.bak": "signals_history",
    "documents/x.history.yaml": "signals_history",
    "nano_graphrag_cache/kv_store.json": "index",
    "nano_graphrag_cache.build/a.json": "index",
    "nano_graphrag_cache.prev/a.json": "index",
    "nano_graphrag_cache.reindex.lock": "index",
    ".notes-write.lock": "locks",
    "server.log": "logs",
    "review-queue/slug.yaml": "review_queue",
    "archived/old.md": "archived",
    "archived/old.entities.yaml": "archived",
    ".forgotten/old.md": "forgotten",
    "documents/.forgotten/old.md": "forgotten",
    "documents/memories/proj/raw.md": "raw_originals",
    ".memory-ingest-log.yaml": "ingest_log",
    "shards/proj/documents/n.md": "archived" if False else "shards",
    ".venv/lib/x.py": "cache",
    "documents/.hidden.md": "hidden",
    "documents/sub/.tmp/n.md": "hidden",
    "notes.txt": "other",
    "documents/image.png": "other",
}


@pytest.mark.parametrize("rel,cls", sorted(NEVER.items()))
def test_never_shared_classes(kb, rel, cls):
    path = kb / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\ntitle: T\n---\nbody\n")
    assert outbound.classify(rel) == cls
    d = run_gate(path, kb)
    assert not d.allowed and d.text == ""
    assert d.reasons == [f"never_shared:{cls}"]


def test_candidates_are_notes_and_sidecars_in_documents_and_subfolders():
    assert outbound.classify("documents/a.md") == "note"
    assert outbound.classify("documents/a.entities.yaml") == "sidecar"
    assert outbound.classify("documents/proj/a.md") == "note"
    assert outbound.classify("documents/proj/deep/a.entities.yaml") == "sidecar"
    assert outbound.classify("a.md") == "other"  # not under documents/


def test_symlinked_note_is_held(kb, tmp_path):
    target = tmp_path / "outside.md"
    target.write_text("---\ntitle: T\n---\nx\n")
    link = kb / "documents" / "l.md"
    link.symlink_to(target)
    assert run_gate(link, kb).reasons == ["symlink"]


# ---------------------------------------------------------------- held whole

def test_visibility_local_is_held(kb):
    d = run_gate(make_note(kb, fm={"visibility": "local"}), kb)
    assert (d.allowed, d.reasons, d.text) == (False, ["visibility_local"], "")


def test_visibility_other_values_are_shared(kb):
    assert run_gate(make_note(kb, fm={"visibility": "shared"}), kb).allowed


@pytest.mark.parametrize("fm,sub", [
    ({"project": "Acme"}, None),
    ({"project_id": "acme"}, None),
    ({}, "acme"),
])
def test_excluded_project_is_held(kb, fm, sub):
    note = make_note(kb, fm=fm, sub=sub)
    assert run_gate(note, kb, exclude_projects=["acme"]).reasons == ["excluded_project"]
    assert run_gate(note, kb, exclude_projects=["other"]).allowed
    assert run_gate(note, kb).allowed


@pytest.fixture
def fresh_config(monkeypatch):
    """The plugin loader caches; give a test its own and restore the old one after."""
    monkeypatch.setattr(outbound._plugin_module("reflect_config"), "_CONFIG_CACHE", None)
    return lambda: monkeypatch.setattr(outbound._plugin_module("reflect_config"), "_CONFIG_CACHE", None)


def test_exclude_projects_comes_from_the_config_cascade(tmp_path, monkeypatch, fresh_config):
    home = tmp_path / "h"
    (home / ".reflect").mkdir(parents=True)
    (home / ".reflect" / "reflect.toml").write_text('[sync]\nexclude_projects = ["acme", " "]\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    assert outbound.exclude_projects_from_config() == ["acme"]
    (tmp_path / ".reflect.toml").write_text('[sync]\nexclude_projects = ["beta"]\n')
    fresh_config()
    assert outbound.exclude_projects_from_config() == ["beta"]  # project layer wins
    monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "gamma,delta")
    fresh_config()
    assert outbound.exclude_projects_from_config() == ["gamma", "delta"]


def test_exclude_projects_defaults_to_empty(tmp_path, monkeypatch, fresh_config):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("REFLECT_SYNC_EXCLUDE_PROJECTS", raising=False)
    assert outbound.exclude_projects_from_config() == []


@pytest.mark.parametrize("raw,reason", [
    ("---\ntitle: [unclosed\n---\nbody\n", "frontmatter_unparseable"),
    ("---\n- just\n- a list\n---\nbody\n", "frontmatter_unparseable"),
    ("no frontmatter at all\n", "no_frontmatter"),
])
def test_unparseable_frontmatter_is_held(kb, raw, reason):
    assert run_gate(make_note(kb, raw=raw), kb).reasons == [reason]


def test_undecodable_note_is_held(kb):
    path = kb / "documents" / "b.md"
    path.write_bytes(b"---\ntitle: T\n---\n\xff\xfe\n")
    assert run_gate(path, kb).reasons == ["unreadable"]


def test_tombstoned_notes_are_shared_like_any_note(kb):
    gone = make_note(kb, "a.md", fm={"status": "retired"})
    repl = make_note(kb, "b.md", fm={"status": "superseded", "superseded_by": "01ARZ3NDEKTSV4RRFFQ69G5FAV"})
    for note in (gone, repl):
        d = run_gate(note, kb)
        assert d.allowed and d.text == note.read_text()


# ---------------------------------------------------------------- secrets

def _secrets() -> dict[str, tuple[str, str]]:
    """family -> (text, expected reason); built at run time so no scanner sees a whole key."""
    pem = "-----BEGIN " + "RSA PRIVATE KEY-----\n" + Z + "\n-----END " + "RSA PRIVATE KEY-----"
    return {
        "anthropic": ("sk-ant-" + Z, "secret:anthropic_key"),
        "openai": ("sk-proj-" + Z, "secret:openai_key"),
        "github": ("ghp_" + Z, "secret:github_token"),
        "github_fine": ("github_pat_" + Z + Z, "secret:github_token"),
        "gitlab": ("glpat-" + Z[:24], "secret:gitlab_token"),
        "google": ("AIza" + Z, "secret:google_api_key"),
        "npm": ("npm_" + Z, "secret:npm_token"),
        "slack": ("xoxb-" + Z[:20], "secret:slack_token"),
        "slack_hook": ("https://hooks.slack" + ".com/services/T0/B0/" + Z[:16], "secret:slack_webhook"),
        "aws": ("AKIA" + "ABCDEFGHIJKLMNOP", "secret:aws_key"),
        "stripe": ("sk_" + "live_" + Z[:24], "secret:stripe_key"),
        "telegram": ("123456789:" + Z, "secret:telegram_token"),
        "jwt": ("eyJ" + "hbGciOi.eyJzdWIi" + "OiIx.c2lnbmF0dXJl", "secret:jwt"),
        "pem": (pem, "secret:private_key"),
        "bearer": ("Authorization: Bearer " + Z[:24], "secret:bearer_token"),
        "generic": ("AWS_SECRET_ACCESS_" + "KEY=" + Z[:20], "secret:generic_secret"),
        "scrub": ("pass" + "word=" + "hunter2hunter2", "secret:scrub"),
    }


@pytest.mark.parametrize("family", sorted(_secrets()))
def test_secret_family_holds_the_whole_note(kb, family):
    text, reason = _secrets()[family]
    note = make_note(kb, body=f"before\n{text}\nafter\n")
    d = run_gate(note, kb)
    assert not d.allowed and d.text == ""
    assert reason in d.reasons
    assert Z[:12] not in "".join(d.reasons)


def test_secret_in_frontmatter_holds_too(kb):
    note = make_note(kb, fm={"fix": "use " + _secrets()["github"][0]})
    assert "secret:github_token" in run_gate(note, kb).reasons


def test_secret_inside_a_private_span_is_stripped_not_held(kb):
    note = make_note(kb, body="ok <private>" + _secrets()["github"][0] + "</private> done\n")
    d = run_gate(note, kb)
    assert d.allowed and "ghp_" not in d.text


def test_non_secret_identifiers_do_not_hold(kb):
    body = "mail a@b.example host 10.1.2.3 id 123e4567-e89b-12d3-a456-426614174000 hash " + "a" * 40 + "\n"
    assert run_gate(make_note(kb, body=body), kb).allowed


def test_secret_in_sidecar_holds_the_sidecar_only(kb):
    note = make_note(kb, "n.md")
    side = kb / "documents" / "n.entities.yaml"
    side.write_text("document_id: n\nentities:\n  - name: " + _secrets()["github"][0] + "\n")
    assert run_gate(note, kb).allowed
    assert "secret:github_token" in run_gate(side, kb).reasons


def _fake_gitleaks(tmp_path: Path, monkeypatch, exit_for: dict[str, int]) -> None:
    if sys.platform == "win32":
        pytest.skip("shell stub")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "gitleaks"
    lines = ["#!/bin/sh", 'f=""', 'for a in "$@"; do f="$a"; done']
    for needle, code in exit_for.items():
        lines.append(f'grep -q {needle} "$f" && exit {code}')
    lines.append("exit 0")
    script.write_text("\n".join(lines) + "\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])


def test_gitleaks_absent_does_not_hold(kb, monkeypatch):
    monkeypatch.setattr(outbound.shutil, "which", lambda name: None)
    d = outbound.gate(make_note(kb), kb, home=kb.parent / "home")
    assert d.allowed
    assert outbound.scan_kb(kb, home=kb.parent / "home")["gitleaks"] == "absent"


def test_gitleaks_present_holds_on_a_hit_and_on_scanner_failure(kb, tmp_path, monkeypatch):
    _fake_gitleaks(tmp_path, monkeypatch, {"LEAKME": 1, "BROKEN": 2})
    clean = make_note(kb, "a.md", body="fine\n")
    leak = make_note(kb, "b.md", body="LEAKME\n")
    broken = make_note(kb, "c.md", body="BROKEN\n")
    home = kb.parent / "home"
    assert outbound.gate(clean, kb, home=home).allowed
    assert outbound.gate(leak, kb, home=home).reasons == ["secret:gitleaks"]
    assert outbound.gate(broken, kb, home=home).reasons == ["scan_error:gitleaks"]
    assert outbound.scan_kb(kb, home=home)["gitleaks"] == "used"


def test_gitleaks_scans_the_shared_text_not_the_local_one(kb, tmp_path, monkeypatch):
    _fake_gitleaks(tmp_path, monkeypatch, {"LEAKME": 1})
    note = make_note(kb, body="ok <private>LEAKME</private>\n")
    assert outbound.gate(note, kb, home=kb.parent / "home").allowed


# ---------------------------------------------------------------- shared form

@pytest.fixture
def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    (h / "code" / "app" / ".git").mkdir(parents=True)
    (h / "code" / "app" / "src").mkdir()
    (h / ".cfg" / ".git").mkdir(parents=True)
    return h


def test_unchanged_note_shares_its_exact_bytes(kb, home):
    note = make_note(kb, body="plain\r\nbody with crlf\r\n")
    d = run_gate(note, kb, home=home)
    assert d.allowed and d.text.encode() == note.read_bytes()
    assert not d.private_stripped and not d.paths_rewritten


def test_private_span_is_removed_and_local_note_is_untouched(kb, home):
    note = make_note(kb, body="keep <private>top secret plan</private> keep\n")
    before = note.read_bytes()
    d = run_gate(note, kb, home=home)
    assert d.allowed and d.private_stripped
    assert "top secret plan" not in d.text and "<private>" not in d.text
    assert "keep" in d.text
    assert note.read_bytes() == before


def test_unclosed_private_span_fails_closed(kb, home):
    note = make_note(kb, body="visible <private>never closed\nmore\n")
    d = run_gate(note, kb, home=home)
    assert "never closed" not in d.text


def test_private_span_that_eats_the_frontmatter_holds_the_note(kb, home):
    raw = "---\ntitle: T\nnote: <private>oops\n---\n\nbody\n"
    d = run_gate(make_note(kb, raw=raw), kb, home=home)
    assert d.reasons == ["frontmatter_broken_by_strip"]


def test_source_path_becomes_project_relative(kb, home):
    path = str(home / "code" / "app" / "src" / "a.py")
    note = make_note(kb, fm={"source_path": path})
    d = run_gate(note, kb, home=home)
    fm, _ = okf.parse_note(d.text)
    assert fm["source_path"] == "src/a.py" and d.paths_rewritten
    assert str(home) not in d.text
    assert str(home) in note.read_text()


@pytest.mark.parametrize("where", ["outside_project", "home_dotdir", "tmp", "no_project"])
def test_source_path_outside_a_project_is_dropped(kb, home, where):
    path = {
        "outside_project": str(home / "elsewhere" / "t.jsonl"),
        "home_dotdir": str(home / ".cfg" / "projects" / "t.jsonl"),
        "tmp": "/tmp/some/where.txt",
        "no_project": str(home / ".claude" / "projects" / "-x" / "s.jsonl"),
    }[where]
    d = run_gate(make_note(kb, fm={"source_path": path}), kb, home=home)
    fm, _ = okf.parse_note(d.text)
    assert d.allowed and "source_path" not in fm
    assert "projects" not in d.text and "where.txt" not in d.text


def test_relative_source_path_is_kept(kb, home):
    d = run_gate(make_note(kb, fm={"source_path": "src/a.py"}), kb, home=home)
    assert okf.parse_note(d.text)[0]["source_path"] == "src/a.py"


def test_session_id_becomes_a_short_hash(kb, home):
    note = make_note(kb, fm={"session_id": "11111111-2222-3333-4444-555555555555"})
    fm, _ = okf.parse_note(run_gate(note, kb, home=home).text)
    want = hashlib.sha256(b"11111111-2222-3333-4444-555555555555").hexdigest()[:12]
    assert fm["session_id"] == want


def test_provenance_and_okf_sources_are_rewritten_too(kb, home):
    inside = str(home / "code" / "app" / "src" / "a.py")
    outside = str(home / "x" / "t.jsonl")
    fm = {
        "provenance": {"source_tool": "claude", "source_path": outside, "session_id": "abc"},
        "sources": [
            {"id": "source", "resource": outside},
            {"id": "code", "resource": inside},
            {"id": "session", "resource": "session:abc"},
            {"id": "web", "resource": "https://example.com/x"},
        ],
    }
    d = run_gate(make_note(kb, fm=fm), kb, home=home)
    out, _ = okf.parse_note(d.text)
    assert out["provenance"] == {"source_tool": "claude",
                                 "session_id": hashlib.sha256(b"abc").hexdigest()[:12]}
    assert [s["resource"] for s in out["sources"]] == [
        "src/a.py", "session:" + hashlib.sha256(b"abc").hexdigest()[:12], "https://example.com/x"]
    assert str(home) not in d.text


def test_home_prefix_anywhere_becomes_tilde(kb, home):
    body = f"see {home}/notes/x.md and (\"{home}\") but not {home}er/x or /mnt{home}/y\n"
    d = run_gate(make_note(kb, body=body), kb, home=home)
    assert "see ~/notes/x.md" in d.text and '("~")' in d.text
    assert f"{home}er/x" in d.text and f"/mnt{home}/y" in d.text
    assert d.paths_rewritten


def test_home_prefix_in_a_sidecar_becomes_tilde(kb, home):
    make_note(kb, "n.md")
    side = kb / "documents" / "n.entities.yaml"
    side.write_text(f"document_id: n\nnote: {home}/x\n")
    d = run_gate(side, kb, home=home)
    assert d.allowed and d.text == "document_id: n\nnote: ~/x\n"


def test_sidecar_follows_its_note(kb, home):
    held = make_note(kb, "a.md", fm={"visibility": "local"})
    (kb / "documents" / "a.entities.yaml").write_text("document_id: a\n")
    assert run_gate(kb / "documents" / "a.entities.yaml", kb, home=home).reasons == ["note_held"]
    (kb / "documents" / "z.entities.yaml").write_text("document_id: z\n")
    assert run_gate(kb / "documents" / "z.entities.yaml", kb, home=home).reasons == ["orphan_sidecar"]
    assert held.exists()


# ---------------------------------------------------------------- the report

def _tree_state(root: Path) -> dict[str, tuple]:
    state = {}
    for p in sorted(root.rglob("*")):
        st = p.lstat()
        digest = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() and not p.is_symlink() else ""
        state[str(p.relative_to(root))] = (st.st_mode, st.st_mtime_ns, st.st_size, digest)
    state["."] = (root.stat().st_mtime_ns,)
    return state


def _populate(kb: Path, home: Path) -> None:
    make_note(kb, "ok.md", fm={"source_path": str(home / "code" / "app" / "src" / "a.py")})
    make_note(kb, "priv.md", body="a <private>b</private>\n")
    make_note(kb, "local.md", fm={"visibility": "local"})
    make_note(kb, "leak.md", body=_secrets()["github"][0] + "\n")
    make_note(kb, "bad.md", raw="---\n[\n---\n")
    make_note(kb, "x.md", fm={"project": "acme"})
    (kb / "documents" / "ok.entities.yaml").write_text("document_id: ok\n")
    (kb / "documents" / "local.entities.yaml").write_text("document_id: local\n")
    for rel in ("reflect.db", "metrics.jsonl", "review-queue/q.yaml", "archived/a.md",
                "documents/memories/p/raw.md", ".memory-ingest-log.yaml",
                "nano_graphrag_cache/kv.json", "documents/.forgotten/f.md"):
        (kb / rel).parent.mkdir(parents=True, exist_ok=True)
        (kb / rel).write_text("x")


def test_scan_kb_counts_by_reason_and_class(kb, home):
    _populate(kb, home)
    r = outbound.scan_kb(kb, exclude_projects=["acme"], home=home, scan=NO_GITLEAKS)
    assert r["notes"] == {
        "total": 6, "share": 2, "held": 4,
        "held_by_reason": {"excluded_project": 1, "frontmatter_unparseable": 1,
                           "secret:github_token": 1, "secret:scrub": 1,
                           "visibility_local": 1},
        "private_spans_stripped": 1, "paths_rewritten": 1,
    }
    assert r["sidecars"]["total"] == 2 and r["sidecars"]["share"] == 1
    assert r["sidecars"]["held_by_reason"] == {"note_held": 1}
    assert r["never_shared"] == {
        "archived": 1, "database": 1, "forgotten": 1, "index": 1, "ingest_log": 1,
        "raw_originals": 1, "review_queue": 1, "signals_history": 1}
    assert r["excluded_projects"] == 1


def test_report_never_names_a_note_project_or_secret(kb, home):
    _populate(kb, home)
    out = json.dumps(outbound.scan_kb(kb, exclude_projects=["acme"], home=home, scan=NO_GITLEAKS))
    for leak in ("acme", "ok.md", "leak.md", "ghp_", str(kb)):
        assert leak not in out


def _sync_check(kb: Path, *args: str):
    return CliRunner().invoke(cli, ["sync", "check", "--kb", str(kb), *args])


def test_sync_check_writes_nothing_and_uses_no_network(kb, home, monkeypatch, tmp_path, fresh_config):
    _populate(kb, home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(tmp_path / "never-created"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(outbound, "gitleaks_scan", NO_GITLEAKS)
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: pytest.fail("network used"))
    before = _tree_state(kb)
    for args in ((), ("--json",)):
        result = _sync_check(kb, *args)
        assert result.exit_code == 0, result.output
    assert _tree_state(kb) == before
    assert not (tmp_path / "never-created").exists()


def test_sync_check_json_shape(kb, home, monkeypatch, tmp_path, fresh_config):
    _populate(kb, home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(outbound, "gitleaks_scan", NO_GITLEAKS)
    result = _sync_check(kb, "--json")
    report = json.loads(result.output)
    assert set(report) == {"notes", "sidecars", "never_shared", "gitleaks", "excluded_projects"}
    assert set(report["notes"]) == {"total", "share", "held", "held_by_reason",
                                    "private_spans_stripped", "paths_rewritten"}
    assert report["notes"]["total"] == 6 and report["notes"]["share"] + report["notes"]["held"] == 6


def test_sync_check_text_output_and_missing_documents(kb, home, monkeypatch, tmp_path, fresh_config):
    _populate(kb, home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(outbound, "gitleaks_scan", NO_GITLEAKS)
    out = _sync_check(kb).output
    assert "notes: 6 total" in out and "held: visibility_local: 1" in out
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _sync_check(empty).exit_code == 2


# ---------------------------------------------------------------- .gitignore

NOT_COVERED_BY_GITIGNORE = {"other", "hidden_note", "git_metadata"}


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_gitignore_keeps_every_never_shared_class_out_and_notes_in(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / ".gitignore").write_text(outbound.kb_gitignore_text())
    ignored, kept = [], []
    for rel, cls in NEVER.items():
        if cls == "other":
            continue
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x")
        ignored.append(rel)
    for rel in ("documents/a.md", "documents/a.entities.yaml", "documents/proj/b.md",
                "documents/memoriesish/c.md", "documents/models/d.md"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x")
        kept.append(rel)
    for rel in ignored:
        hit = subprocess.run(["git", "check-ignore", "-q", rel], cwd=repo, check=False)
        assert hit.returncode == 0, f"not ignored: {rel}"
    for rel in kept:
        hit = subprocess.run(["git", "check-ignore", "-q", rel], cwd=repo, check=False)
        assert hit.returncode == 1, f"wrongly ignored: {rel}"
        assert outbound.classify(rel) in ("note", "sidecar")


def test_gitignore_text_keeps_the_legacy_entries_first():
    lines = outbound.kb_gitignore_lines()
    assert lines[:4] == [".venv/", "__pycache__/", "*.pyc", "nano_graphrag_cache/"]
    assert len(lines) == len(set(lines))
    assert outbound.LOCK_NAME in lines


def test_init_writes_the_full_ignore_list_for_a_new_kb(tmp_path, monkeypatch):
    repo = tmp_path / "fresh"
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(repo))
    monkeypatch.setenv("HOME", str(tmp_path))
    result = CliRunner().invoke(cli, ["init"])
    assert result.exit_code == 0, result.output
    assert (repo / ".gitignore").read_text() == outbound.kb_gitignore_text()


def test_init_leaves_an_existing_gitignore_alone(tmp_path, monkeypatch):
    repo = tmp_path / "old"
    repo.mkdir()
    (repo / ".gitignore").write_text("custom/\n")
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(repo))
    monkeypatch.setenv("HOME", str(tmp_path))
    CliRunner().invoke(cli, ["init"])
    assert (repo / ".gitignore").read_text() == "custom/\n"
