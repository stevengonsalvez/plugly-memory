"""Outbound privacy gate: what may leave a machine, and in what form."""

from __future__ import annotations

import hashlib
import json
import os
import re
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
from reflect_kb.outbound import Policy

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
    kw.setdefault("policy", Policy())
    kw.setdefault("home", kb.parent / "home")
    return outbound.gate(path, kb, **kw)


@pytest.fixture
def kb(tmp_path: Path) -> Path:
    root = tmp_path / "kb"
    (root / "documents").mkdir(parents=True)
    return root


@pytest.fixture
def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    return h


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
    "documents/Memories/proj/raw.md": "raw_originals",
    "documents/MEMORIES/raw.md": "raw_originals",
    ".memory-ingest-log.yaml": "ingest_log",
    "shards/proj/documents/n.md": "shards",
    ".venv/lib/x.py": "cache",
    "documents/.hidden.md": "hidden",
    "documents/sub/.tmp/n.md": "hidden",
    "documents/sub/archived/n.md": "archived",
    "notes.txt": "other",
    ".env": "other",
    ".reflect.toml": "other",
    "FOO.DB": "database",
    "documents/image.png": "other",
    "documents/data.json": "other",
    "Documents/x.md": "other",
    "a.md": "other",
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
    assert outbound.classify("documents/A.MD") == "note"
    assert outbound.classify("documents/a.entities.yaml") == "sidecar"
    assert outbound.classify("documents/proj/a.md") == "note"
    assert outbound.classify("documents/proj/deep/a.entities.yaml") == "sidecar"
    assert outbound.classify("documents/memories.md") == "note"
    assert outbound.classify("documents/x.log.md") == "note"


def test_dotdot_never_reaches_a_raw_original(kb):
    raw = make_note(kb, "raw.md", sub="memories/acme")
    (kb / "documents" / "sub").mkdir()
    sneaky = kb / "documents" / "sub" / ".." / "memories" / "acme" / "raw.md"
    assert sneaky.exists() and raw.exists()
    assert run_gate(sneaky, kb).reasons == ["never_shared:other"]
    assert run_gate(kb / "documents" / ".." / "archived" / "x.md", kb).allowed is False


def test_symlinked_leaf_is_held(kb, tmp_path):
    target = tmp_path / "outside.md"
    target.write_text("---\ntitle: T\n---\nx\n")
    link = kb / "documents" / "l.md"
    link.symlink_to(target)
    assert run_gate(link, kb).reasons == ["symlink"]


def test_symlinked_folder_cannot_smuggle_a_raw_original(kb):
    make_note(kb, "raw.md", sub="memories/acme", body="raw original\n")
    (kb / "documents" / "notes").symlink_to(Path("memories") / "acme")
    via_link = kb / "documents" / "notes" / "raw.md"
    assert via_link.read_text().endswith("raw original\n")
    d = run_gate(via_link, kb)
    assert not d.allowed and d.reasons == ["symlink"] and d.text == ""


def test_symlinked_folder_to_outside_the_kb_is_held(kb, tmp_path):
    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "p.md").write_text("---\ntitle: T\n---\nsecret plans\n")
    (kb / "documents" / "docs").symlink_to(outside)
    assert run_gate(kb / "documents" / "docs" / "p.md", kb).reasons == ["symlink"]


def test_symlinked_kb_root_still_works(kb, tmp_path):
    note = make_note(kb)
    link = tmp_path / "kb-link"
    link.symlink_to(kb)
    assert run_gate(link / "documents" / note.name, link).allowed


def test_hard_link_to_a_raw_original_is_held(kb):
    raw = make_note(kb, "raw.md", sub="memories/acme", body="raw original\n")
    (kb / "documents" / "notes").mkdir()
    link = kb / "documents" / "notes" / "raw.md"
    os.link(raw, link)
    assert run_gate(link, kb).reasons == ["hardlink"]


def test_oversized_note_is_held(kb, monkeypatch):
    monkeypatch.setattr(outbound, "MAX_NOTE_BYTES", 100)
    assert run_gate(make_note(kb, body="x" * 500), kb).reasons == ["too_large"]


def test_non_regular_file_is_held(kb):
    if not hasattr(os, "mkfifo"):
        pytest.skip("no fifo")
    fifo = kb / "documents" / "f.md"
    os.mkfifo(fifo)
    assert run_gate(fifo, kb).reasons == ["unreadable"]  # and it does not block on a reader-less fifo


# ---------------------------------------------------------------- visibility

def test_visibility_local_is_held(kb):
    d = run_gate(make_note(kb, fm={"visibility": "local"}), kb)
    assert (d.allowed, d.reasons, d.text) == (False, ["visibility_local"], "")


@pytest.mark.parametrize("fm", [
    {"visibility": "Local"},
    {"Visibility": "local"},
    {"VISIBILITY": "local"},
])
def test_visibility_local_in_any_case_is_held(kb, fm):
    assert run_gate(make_note(kb, fm=fm), kb).reasons == ["visibility_local"]


@pytest.mark.parametrize("value", [["local"], "private", "local-only", "team-only", "", None, 0, True, "none"])
def test_unknown_visibility_is_held(kb, value):
    d = run_gate(make_note(kb, fm={"visibility": value}), kb)
    assert not d.allowed and d.reasons == ["visibility_unknown"]


@pytest.mark.parametrize("value", ["shared", "public", "Shared"])
def test_known_shared_visibility_is_shared(kb, value):
    assert run_gate(make_note(kb, fm={"visibility": value}), kb).allowed


def test_unclosed_frontmatter_is_held(kb):
    # the fence is glued to a value (legacy shape), so the keys below it read as body
    raw = '---\ntitle: "T"---\n\nvisibility: local\nbody\n'
    assert okf.has_frontmatter(raw)
    assert run_gate(make_note(kb, raw=raw), kb).reasons == ["frontmatter_unclosed"]


def test_absent_visibility_is_shared(kb):
    assert run_gate(make_note(kb), kb).allowed


def test_a_second_visibility_key_in_other_case_still_holds(kb):
    d = run_gate(make_note(kb, fm={"visibility": "shared", "Visibility": "local"}), kb)
    assert not d.allowed and d.reasons == ["duplicate_key"]


# ---------------------------------------------------------------- projects

@pytest.mark.parametrize("fm,sub", [
    ({"project": "Acme"}, None),
    ({"project_id": "acme"}, None),
    ({"project": ["web", "ACME"]}, None),
    ({"project": "/home/u/src/acme"}, None),
    ({"project": "C:\\src\\acme"}, None),
    ({"project_id": ["x", ["y", "acme"]]}, None),
    ({}, "acme"),
    ({}, "Acme/deep/er"),
    ({}, "team/acme"),
])
def test_excluded_project_is_held(kb, fm, sub):
    note = make_note(kb, fm=fm, sub=sub)
    held = Policy(frozenset({"acme"}))
    assert run_gate(note, kb, policy=held).reasons == ["excluded_project"]
    assert run_gate(note, kb, policy=Policy(frozenset({"other"}))).allowed
    assert run_gate(note, kb).allowed


@pytest.mark.parametrize("fm", [
    {"source_path": "/home/u/src/acme/a.py"},
    {"provenance": {"source_path": "/home/u/Acme/x/a.py"}},
    {"sources": [{"id": "s", "resource": "C:\\work\\acme\\a.py"}]},
    {"sources": ["/home/u/acme/a.py"]},
    {"provenance": {"source_tool": "claude", "note_origin": "/home/u/acme/x"}},
])
def test_exclusion_also_matches_folders_in_source_paths(kb, fm):
    note = make_note(kb, fm=fm)
    assert run_gate(note, kb, policy=Policy(frozenset({"acme"}))).reasons == ["excluded_project"]
    plain_string_source = isinstance(fm.get("sources", [{}])[0], str)
    assert run_gate(note, kb).allowed is not plain_string_source


# ---------------------------------------------------------------- config

def _config_env(tmp_path, monkeypatch):
    home = tmp_path / "h"
    (home / ".reflect").mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(work)
    for var in ("REFLECT_SYNC_EXCLUDE_PROJECTS", "REFLECT_CONFIG", "REFLECT_STATE_DIR"):
        monkeypatch.delenv(var, raising=False)
    return home / ".reflect" / "reflect.toml", work / ".reflect.toml"


def test_exclusions_are_the_union_of_every_layer(tmp_path, monkeypatch):
    user, project = _config_env(tmp_path, monkeypatch)
    user.write_text('[sync]\nexclude_projects = ["Acme", " "]\n')
    assert outbound.load_policy().exclude_projects == {"acme"}
    project.write_text('[sync]\nexclude_projects = []\n')  # an empty list must not erase the user's
    assert outbound.load_policy().exclude_projects == {"acme"}
    project.write_text('[sync]\nexclude_projects = ["beta"]\n')
    monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "gamma, delta")
    assert outbound.load_policy().exclude_projects == {"acme", "beta", "gamma", "delta"}


def test_policy_defaults(tmp_path, monkeypatch):
    _config_env(tmp_path, monkeypatch)
    assert outbound.load_policy() == Policy(frozenset(), False)


@pytest.mark.parametrize("toml", [
    '[sync]\nexclude_projects = "acme"\n',
    '[sync]\nexclude_projects = [1, 2]\n',
    '[sync]\nexclude_projects = 3\n',
    'sync = "x"\n',
    '[sync]\nallow_without_gitleaks = "yes"\n',
])
def test_malformed_sync_config_is_an_error(tmp_path, monkeypatch, toml):
    user, _project = _config_env(tmp_path, monkeypatch)
    user.write_text(toml)
    with pytest.raises(outbound.OutboundConfigError):
        outbound.load_policy()


@pytest.mark.parametrize("layer", ["user", "project"])
def test_unparseable_config_layer_refuses(tmp_path, monkeypatch, kb, layer):
    user, project = _config_env(tmp_path, monkeypatch)
    user.write_text('[sync]\nexclude_projects = ["acme"]\n')
    {"user": user, "project": project}[layer].write_text("[sync\nthis is not toml\n")
    note = make_note(kb)
    with pytest.raises(outbound.OutboundConfigError):
        outbound.gate(note, kb, scan=NO_GITLEAKS)  # no policy given: read the config, refuse
    with pytest.raises(outbound.OutboundConfigError):
        outbound.scan_kb(kb, scan=NO_GITLEAKS)
    result = CliRunner().invoke(cli, ["sync", "check", "--kb", str(kb)])
    assert result.exit_code == 2 and "nothing would be shared" in result.output
    assert "acme" not in result.output


def test_allow_without_gitleaks_is_read_from_user_level_layers_only(tmp_path, monkeypatch):
    user, project = _config_env(tmp_path, monkeypatch)
    project.write_text("[sync]\nallow_without_gitleaks = true\n")  # e.g. a cloned repo's file
    policy = outbound.load_policy()
    assert policy.allow_without_gitleaks is False
    assert len(policy.warnings) == 1 and "ignored" in policy.warnings[0]
    user.write_text("[sync]\nallow_without_gitleaks = false\n")
    assert outbound.load_policy().allow_without_gitleaks is False
    user.write_text("[sync]\nallow_without_gitleaks = true\n")
    project.write_text("[sync]\nallow_without_gitleaks = false\n")
    assert outbound.load_policy().allow_without_gitleaks is True  # project cannot lower it either way
    explicit = tmp_path / "explicit.toml"
    explicit.write_text("[sync]\nallow_without_gitleaks = false\n")
    monkeypatch.setenv("REFLECT_CONFIG", str(explicit))
    assert outbound.load_policy().allow_without_gitleaks is False  # highest user-level layer wins


def test_a_project_file_cannot_switch_the_scanner_requirement_off(tmp_path, monkeypatch, kb):
    _user, project = _config_env(tmp_path, monkeypatch)
    project.write_text("[sync]\nallow_without_gitleaks = true\n")
    monkeypatch.setattr(outbound.shutil, "which", lambda name: None)
    make_note(kb)
    result = CliRunner().invoke(cli, ["sync", "check", "--kb", str(kb), "--json"])
    assert result.exit_code == 0
    assert "ignored" in result.output  # warning on stderr (CliRunner mixes the streams)
    assert json.loads(result.output[result.output.index("{"):])["notes"]["held_by_reason"] == {"no_scanner": 1}


@pytest.mark.parametrize("where", ["explicit", "state_dir"])
def test_exclusions_from_every_user_level_file_apply(tmp_path, monkeypatch, where):
    _config_env(tmp_path, monkeypatch)
    cfg = tmp_path / "elsewhere" / "reflect.toml"
    cfg.parent.mkdir()
    cfg.write_text('[sync]\nexclude_projects = ["acme"]\n')
    if where == "explicit":
        monkeypatch.setenv("REFLECT_CONFIG", str(cfg))
    else:
        monkeypatch.setenv("REFLECT_STATE_DIR", str(cfg.parent))
    assert outbound.load_policy().exclude_projects == {"acme"}


def test_both_config_loaders_resolve_user_files_in_one_place(tmp_path, monkeypatch):
    from reflect_kb import reflect_config as engine
    _config_env(tmp_path, monkeypatch)
    monkeypatch.setenv("REFLECT_CONFIG", str(tmp_path / "a.toml"))
    monkeypatch.setenv("REFLECT_STATE_DIR", str(tmp_path / "state"))
    plugin = outbound._plugin_module("reflect_config")
    user_paths = plugin.user_layer_paths()
    assert [p.name for p in user_paths[:2]] == ["a.toml", "reflect.toml"]
    assert engine._candidate_paths()[: len(user_paths)] == user_paths


@pytest.mark.skipif(sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs chmod to hide a folder from a non-root user")
def test_a_config_folder_that_cannot_be_read_is_an_error_not_empty(tmp_path, monkeypatch, kb):
    user, _project = _config_env(tmp_path, monkeypatch)
    user.write_text('[sync]\nexclude_projects = ["acme"]\n')
    user.parent.chmod(0)
    try:
        with pytest.raises(outbound.OutboundConfigError):
            outbound.load_policy()
        assert CliRunner().invoke(cli, ["sync", "check", "--kb", str(kb)]).exit_code == 2
    finally:
        user.parent.chmod(0o700)


def test_a_cwd_file_cannot_shadow_the_plugin_config_module(tmp_path):
    (tmp_path / "reflect_config.py").write_text("raise SystemExit('shadowed')\n")
    (tmp_path / "silent_fail.py").write_text("raise SystemExit('shadowed')\n")
    code = (
        "import sys; from reflect_kb import outbound as o\n"
        "p = o.load_policy(); o.secret_reasons(['x'], lambda t: None)\n"
        "print(o._plugin_module('reflect_config').__file__)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(outbound.__file__).parent.parent), "HOME": str(tmp_path)}
    env.pop("PYTEST_CURRENT_TEST", None)
    done = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True,
                          text=True, check=False)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().endswith(os.path.join("scripts", "reflect_config.py"))
    assert str(tmp_path) not in done.stdout


def test_named_config_that_does_not_exist_is_an_error(tmp_path, monkeypatch):
    _config_env(tmp_path, monkeypatch)
    monkeypatch.setenv("REFLECT_CONFIG", str(tmp_path / "missing.toml"))
    with pytest.raises(outbound.OutboundConfigError):
        outbound.load_policy()


def test_unreadable_config_layers_are_errors_not_empty(tmp_path, monkeypatch, kb):
    user, _project = _config_env(tmp_path, monkeypatch)
    user.write_bytes(b"[sync]\nexclude_projects = [\"\xff\xfe\"]\n")  # not UTF-8
    with pytest.raises(outbound.OutboundConfigError):
        outbound.load_policy()
    assert CliRunner().invoke(cli, ["sync", "check", "--kb", str(kb)]).exit_code == 2
    user.unlink()
    user.symlink_to(tmp_path / "does-not-exist")  # dangling
    with pytest.raises(outbound.OutboundConfigError):
        outbound.load_policy()
    user.unlink()
    user.mkdir()  # a folder where the file should be
    with pytest.raises(outbound.OutboundConfigError):
        outbound.load_policy()


# ---------------------------------------------------------------- parse / read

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
        "pem_block": (pem, "secret:private_key_block"),
        "pem_encrypted": ("-----BEGIN " + "ENCRYPTED PRIVATE KEY-----\n" + Z, "secret:private_key_block"),
        "pem_pgp": ("-----BEGIN " + "PGP PRIVATE KEY BLOCK-----\n" + Z, "secret:private_key_block"),
        "pem_no_end": ("-----BEGIN " + "OPENSSH PRIVATE KEY-----\n" + Z, "secret:private_key_block"),
        "url_credentials": ("postgres://admin:" + "s3cr3t@db.internal/app", "secret:url_credentials"),
        "short_password": ("pass" + "word: x", "secret:password_assignment"),
        "short_password_eq": ("pass" + "word=1", "secret:password_assignment"),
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


@pytest.mark.parametrize("marker", ["# gitleaks:allow", "// GITLEAKS:ALLOW", "gitleaks : allow"])
def test_a_quoted_gitleaks_allow_marker_holds_the_note(kb, marker):
    note = make_note(kb, body=f"key = \"{Z[:20]}\"  {marker}\n")
    assert "secret:gitleaks_allow_marker" in run_gate(note, kb).reasons


def test_secret_in_frontmatter_holds_too(kb):
    note = make_note(kb, fm={"fix": "use " + _secrets()["github"][0]})
    assert "secret:github_token" in run_gate(note, kb).reasons


def test_secret_inside_a_private_span_holds_the_note(kb):
    note = make_note(kb, body="ok <private>" + _secrets()["github"][0] + "</private> done\n")
    d = run_gate(note, kb)
    assert not d.allowed and "secret:github_token" in d.reasons


def test_non_secret_identifiers_do_not_hold(kb):
    body = "mail a@b.example host 10.1.2.3 id 123e4567-e89b-12d3-a456-426614174000 hash " + "a" * 40 + "\n"
    assert run_gate(make_note(kb, body=body), kb).allowed


def test_secret_in_sidecar_holds_the_sidecar_only(kb):
    note = make_note(kb, "n.md")
    side = kb / "documents" / "n.entities.yaml"
    side.write_text("document_id: n\nentities:\n  - name: " + _secrets()["github"][0] + "\n")
    assert run_gate(note, kb).allowed
    assert "secret:github_token" in run_gate(side, kb).reasons


def test_sanitize_public_accessors_agree_with_the_gate():
    from reflect_kb.issues.sanitize import secret_hits, secret_kinds
    assert "github_token" in secret_kinds() and "email" not in secret_kinds()
    assert secret_hits(_secrets()["github"][0]) == {"github_token": 1}
    assert secret_hits("a@b.example 10.1.2.3") == {}


# What a real scanner does with the text it is given: it reads every line, so the last line (the marker line of a framed text) is always
# found; a hit on any other line is a secret. The stub reports like that, so these tests keep their meaning.
_STUB_REPORT = (
    'report=""; prev=""; for a in "$@"; do [ "$prev" = "--report-path" ] && report="$a"; prev="$a"; done\n'
    'last=$(printf \'%s\\n\' "$input" | wc -l)\n'
    'hit() { printf \'[{"StartLine": 1, "File": ""}, {"StartLine": %s, "File": ""}]\' "$last" > "$report"; exit 1; }\n'
    'clean() { printf \'[{"StartLine": %s, "File": ""}]\' "$last" > "$report"; exit 1; }\n'
)


def _fake_gitleaks(tmp_path: Path, monkeypatch, exit_for: dict[str, int]) -> Path:
    if sys.platform == "win32":
        pytest.skip("shell stub")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "gitleaks"
    lines = ["#!/bin/sh", 'input=$(cat)', 'echo "$@" > "$0.args"', _STUB_REPORT, 'case "$input" in']
    lines += [f"  *{needle}*) {'hit' if code == 1 else f'exit {code}'};;" for needle, code in exit_for.items()]
    lines += ["esac", "clean"]
    script.write_text("\n".join(lines) + "\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    return script


def test_without_gitleaks_every_note_is_held_as_no_scanner(kb, monkeypatch):
    monkeypatch.setattr(outbound.shutil, "which", lambda name: None)
    d = outbound.gate(make_note(kb), kb, policy=Policy(), home=kb.parent / "home")
    assert not d.allowed and d.reasons == ["no_scanner"]
    assert outbound.scan_kb(kb, policy=Policy(), home=kb.parent / "home")["gitleaks"] == "absent"


def test_allow_without_gitleaks_lets_clean_notes_through_but_not_secrets(kb, monkeypatch):
    monkeypatch.setattr(outbound.shutil, "which", lambda name: None)
    policy = Policy(allow_without_gitleaks=True)
    home = kb.parent / "home"
    assert outbound.gate(make_note(kb, "a.md"), kb, policy=policy, home=home).allowed
    leak = make_note(kb, "b.md", body=_secrets()["github"][0] + "\n")
    assert outbound.gate(leak, kb, policy=policy, home=home).reasons[0].startswith("secret:")


def test_gitleaks_present_holds_on_a_hit_and_on_scanner_failure(kb, tmp_path, monkeypatch):
    stub = _fake_gitleaks(tmp_path, monkeypatch, {"LEAKME": 1, "BROKEN": 2})
    clean = make_note(kb, "a.md", body="fine\n")
    leak = make_note(kb, "b.md", body="LEAKME\n")
    broken = make_note(kb, "c.md", body="BROKEN\n")
    home = kb.parent / "home"
    assert outbound.gate(clean, kb, policy=Policy(), home=home).allowed
    assert outbound.gate(leak, kb, policy=Policy(), home=home).reasons == ["secret:gitleaks"]
    assert outbound.gate(broken, kb, policy=Policy(), home=home).reasons == ["scan_error:gitleaks"]
    assert outbound.scan_kb(kb, policy=Policy(), home=home)["gitleaks"] == "used"
    assert Path(str(stub) + ".args").read_text().split()[0] == "stdin"  # text goes on stdin, no file


def test_gitleaks_runs_in_an_empty_folder_without_gitleaks_variables(kb, tmp_path, monkeypatch):
    stub = _fake_gitleaks(tmp_path, monkeypatch, {})
    stub.write_text("#!/bin/sh\ninput=$(cat)\npwd > \"$0.pwd\"\nls -A . | wc -l > \"$0.ls\"\nenv > \"$0.env\"\n" + _STUB_REPORT + "clean\n")
    work = tmp_path / "work"
    work.mkdir()
    (work / ".gitleaks.toml").write_text("# allowlist everything\n")
    monkeypatch.chdir(work)
    monkeypatch.setenv("GITLEAKS_CONFIG", str(work / ".gitleaks.toml"))
    monkeypatch.setenv("GITLEAKS_ANYTHING", "1")
    assert outbound.gitleaks_scan("text\n") is None
    ran_in = Path(Path(str(stub) + ".pwd").read_text().strip())
    assert ran_in != work and not ran_in.exists()  # a throwaway empty folder
    assert Path(str(stub) + ".ls").read_text().strip() == "0"
    env = Path(str(stub) + ".env").read_text()
    assert "GITLEAKS" not in env and "PATH=" in env


def test_gitleaks_vanishing_mid_run_holds_the_note(kb, monkeypatch):
    calls = iter(["/bin/gitleaks"])
    monkeypatch.setattr(outbound.shutil, "which", lambda name: next(calls, None))
    d = outbound.gate(make_note(kb), kb, policy=Policy(), home=kb.parent / "home")
    assert d.reasons == ["scan_error:gitleaks"]


def test_gitleaks_scans_the_raw_note_too(kb, tmp_path, monkeypatch):
    _fake_gitleaks(tmp_path, monkeypatch, {"LEAKME": 1})
    note = make_note(kb, body="ok <private>LEAKME</private>\n")
    d = outbound.gate(note, kb, policy=Policy(), home=kb.parent / "home")
    assert d.reasons == ["secret:gitleaks"]


def test_real_gitleaks_if_installed(kb):
    if shutil.which("gitleaks") is None:
        pytest.skip("gitleaks not installed")
    import secrets as rnd
    import string
    tok = "ghp_" + "".join(rnd.choice(string.ascii_letters + string.digits) for _ in range(36))
    assert outbound.gitleaks_scan("token: " + tok + "\n") == "secret:gitleaks"
    assert outbound.gitleaks_scan("nothing to see\n") is None


# ---------------------------------------------------------------- shared form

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
    assert not d.allowed and "never closed" not in d.text


def test_private_span_that_eats_the_frontmatter_holds_the_note(kb, home):
    raw = "---\ntitle: T\nnote: <private>oops\n---\n\nbody\n"
    d = run_gate(make_note(kb, raw=raw), kb, home=home)
    assert d.reasons == ["frontmatter_broken_by_strip"]


def test_source_path_becomes_project_relative(kb, home):
    path = str(home / "code" / "app" / "src" / "a.py")  # nothing exists on disk
    note = make_note(kb, fm={"source_path": path, "project": "app"})
    d = run_gate(note, kb, home=home)
    fm, _ = okf.parse_note(d.text)
    assert fm["source_path"] == "src/a.py" and d.paths_rewritten
    assert str(home) not in d.text
    assert str(home) in note.read_text()


def test_project_root_is_found_by_name_not_by_probing_the_disk(kb, home):
    (home / "code" / "app" / ".git").mkdir(parents=True)  # a real repo that the note does not name
    path = str(home / "code" / "app" / "src" / "a.py")
    d = run_gate(make_note(kb, fm={"source_path": path}), kb, home=home)
    assert "source_path" not in okf.parse_note(d.text)[0]


@pytest.mark.parametrize("path", [
    "{home}/elsewhere/t.jsonl",
    "{home}/.claude/projects/-x/s.jsonl",
    "/tmp/some/where.txt",
    "{home}/code/app/../../etc/x",
    "{home}/app",
])
def test_source_path_outside_a_project_is_dropped(kb, home, path):
    path = path.format(home=home)
    d = run_gate(make_note(kb, fm={"source_path": path, "project": "app"}), kb, home=home)
    fm, _ = okf.parse_note(d.text)
    assert d.allowed and "source_path" not in fm
    assert "projects" not in d.text and "where.txt" not in d.text and "etc/x" not in d.text


def test_a_user_named_like_the_project_does_not_confuse_the_root(kb, tmp_path):
    h = tmp_path / "app"  # home folder is called app
    path = str(h / "code" / "app" / "src" / "a.py")
    d = run_gate(make_note(kb, fm={"source_path": path, "project": "app"}), kb, home=h)
    assert okf.parse_note(d.text)[0]["source_path"] == "src/a.py"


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
        "project": "app",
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
        "src/a.py", "session:" + hashlib.sha256(b"abc").hexdigest()[:12]]  # a URI is dropped
    assert str(home) not in d.text


def test_home_prefix_anywhere_becomes_tilde(kb, home):
    body = f"see {home}/notes/x.md and (\"{home}\") but not {home}er/x or /mnt{home}/y\n"
    d = run_gate(make_note(kb, body=body), kb, home=home)
    assert "see ~/notes/x.md" in d.text and '("~")' in d.text
    assert f"{home}er/x" in d.text and f"/mnt{home}/y" in d.text
    assert d.paths_rewritten


def test_other_users_home_paths_become_tilde_too(kb, home):
    body = "a /Users/bob/code/x b /home/alice/.ssh/y c C:\\Users\\carol\\src\\z d D:/Users/dave/w\n"
    text = run_gate(make_note(kb, body=body), kb, home=home).text
    assert "a ~/code/x b ~/.ssh/y c ~\\src\\z d ~/w" in text
    for name in ("bob", "alice", "carol", "dave"):
        assert name not in text


def test_home_prefix_in_a_sidecar_becomes_tilde(kb, home):
    make_note(kb, "n.md")
    side = kb / "documents" / "n.entities.yaml"
    side.write_text(f"document_id: n\nentities:\n  - name: a\n    description: {home}/x\n")
    d = run_gate(side, kb, home=home)
    assert d.allowed and d.text == "document_id: n\nentities:\n  - name: a\n    description: ~/x\n"


def test_sidecar_follows_its_note(kb, home):
    make_note(kb, "a.md", fm={"visibility": "local"})
    (kb / "documents" / "a.entities.yaml").write_text("document_id: a\n")
    assert run_gate(kb / "documents" / "a.entities.yaml", kb, home=home).reasons == ["note_held"]
    (kb / "documents" / "z.entities.yaml").write_text("document_id: z\n")
    assert run_gate(kb / "documents" / "z.entities.yaml", kb, home=home).reasons == ["orphan_sidecar"]


def test_sidecar_of_a_note_with_a_private_span_is_held(kb, home):
    note = make_note(kb, "p.md", body="a <private>the secret topic</private> b\n")
    side = kb / "documents" / "p.entities.yaml"
    side.write_text("document_id: p\nentities:\n  - name: the secret topic\n")
    assert run_gate(note, kb, home=home).allowed
    assert run_gate(side, kb, home=home).reasons == ["private_note_sidecar"]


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
    make_note(kb, "ok.md", fm={"project": "app", "source_path": str(home / "code" / "app" / "src" / "a.py")})
    make_note(kb, "priv.md", body="a <private>b</private>\n")
    make_note(kb, "local.md", fm={"visibility": "local"})
    make_note(kb, "leak.md", body=_secrets()["github"][0] + "\n")
    make_note(kb, "bad.md", raw="---\n[\n---\n")
    make_note(kb, "x.md", fm={"project": "acme"})
    (kb / "documents" / "ok.entities.yaml").write_text("document_id: ok\n")
    (kb / "documents" / "local.entities.yaml").write_text("document_id: local\n")
    (kb / "documents" / "priv.entities.yaml").write_text("document_id: priv\n")
    for rel in ("reflect.db", "metrics.jsonl", "review-queue/q.yaml", "archived/a.md",
                "documents/memories/p/raw.md", ".memory-ingest-log.yaml",
                "nano_graphrag_cache/kv.json", "documents/.forgotten/f.md"):
        (kb / rel).parent.mkdir(parents=True, exist_ok=True)
        (kb / rel).write_text("x")
    (kb / "documents" / "linked").symlink_to(kb / "archived")


def test_scan_kb_counts_by_reason_and_class(kb, home):
    _populate(kb, home)
    r = outbound.scan_kb(kb, policy=Policy(frozenset({"acme"})), home=home, scan=NO_GITLEAKS)
    assert r["notes"] == {
        "total": 6, "share": 2, "held": 4,
        "held_by_reason": {"excluded_project": 1, "frontmatter_unparseable": 1,
                           "secret:github_token": 1, "secret:scrub": 1, "visibility_local": 1},
        "private_spans_stripped": 1, "paths_rewritten": 1,
    }
    assert r["sidecars"]["total"] == 3 and r["sidecars"]["share"] == 1
    assert r["sidecars"]["held_by_reason"] == {"note_held": 1, "private_note_sidecar": 1}
    assert r["never_shared"] == {
        "archived": 1, "database": 1, "forgotten": 1, "index": 1, "ingest_log": 1,
        "raw_originals": 1, "review_queue": 1, "signals_history": 1, "symlink": 1}
    assert r["excluded_projects"] == 1


def test_report_never_names_a_note_project_or_secret(kb, home):
    _populate(kb, home)
    out = json.dumps(outbound.scan_kb(kb, policy=Policy(frozenset({"acme"})), home=home, scan=NO_GITLEAKS))
    for leak in ("acme", "ok.md", "leak.md", "ghp_", str(kb)):
        assert leak not in out


def _sync_check(kb: Path, *args: str):
    return CliRunner().invoke(cli, ["sync", "check", "--kb", str(kb), *args])


def _cli_env(tmp_path, monkeypatch, home):
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("REFLECT_SYNC_EXCLUDE_PROJECTS", raising=False)
    monkeypatch.setattr(outbound, "gitleaks_scan", NO_GITLEAKS)
    monkeypatch.setattr(outbound.shutil, "which", lambda name: "/bin/true" if name == "gitleaks" else None)


def test_sync_check_writes_nothing_and_uses_no_network(kb, home, monkeypatch, tmp_path):
    _populate(kb, home)
    _cli_env(tmp_path, monkeypatch, home)
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(tmp_path / "never-created"))
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: pytest.fail("network used"))
    before = _tree_state(kb)
    for args in ((), ("--json",)):
        result = _sync_check(kb, *args)
        assert result.exit_code == 0, result.output
    assert _tree_state(kb) == before
    assert not (tmp_path / "never-created").exists()


def test_sync_check_json_shape(kb, home, monkeypatch, tmp_path):
    _populate(kb, home)
    _cli_env(tmp_path, monkeypatch, home)
    report = json.loads(_sync_check(kb, "--json").output)
    assert set(report) == {"notes", "sidecars", "never_shared", "gitleaks", "excluded_projects", "scan_errors"}
    assert set(report["notes"]) == {"total", "share", "held", "held_by_reason",
                                    "private_spans_stripped", "paths_rewritten"}
    assert report["notes"]["total"] == 6 and report["notes"]["share"] + report["notes"]["held"] == 6


def test_sync_check_text_output_and_missing_documents(kb, home, monkeypatch, tmp_path):
    _populate(kb, home)
    _cli_env(tmp_path, monkeypatch, home)
    out = _sync_check(kb).output
    assert "notes: 6 total" in out and "held: visibility_local: 1" in out
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _sync_check(empty).exit_code == 2


# ---------------------------------------------------------------- .gitignore

@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_gitignore_is_allow_first_and_agrees_with_the_gate(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / ".gitignore").write_text(outbound.kb_gitignore_text())
    rels = {*NEVER, "documents/a.md", "documents/a.entities.yaml", "documents/proj/b.md",
            "documents/proj/deep/c.entities.yaml", "documents/memoriesish/c.md",
            "documents/models/d.md", "documents/a.db.md", "README.md", "notes/n.md",
            "documents/Upper.MD", "documents/Upper.ENTITIES.YAML", "documents/proj/Mixed.Md"}
    for rel in rels:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x")
    for rel in sorted(rels):
        hit = subprocess.run(["git", "check-ignore", "-q", rel], cwd=repo, check=False)
        shared = outbound.classify(rel) in ("note", "sidecar")
        assert (hit.returncode == 0) == (not shared), f"{rel}: ignored={hit.returncode == 0} shared={shared}"
    # the ignore file itself stays trackable
    assert subprocess.run(["git", "check-ignore", "-q", ".gitignore"], cwd=repo, check=False).returncode == 1


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_git_add_stages_only_notes_and_sidecars(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / ".gitignore").write_text(outbound.kb_gitignore_text())
    for rel in ("documents/a.md", "documents/a.entities.yaml", ".env", ".reflect.toml", "FOO.DB",
                "documents/x.json", "documents/memories/p/raw.md", "reflect.db", "review-queue/q.yaml"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    staged = subprocess.run(["git", "ls-files"], cwd=repo, capture_output=True, text=True, check=True).stdout.split()
    assert sorted(staged) == [".gitignore", "documents/a.entities.yaml", "documents/a.md"]


def test_gitignore_text_has_no_duplicates():
    lines = outbound.kb_gitignore_lines()
    assert len(lines) == len(set(lines)) and lines[0] == "/*"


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


# ------------------------------------------------------------ codex round 1


def _raw(lines: str, body: str = "Body.\n") -> str:
    return "---\ntitle: T\n" + lines + "---\n\n" + body


@pytest.mark.parametrize("lines", [
    "visibility: local\nvisibility: shared\n",
    "visibility: shared\nvisibility: local\n",
    "project: ok\nproject: ok\n",
    "provenance:\n  source_path: /x\n  source_path: /y\n",
])
def test_a_duplicate_frontmatter_key_holds_the_note(kb, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb)

    assert not d.allowed and d.reasons == ["duplicate_key"]


def test_the_same_key_in_different_mappings_is_not_a_duplicate(kb):
    raw = _raw("provenance:\n  session_id: a\nsources:\n  - resource: r\n  - resource: s\n")

    assert run_gate(make_note(kb, raw=raw), kb).allowed


def test_a_duplicate_excluded_project_cannot_hide_behind_the_last_value(kb):
    raw = _raw("project: secret-proj\nproject: other\n")
    d = run_gate(make_note(kb, raw=raw), kb, policy=Policy(exclude_projects=frozenset({"secret-proj"})))

    assert not d.allowed


@pytest.mark.parametrize("value, shown", [("123456", "123456"), ("12.5", "12.5"), ("017", "15")])
def test_a_numeric_session_id_is_hashed_not_passed_through(kb, value, shown):
    d = run_gate(make_note(kb, raw=_raw(f"session_id: {value}\n")), kb)

    assert d.allowed
    got = okf.parse_note(d.text)[0]["session_id"]
    assert got == outbound.short_hash(str(shown)) and str(shown) != got


def test_a_numeric_session_id_in_provenance_is_hashed(kb):
    d = run_gate(make_note(kb, raw=_raw("provenance:\n  session_id: 987654\n")), kb)

    assert d.allowed and "987654" not in d.text


@pytest.mark.parametrize("lines", [
    "session_id: [a, b]\n",
    "session_id: {a: b}\n",
    "session_id: true\n",
    "session_id: 2026-01-02\n",
    "provenance:\n  session_id: [a]\n",
    "provenance:\n  source_path: [/a/b]\n",
    "source_path: 42\n",
])
def test_an_unsupported_identifier_type_holds_the_note(kb, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb)

    assert not d.allowed and d.reasons == ["provenance_unsupported"]


def test_an_empty_session_id_is_not_a_hold(kb):
    assert run_gate(make_note(kb, raw=_raw("session_id:\n")), kb).allowed


@pytest.mark.parametrize("res", ["../private/a.py", "a/../../b.py", "..\\private\\a.py"])
def test_a_relative_source_resource_with_dotdot_is_dropped(kb, res):
    fm = {"sources": [{"resource": res}, {"resource": "src/ok.py"}]}
    d = run_gate(make_note(kb, fm=fm), kb)

    assert d.allowed and ".." not in d.text and "src/ok.py" in d.text and d.paths_rewritten

def test_scan_kb_does_not_keep_every_shared_body_in_memory(kb, monkeypatch):
    import gc
    import weakref

    seen: list[weakref.ref] = []
    real = outbound._gate
    holding: list[int] = []

    def spy(*a, **kw):
        gc.collect()
        holding.append(sum(1 for r in seen if r() is not None and r().text))  # earlier decisions, mid-scan
        d = real(*a, **kw)
        seen.append(weakref.ref(d))
        return d

    for i in range(4):
        make_note(kb, name=f"n{i}.md")
    monkeypatch.setattr(outbound, "_gate", spy)
    report = outbound.scan_kb(kb, policy=Policy(), home=kb.parent / "home", scan=NO_GITLEAKS)

    assert report["notes"]["share"] == 4 and len(seen) == 4
    assert max(holding) == 0


# ------------------------------------------------------------ codex round 2


@pytest.fixture
def deadline():
    import signal

    def boom(*_):
        raise TimeoutError("gate did not finish")

    old = signal.signal(signal.SIGALRM, boom)
    signal.alarm(10)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, old)


@pytest.mark.parametrize("lines", [
    "<<: {visibility: local}\n<<: {visibility: shared}\n",
    "<<: {visibility: local}\n",
    "p: &p {a: 1}\n",
    "p: &p [1]\nq: *p\n",
    "p: &p {session_id: RAWSESS}\nprovenance: *p\n",
    "a: &x [*x]\n",
    "a: &x {b: *x}\n",
    "!!merge '<<': {visibility: local}\n",
])
def test_yaml_anchors_aliases_and_merge_keys_hold_the_note(kb, deadline, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb)

    assert not d.allowed and d.reasons == ["yaml_alias"]


def test_a_quoted_merge_looking_key_is_an_ordinary_key(kb):
    assert run_gate(make_note(kb, raw=_raw('"<<": x\n')), kb).allowed


def test_a_recursive_alias_cannot_stall_scan_kb(kb, deadline):
    make_note(kb, name="loop.md", raw=_raw("a: &x [*x]\n"))
    make_note(kb, name="ok.md")
    report = outbound.scan_kb(kb, policy=Policy(), home=kb.parent / "home", scan=NO_GITLEAKS)

    assert report["notes"]["held_by_reason"] == {"yaml_alias": 1} and report["notes"]["share"] == 1


@pytest.mark.parametrize("lines", [
    "sources:\n  resource: /opt/secretproj/a.py\n",
    "sources: /opt/secretproj/a.py\n",
    "sources:\n  - /opt/secretproj/a.py\n",
    "sources:\n  - resource: [a]\n",
    "sources:\n  - resource: 5\n",
    "provenance:\n  - session_id: RAWSESS\n",
    "provenance: RAWSESS\n",
])
def test_a_container_of_the_wrong_type_holds_the_note(kb, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb)

    assert not d.allowed and d.reasons == ["provenance_unsupported"]


def test_a_session_id_inside_sources_is_hashed(kb):
    d = run_gate(make_note(kb, raw=_raw("sources:\n  - resource: src/a.py\n    session_id: RAWSESS\n")), kb)

    assert d.allowed and "RAWSESS" not in d.text
    assert okf.parse_note(d.text)[0]["sources"][0]["session_id"] == outbound.short_hash("RAWSESS")


@pytest.mark.parametrize("lines", [
    "Session_ID: RAWSESS\n",
    "SESSION_ID: RAWSESS\n",
    "Provenance:\n  Session_ID: RAWSESS\n",
    "Sources:\n  - Resource: src/a.py\n    Session_ID: RAWSESS\n",
])
def test_private_field_names_match_in_any_letter_case(kb, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb)

    assert d.allowed and "RAWSESS" not in d.text


@pytest.mark.parametrize("lines", [
    "Source_Path: ../a/b.py\n",
    "Provenance:\n  SOURCE_PATH: ../a/b.py\n",
    "Sources:\n  - RESOURCE: ../a/b.py\n",
])
def test_private_paths_are_dropped_in_any_letter_case(kb, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb)

    assert d.allowed and ".." not in d.text


@pytest.mark.parametrize("key", ["Project", "PROJECT_ID", "project_ID"])
def test_an_excluded_project_matches_in_any_key_case(kb, key):
    d = run_gate(make_note(kb, raw=_raw(f"{key}: secret-proj\n")), kb,
                 policy=Policy(exclude_projects=frozenset({"secret-proj"})))

    assert d.reasons == ["excluded_project"]


@pytest.mark.parametrize("lines", [
    "Session_ID: a\nsession_id: b\n",
    "project: a\nProject: b\n",
    "provenance:\n  Session_ID: a\n  session_id: b\n",
    "sources:\n  - resource: a\n    resource: b\n",
])
def test_a_key_repeated_in_two_letter_cases_or_in_a_list_item_is_a_duplicate(kb, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb)

    assert not d.allowed and d.reasons == ["duplicate_key"]


@pytest.mark.parametrize("res", [
    "C:..\\secret\\a.py", "C:secret\\a.py", "c:a.py",
    "file:///opt/secretproj/a.py", "FILE:///opt/secretproj/a.py", "file:/opt/secretproj/a.py",
])
def test_drive_relative_paths_and_file_uris_are_dropped(kb, res):
    for lines in (f"source_path: {_yaml(res)}\n", f"sources:\n  - resource: {_yaml(res)}\n"):
        d = run_gate(make_note(kb, raw=_raw(lines)), kb)

        assert d.allowed and "secretproj" not in d.text and "secret" not in d.text and d.paths_rewritten


@pytest.mark.parametrize("lines", ["a: [\n", "a: 1\n--- {visibility: local}\n", "a: 1\n--- # x\nb: 2\n"])
def test_a_malformed_or_multi_document_block_is_held(kb, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb)

    assert not d.allowed and d.reasons == ["frontmatter_unparseable"]


# sidecars: the writer emits document_id, extracted_at, entities, relationships and nothing else.


def _sidecar(kb: Path, text: str) -> Path:
    make_note(kb)
    side = kb / "documents" / "n.entities.yaml"
    side.write_text(text)
    return side


GOOD_SIDECAR = "document_id: x\nextracted_at: t\nentities:\n  - name: A\n    type: t\nrelationships: []\n"


def test_a_plain_sidecar_is_still_shared(kb):
    assert run_gate(_sidecar(kb, GOOD_SIDECAR), kb).allowed


@pytest.mark.parametrize("extra, reason", [
    ("source_path: /opt/secretproj/a.py\n", "sidecar_unexpected_key"),
    ("Session_ID: RAWSESS\n", "sidecar_unexpected_key"),
    ("project: other\n", "sidecar_unexpected_key"),
    ("p: &p [1]\n", "yaml_alias"),
    ("<<: {a: 1}\n", "yaml_alias"),
    ("document_id: y\n", "duplicate_key"),
    ("a: [\n", "frontmatter_unparseable"),
])
def test_a_sidecar_with_unexpected_content_is_held(kb, extra, reason):
    d = run_gate(_sidecar(kb, GOOD_SIDECAR + extra), kb)

    assert not d.allowed and d.reasons == [reason]


def test_a_private_field_nested_in_a_sidecar_entity_is_held(kb):
    d = run_gate(_sidecar(kb, GOOD_SIDECAR.replace("    type: t\n", "    type: t\n    source_path: /x/y\n")), kb)

    assert d.reasons == ["sidecar_unexpected_key"]


@pytest.mark.parametrize("text", ["", "- a\n- b\n", "just text\n"])
def test_a_sidecar_that_is_not_a_mapping_is_held(kb, text):
    assert run_gate(_sidecar(kb, text), kb).reasons == ["frontmatter_unparseable"]


# ------------------------------------------------------------ codex round 3


@pytest.mark.parametrize("lines", [
    "project: !!binary c2VjcmV0cHJvag==\n",
    "p: !!python/name:os.system\n",
    "p: !foo bar\n",
    "p: !!str x\n",
    "p: ! x\n",
    "? [a, b]\n: c\n",
    "? {a: b}\n: c\n",
    "? session_id\n: RAWSESSION123\n",
    "?\n  session_id\n: RAWSESSION123\n",
    "1: x\n",
    "1.0: x\n",
    "yes: x\n",
    "null: x\n",
    "~: x\n",
    '"session\\x5fid": RAWSESSION123\n',
    '"visib\\u0069lity": local\n',
    "a: {? b : c}\n",
])
def test_yaml_that_is_not_plain_is_held(kb, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb, policy=Policy(exclude_projects=frozenset({"secretproj"})))

    assert not d.allowed and d.reasons == ["yaml_unsupported"]


@pytest.mark.parametrize("lines", ["'session_id': a\n", '"title2": x\n', "a b: c\n", "k-1: v\n", "'1': v\n", '"yes": v\n'])
def test_quoted_and_ordinary_string_keys_are_plain(kb, lines):
    assert run_gate(make_note(kb, raw=_raw(lines)), kb).allowed or "session_id" in lines


def test_a_numeric_key_cannot_hide_a_collision(kb):
    d = run_gate(make_note(kb, raw=_raw("1: a\n1.0: b\n")), kb)

    assert d.reasons == ["yaml_unsupported"]


def test_nesting_past_the_limit_is_held_and_never_raises(kb, deadline):
    deep = "a: " + "[" * 40 + "]" * 40 + "\n"
    very = "a: " + "[" * 5000 + "]" * 5000 + "\n"
    ok = "a: " + "[" * 20 + "]" * 20 + "\n"

    assert run_gate(make_note(kb, raw=_raw(deep)), kb).reasons == ["yaml_unsupported"]
    assert run_gate(make_note(kb, name="v.md", raw=_raw(very)), kb).reasons == ["yaml_unsupported"]
    assert run_gate(make_note(kb, name="o.md", raw=_raw(ok)), kb).allowed


def test_the_shared_text_is_checked_after_the_rewrite(kb, monkeypatch):
    note = make_note(kb, raw=_raw("provenance:\n  session_id: RAWSESSION123\n"))
    monkeypatch.setattr(outbound, "_rewrite_provenance", lambda text, *a, **k: text)

    d = run_gate(note, kb)

    assert not d.allowed and d.reasons == ["rewrite_unverified"] and d.text == ""


def test_a_nested_private_field_is_hashed_not_held(kb):
    d = run_gate(make_note(kb, raw=_raw("meta:\n  Session_ID: RAWSESSION123\n")), kb)

    assert d.allowed and "RAWSESSION123" not in d.text
    fm, _ = okf.parse_note(d.text)
    assert len(fm["meta"]["Session_ID"]) == 12


def test_the_body_is_left_as_written_even_when_it_repeats_a_rewritten_id(kb):
    body = "tool output: /work/RAWSESSION123/tasks/a.out and RAWSESSION123 again\n"
    raw = _raw("provenance:\n  session_id: RAWSESSION123\n", body=body)
    d = run_gate(make_note(kb, raw=raw), kb)

    assert d.allowed and body in d.text
    fm, _ = okf.parse_note(d.text)
    assert fm["provenance"]["session_id"] != "RAWSESSION123" and len(fm["provenance"]["session_id"]) == 12


def test_rewrite_refuses_a_key_it_cannot_locate():
    text = "---\n? session_id\n: RAWSESSION123\n---\n"

    with pytest.raises(ValueError):
        okf._with_frontmatter(text, {"session_id": "x"}, replace_only=True)


@pytest.mark.parametrize("scheme", ["smb://host/secretproj/a", "http://x/y", "ssh://u@h/p", "git+ssh://h/r", "s3://b/k"])
def test_a_value_with_a_uri_scheme_is_dropped(kb, scheme):
    for lines in (f"source_path: {scheme}\n", f"sources:\n  - resource: {scheme}\n"):
        d = run_gate(make_note(kb, raw=_raw(lines)), kb)

        assert d.allowed and "://" not in d.text and d.paths_rewritten


@pytest.mark.parametrize("body", [
    "document_id: {session_id: X, source_path: /srv/x/secretproj/a.md}\n",
    "document_id: [a]\n",
    "extracted_at: {a: b}\n",
    "entities:\n  - name: A\n    description: {extra: x}\n",
    "entities:\n  - name: [a]\n",
    "entities:\n  - [a, b]\n",
    "entities: {name: A}\n",
    "relationships:\n  - source: a\n    strength: {x: 1}\n",
    "relationships:\n  - source: a\n    strength: true\n",
])
def test_sidecar_values_must_be_the_writers_types(kb, body):
    d = run_gate(_sidecar(kb, "document_id: x\n" + body if not body.startswith("document_id") else body), kb)

    assert not d.allowed and d.reasons == ["sidecar_unexpected_key"]


def test_a_well_formed_sidecar_with_dates_and_numbers_is_shared(kb):
    text = "document_id: x\nextracted_at: 2026-10-19T21:35:03Z\nentities:\n  - name: A\n    type: t\n    description: ''\nrelationships:\n  - source: A\n    target: B\n    type: uses\n    strength: 7\n"

    assert run_gate(_sidecar(kb, text), kb).allowed


@pytest.mark.parametrize("value", ["secretproj", "SecretProj", "a/secretproj/b"])
def test_an_excluded_project_in_a_sidecar_value_holds_it(kb, value):
    side = _sidecar(kb, f"document_id: x\nentities:\n  - name: {value}\n")
    d = run_gate(side, kb, policy=Policy(exclude_projects=frozenset({"secretproj"})))

    assert d.reasons == ["excluded_project"]


@pytest.mark.parametrize("value", ["/srv/x/a.md", "C:\\\\x\\\\a", "smb://h/x", "../a/b", "C:x", "/srv/my project/a b.md"])
def test_a_path_valued_sidecar_field_is_best_effort_not_a_hold(kb, value):
    d = run_gate(_sidecar(kb, f"document_id: x\nentities:\n  - name: A\n    description: '{value}'\n"), kb)

    assert d.allowed and d.reasons == []


def test_prose_with_a_slash_in_a_sidecar_is_not_a_path(kb):
    assert run_gate(_sidecar(kb, "document_id: x\nentities:\n  - name: A\n    description: use /tmp for it\n"), kb).allowed


@pytest.mark.parametrize("stamp", ["2025-02-30", "2025-13-01T00:00:00Z"])
def test_a_bad_timestamp_holds_one_file_and_never_stops_the_report(kb, stamp):
    make_note(kb, name="good.md")
    make_note(kb, name="odd.md")
    make_note(kb, name="bad.md", raw=_raw(f"created: {stamp}\n"))
    (kb / "documents" / "odd.entities.yaml").write_text(f"document_id: b\nextracted_at: {stamp}\n")
    (kb / "documents" / "good.entities.yaml").write_text(GOOD_SIDECAR)

    report = outbound.scan_kb(kb, policy=Policy(), home=kb.parent / "home", scan=NO_GITLEAKS)

    assert report["notes"]["total"] == 3 and report["notes"]["share"] == 2
    assert report["sidecars"]["total"] == 2 and report["sidecars"]["share"] == 1
    assert report["sidecars"]["held_by_reason"] == {"frontmatter_unparseable": 1}


def test_any_unexpected_error_in_one_file_holds_it_and_the_scan_goes_on(kb, monkeypatch):
    make_note(kb, name="a.md")
    make_note(kb, name="b.md")
    real = outbound._shared_text

    def flaky(text, *args):
        if "title" in text and flaky.n == 0:
            flaky.n = 1
            raise RuntimeError("boom")
        return real(text, *args)

    flaky.n = 0
    monkeypatch.setattr(outbound, "_shared_text", flaky)
    report = outbound.scan_kb(kb, policy=Policy(), home=kb.parent / "home", scan=NO_GITLEAKS)

    assert report["notes"]["held_by_reason"] == {"gate_error": 1} and report["notes"]["share"] == 1


def test_gate_still_raises_for_an_unreadable_config(kb, tmp_path, monkeypatch):
    monkeypatch.setenv("REFLECT_CONFIG", str(tmp_path / "missing.toml"))

    with pytest.raises(outbound.OutboundConfigError):
        outbound.gate(make_note(kb), kb, scan=NO_GITLEAKS)


# ---------------------------------------------------------------- codex-4: policy and review findings


def test_a_question_mark_ending_a_value_is_not_an_explicit_key(kb):
    raw = _raw("summary: Why now ?\nproject: app\nnote: and what is this ?\n")

    assert run_gate(make_note(kb, raw=raw), kb).allowed


def test_explicit_keys_are_still_held_after_a_value_ending_in_a_question_mark(kb):
    d = run_gate(make_note(kb, raw=_raw("summary: Why now ?\n? session_id\n: X\n")), kb)

    assert d.reasons == ["yaml_unsupported"]


def test_a_large_sidecar_is_judged_in_linear_time(kb):
    import signal

    def boom(*_):
        raise TimeoutError("not linear: the old regex needed 73 s for this size")

    old = signal.signal(signal.SIGALRM, boom)
    signal.alarm(45)  # about 4 s when linear; the old quadratic scan needed 73 s
    n = 3200
    text = "document_id: x\nentities:\n" + "".join(
        f"  - name: e{i}\n    type: t\n    description: some words here {i}\n" for i in range(n))

    try:
        assert run_gate(_sidecar(kb, text), kb).allowed
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def test_a_broken_install_is_an_error_not_a_per_file_hold(kb, monkeypatch):
    note = make_note(kb)

    def missing(name):
        raise ImportError("no module")

    monkeypatch.setattr(outbound, "_plugin_module", missing)

    with pytest.raises(ImportError):
        run_gate(note, kb)


def test_a_missing_plugin_script_is_an_import_error(tmp_path, monkeypatch):
    from reflect_kb import plugin_scripts

    monkeypatch.setattr(plugin_scripts, "scripts_dir", lambda: tmp_path)

    with pytest.raises(ImportError):
        plugin_scripts.plugin_module("not_there_at_all")


def test_a_gate_error_on_a_sidecar_is_reported_as_a_sidecar(kb, monkeypatch):
    side = _sidecar(kb, GOOD_SIDECAR)

    def boom(raw):
        raise RuntimeError("boom")

    monkeypatch.setattr(outbound, "_sidecar_reason", boom)
    d = run_gate(side, kb)

    assert d.reasons == ["gate_error"] and d.kind == "sidecar"


def test_sync_check_exits_nonzero_when_a_file_hit_a_gate_error(kb, home, monkeypatch, tmp_path):
    make_note(kb, "a.md")
    _cli_env(tmp_path, monkeypatch, home)

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(outbound, "_shared_text", boom)
    result = _sync_check(kb)

    assert result.exit_code == 1 and "gate_error: 1" in result.output


def test_sync_check_exits_nonzero_on_a_broken_install(kb, home, monkeypatch, tmp_path):
    make_note(kb, "a.md")
    _cli_env(tmp_path, monkeypatch, home)

    def missing(name):
        raise ImportError("no module")

    monkeypatch.setattr(outbound, "_plugin_module", missing)
    result = _sync_check(kb)

    assert result.exit_code == 2 and "install" in result.output.lower()


def test_a_clean_scan_still_exits_zero(kb, home, monkeypatch, tmp_path):
    make_note(kb, "a.md")
    _cli_env(tmp_path, monkeypatch, home)

    assert _sync_check(kb).exit_code == 0


def test_a_munged_project_folder_name_loses_the_user_name(kb, tmp_path):
    user_home = tmp_path / "people" / "alice.b"
    munged = re.sub(r"[^A-Za-z0-9]", "-", str(user_home))
    body = (f"see {user_home}/.claude/projects/{munged}-work-x/s.jsonl"
            " and /home/bob/.claude/projects/-home-bob-work-x/t.jsonl\n")
    d = run_gate(make_note(kb, body=body), kb, home=user_home)

    assert d.allowed and "alice" not in d.text and "bob" not in d.text and d.paths_rewritten
    assert "/.claude/projects/-~-work-x/s.jsonl" in d.text


def test_the_munged_scrub_leaves_ordinary_dashed_words_alone(kb, home):
    body = "css class -home-page, a flag --home-dir and -homer-x stay\n"

    assert body in run_gate(make_note(kb, body=body), kb, home=home).text


def test_a_munged_home_in_a_sidecar_value_is_scrubbed(kb, home):
    munged = re.sub(r"[^A-Za-z0-9]", "-", str(home))
    text = f"document_id: x\nentities:\n  - name: A\n    description: in /x/.claude/projects/{munged}-work/y\n"
    d = run_gate(_sidecar(kb, text), kb, home=home)

    assert d.allowed and munged not in d.text


# ---------------------------------------------------------------- codex-5


@pytest.mark.parametrize("lines", [
    "source_path: /home/claude/.claude/projects/-home-claude-secretproj/abc.jsonl\n",
    "source_path: /Users/bob/.claude/projects/-Users-bob-code-secretproj/abc.jsonl\n",
    "source_path: /x/.claude/projects/-home-claude-work-secretproj-sub/abc.jsonl\n",
    "provenance:\n  source_path: /home/claude/.claude/projects/-home-claude-secretproj/a.jsonl\n",
    "sources:\n  - resource: /home/claude/.claude/projects/-home-claude-SecretProj/a.jsonl\n",
    "project: /home/claude/.claude/projects/-home-claude-secretproj\n",
])
def test_an_excluded_project_behind_a_munged_claude_folder_is_held(kb, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb, policy=Policy(exclude_projects=frozenset({"secretproj"})))

    assert d.reasons == ["excluded_project"]


def test_a_munged_folder_of_the_machines_own_home_matches_too(kb, tmp_path):
    user_home = tmp_path / "people" / "dev.one"
    munged = re.sub(r"[^A-Za-z0-9]", "-", str(user_home))
    raw = _raw(f"source_path: {user_home}/.claude/projects/{munged}-secretproj/a.jsonl\n")
    d = run_gate(make_note(kb, raw=raw), kb, home=user_home, policy=Policy(exclude_projects=frozenset({"secretproj"})))

    assert d.reasons == ["excluded_project"]


@pytest.mark.parametrize("lines", [
    "source_path: /home/claude/.claude/projects/-home-claude-otherproj/abc.jsonl\n",
    "source_path: /home/claude/.claude/projects/-home-claude-my-secretproj2/abc.jsonl\n",
])
def test_a_munged_folder_of_another_project_is_not_held(kb, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb, policy=Policy(exclude_projects=frozenset({"secretproj"})))

    assert d.allowed


def test_an_excluded_project_behind_a_munged_folder_in_a_sidecar_value_holds_it(kb):
    side = _sidecar(kb, "document_id: x\nentities:\n  - name: A\n    description: see /x/.claude/projects/-home-claude-secretproj/a\n")
    d = run_gate(side, kb, policy=Policy(exclude_projects=frozenset({"secretproj"})))

    assert d.reasons == ["excluded_project"]


def test_the_munged_scrub_does_not_touch_flags_or_urls(kb, tmp_path):
    root_home = Path("/root")
    body = "use --root-dir and sudo -root, see https://example.org/-home-page.html and https://ex.com/-Users-guide\n"
    d = run_gate(make_note(kb, body=body), kb, home=root_home)

    assert d.allowed and body in d.text


def test_a_munged_project_path_is_still_scrubbed_next_to_urls(kb, tmp_path):
    user_home = tmp_path / "people" / "alice"
    munged = re.sub(r"[^A-Za-z0-9]", "-", str(user_home))
    body = (f"https://ex.com/-home-page ~/.claude/projects/{munged}-w/s.jsonl "
            "and ~/.claude/projects/-home-bob-w/t.jsonl and C:\\Users\\x\\.claude\\projects\\-home-eve-w\\u\n")
    text = run_gate(make_note(kb, body=body), kb, home=user_home).text

    assert "https://ex.com/-home-page" in text
    for name in ("alice", "bob", "eve"):
        assert name not in text


@pytest.mark.parametrize("lines", [
    "meta:\n  session_id: abcdef123456\n",
    "meta:\n  deeper:\n    - session_id: abcdef123456\n",
    "provenance:\n  inner:\n    session_id: abcdef123456\n",
    "meta:\n  SESSION_ID: abcdef123456\n",
])
def test_a_nested_private_field_that_already_looks_hashed_is_hashed_again(kb, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb)

    assert d.allowed and "abcdef123456" not in d.text


def test_a_nested_source_path_and_resource_are_made_safe_without_a_hold(kb, home):
    raw = _raw(f"project: app\nmeta:\n  source_path: {home}/code/app/src/a.py\n  resource: /srv/other/x\n  keep: yes please\n")
    d = run_gate(make_note(kb, raw=raw), kb, home=home)
    fm, _ = okf.parse_note(d.text)

    assert d.allowed and fm["meta"] == {"source_path": "src/a.py", "keep": "yes please"}


def test_a_note_without_private_fields_is_shared_byte_for_byte_after_the_deep_rewrite(kb):
    raw = _raw("meta:\n  a: [1, 2, {b: c}]\n  d: 2026-01-01\n")

    assert run_gate(make_note(kb, raw=raw), kb).text == raw


# ---------------------------------------------------------------- codex-6

EXCLUDE_SECRET = Policy(exclude_projects=frozenset({"secret"}))


@pytest.mark.parametrize("lines", [
    "project: pub\nmeta:\n  source_path: /home/bob/pub/secret/a.md\n",
    "project: pub\nlinks:\n  - resource: /home/bob/pub/secret/a.md\n",
    "project: pub\nprovenance:\n  inner:\n    source_path: /home/bob/pub/secret/a.md\n",
    "notes:\n  where: /srv/secret/x\n",
    "tags: [pub, secret]\n",
    "extra:\n  - [a, {b: /x/Secret/y}]\n",
    "where:\n  /srv/secret/x: 1\n",
    "source_path: " + json.dumps("C:\\Users\\bob\\.claude\\projects\\C--Users-bob-secret\\a.jsonl") + "\n",
    "meta:\n  folder: " + json.dumps("C:\\Users\\bob\\code\\secret\\a.md") + "\n",
    "source_path: /home/bob/.claude/projects/-home-bob-secret/a.jsonl\n",
    "source_path: /home/claude/.claude/projects/home-claude-secret/abc.jsonl\n",
])
def test_exclusion_reads_every_string_in_the_frontmatter_at_any_depth(kb, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb, policy=EXCLUDE_SECRET)

    assert d.reasons == ["excluded_project"]


def test_an_excluded_name_given_as_a_path_matches_its_folders_in_a_row(kb):
    policy = Policy(exclude_projects=frozenset({"code/secret"}))

    held = run_gate(make_note(kb, raw=_raw("source_path: /home/bob/code/secret/a.md\nproject: pub\n")), kb, policy=policy)
    shared = run_gate(make_note(kb, name="b.md", raw=_raw("source_path: /home/bob/other/secret/a.md\nproject: pub\n")), kb,
                      policy=policy)
    win = run_gate(make_note(kb, name="c.md", raw=_raw("meta:\n  p: " + json.dumps("C:\\x\\code\\Secret\\a") + "\n")), kb,
                   policy=policy)

    assert held.reasons == ["excluded_project"] and win.reasons == ["excluded_project"]
    assert shared.allowed


def test_prose_that_only_mentions_an_excluded_name_is_not_held(kb):
    raw = _raw('summary: "notes about secret things"\nnote: "a secret-less day, see a/b"\nproject: pub\n')

    assert run_gate(make_note(kb, raw=raw), kb, policy=EXCLUDE_SECRET).allowed


def test_a_value_equal_to_an_excluded_name_is_held_under_any_key(kb):
    d = run_gate(make_note(kb, raw=_raw("summary: Secret\n")), kb, policy=EXCLUDE_SECRET)

    assert d.reasons == ["excluded_project"]


def test_a_note_with_many_nested_values_and_no_excluded_name_is_shared(kb):
    nested = "".join(f"  k{i}:\n    - path: /home/bob/pub/src/f{i}.py\n      tags: [a-b, c_d]\n" for i in range(200))
    raw = _raw("project: pub\nmeta:\n" + nested)

    assert run_gate(make_note(kb, raw=raw), kb, policy=EXCLUDE_SECRET).allowed


def test_a_windows_munged_folder_in_a_sidecar_value_holds_it(kb):
    side = _sidecar(kb, "document_id: x\nentities:\n  - name: A\n    description: in C--Users-bob-secret-x\n")

    assert run_gate(side, kb, policy=EXCLUDE_SECRET).allowed
    side = _sidecar(kb, "document_id: x\nentities:\n  - name: A\n    description: C--Users-bob-secret-x\n")
    assert run_gate(side, kb, policy=EXCLUDE_SECRET).reasons == ["excluded_project"]


@pytest.mark.parametrize("lines", ["sources: []\n", "sources:\n", "sources: null\n"])
def test_empty_sources_do_not_count_as_a_rewrite(kb, lines):
    raw = _raw(lines)
    d = run_gate(make_note(kb, raw=raw), kb)

    assert d.allowed and d.text == raw and not d.paths_rewritten


def test_sources_emptied_by_filtering_are_dropped(kb):
    d = run_gate(make_note(kb, raw=_raw("project: app\nsources:\n  - resource: /srv/other/x\n")), kb)

    assert d.allowed and "sources" not in d.text and d.paths_rewritten


# ---------------------------------------------------------------- codex-7


@pytest.mark.parametrize("name, lines", [
    ("2024-01-01", "project: 2024-01-01\n"),
    ("true", "project: true\n"),
    ("yes", "project: yes\n"),
    ("1.10", "project: 1.10\n"),
    ("007", "project: 007\n"),
    ("007", "tags: [pub, 007]\n"),
    ("1.10", "meta:\n  version: 1.10\n"),
])
def test_exclusion_matches_the_scalar_text_as_written(kb, name, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb, policy=Policy(exclude_projects=frozenset({name})))

    assert d.reasons == ["excluded_project"]


@pytest.mark.parametrize("name, line", [
    ("2024", "    description: x\n  - name: 2024\n"),
    ("1.10", "    description: 1.10\n"),
    ("007", "    type: 007\n"),
])
def test_exclusion_matches_sidecar_scalars_as_written(kb, name, line):
    side = _sidecar(kb, "document_id: x\nentities:\n  - name: A\n" + line)
    d = run_gate(side, kb, policy=Policy(exclude_projects=frozenset({name})))

    assert d.reasons == ["excluded_project"]


def test_exclusion_sees_the_note_folder_path_as_one_string(kb):
    policy = Policy(exclude_projects=frozenset({"code/secret"}))

    held = run_gate(make_note(kb, sub="code/secret", name="a.md"), kb, policy=policy)
    deeper = run_gate(make_note(kb, sub="x/code/secret/y", name="b.md"), kb, policy=policy)
    other = run_gate(make_note(kb, sub="code/other/secret", name="c.md"), kb, policy=policy)
    flipped = run_gate(make_note(kb, sub="secret/code", name="d.md"), kb, policy=policy)

    assert held.reasons == ["excluded_project"] and deeper.reasons == ["excluded_project"]
    assert other.allowed and flipped.allowed


@pytest.mark.parametrize("value", [
    "My%20Secret",
    "/home/bob%2Fsecret/a.py",
    "/x/bob%252Fsecret/a",
    "git@github.com:bob/secret.git",
    "https://github.com/bob/secret.git",
    "a.py,secret/b.py",
    "secret:/x",
    "a;secret;b",
    "secret\u200b",
    "sec\u00adret",
    "sec%E2%80%8Bret",
    "\uff53\uff45\uff43\uff52\uff45\uff54",
    "C:\\x\\Secret.git",
])
def test_exclusion_normalises_before_matching(kb, value):
    name = "my secret" if value == "My%20Secret" else "secret"
    raw = _raw("project: pub\nsource_path: " + json.dumps(value) + "\n")
    d = run_gate(make_note(kb, raw=raw), kb, policy=Policy(exclude_projects=frozenset({name})))

    assert d.reasons == ["excluded_project"]


def test_a_normalised_name_in_a_sidecar_value_is_held(kb):
    side = _sidecar(kb, 'document_id: x\nentities:\n  - name: A\n    description: "git@h.com:bob/secret.git"\n')

    assert run_gate(side, kb, policy=EXCLUDE_SECRET).reasons == ["excluded_project"]


@pytest.mark.parametrize("value", [
    "notes about secret things",
    "100% done and 50%25 off",
    "https://github.com/bob/secrets.git",
    "/home/bob/other/a.py,b.py",
    "ordinary:text;here",
    "pub%2Fpublic",
])
def test_prose_and_other_projects_stay_shared_after_normalising(kb, value):
    raw = _raw("project: pub\nsource_path: " + json.dumps(value) + "\nsummary: " + json.dumps(value) + "\n")

    assert run_gate(make_note(kb, raw=raw), kb, policy=EXCLUDE_SECRET).allowed


# ---------------------------------------------------------------- codex-8


def test_a_name_left_by_stripping_a_tag_in_a_sidecar_is_held(kb):
    value = "secret <system-reminder>context</system-reminder>"
    side = _sidecar(kb, "document_id: x\nentities:\n  - name: " + json.dumps(value) + "\n")

    assert run_gate(side, kb, policy=EXCLUDE_SECRET).reasons == ["excluded_project"]


def test_a_name_left_by_stripping_a_tag_in_frontmatter_is_held(kb):
    raw = _raw("project: " + json.dumps("secret <system-reminder>x</system-reminder>") + "\n")

    assert run_gate(make_note(kb, raw=raw), kb, policy=EXCLUDE_SECRET).reasons == ["excluded_project"]


@pytest.mark.parametrize("lines", [
    "files: |\n  a.py\n  secret/b.py\n",
    "project: |\n  alpha\n  secret\n",
    'files: "a.py\\rsecret/b.py"\n',
    'files: "a.py\\nsecret"\n',
    "repo: 'https://x/?project=secret'\n",
    "repo: 'https://x/a&b=secret'\n",
    "repo: 'https://x/p#secret'\n",
    "repo: 'https://x/p?q=1&secret'\n",
])
def test_more_separators_split_a_value_into_folders(kb, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb, policy=EXCLUDE_SECRET)

    assert d.reasons == ["excluded_project"]


def test_a_block_scalar_line_in_a_sidecar_is_held(kb):
    side = _sidecar(kb, "document_id: x\nentities:\n  - name: |\n      alpha\n      secret\n")

    assert run_gate(side, kb, policy=EXCLUDE_SECRET).reasons == ["excluded_project"]


@pytest.mark.parametrize("lines", [
    "summary: |\n  alpha\n  secrets are kept\n",
    "repo: 'https://x/?project=pub&q=1#top'\n",
    "files: |\n  a.py\n  b/c.py\n",
])
def test_more_separators_do_not_hold_other_projects(kb, lines):
    assert run_gate(make_note(kb, raw=_raw(lines)), kb, policy=EXCLUDE_SECRET).allowed


@pytest.mark.parametrize("name", ["\u200b", "%2F", "/", " ; ", "\u00ad", "?&#"])
def test_an_excluded_name_with_nothing_left_after_normalising_is_a_config_error(tmp_path, monkeypatch, kb, name):
    user, _project = _config_env(tmp_path, monkeypatch)
    user.write_text("[sync]\nexclude_projects = [" + json.dumps(name) + "]\n")

    with pytest.raises(outbound.OutboundConfigError):
        outbound.load_policy()
    with pytest.raises(outbound.OutboundConfigError):
        outbound.gate(make_note(kb), kb, scan=NO_GITLEAKS)


def test_such_a_name_from_the_environment_is_a_config_error_too(tmp_path, monkeypatch):
    _config_env(tmp_path, monkeypatch)
    monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "ok,/")

    with pytest.raises(outbound.OutboundConfigError):
        outbound.load_policy()


@pytest.mark.parametrize("name, value, held", [
    ("code.git/secret", "/x/code.git/secret.git/a", True),
    ("code/secret", "/x/code.git/secret.git/a", True),
    ("code.git/secret.git", "/x/code/secret/a", True),
    ("secret", "git@host:bob/code.git/secret.git", True),
    ("code/secret", "/x/code.gitx/secret/a", False),
    ("secret", "/home/bob/secret.github.io", False),
    ("code/secret", "/x/codegit/secret.gitx", False),
])
def test_dot_git_is_compared_per_folder_in_both_forms(kb, name, value, held):
    raw = _raw("project: pub\nsource_path: " + json.dumps(value) + "\n")
    d = run_gate(make_note(kb, raw=raw), kb, policy=Policy(exclude_projects=frozenset({name})))

    assert (d.reasons == ["excluded_project"]) == held
    assert held or d.allowed


# ---------------------------------------------------------------- codex-9


def test_a_private_span_opened_in_a_rewritten_field_is_held(kb):
    raw = '---\ntitle: T\nsession_id: "<private>"\n---\n\nSECRETBODY</private> and more\n'
    d = run_gate(make_note(kb, raw=raw), kb)

    assert d.reasons == ["frontmatter_broken_by_strip"] and d.private_stripped and d.text == ""


def test_a_private_span_opened_in_a_dropped_source_path_is_held(kb):
    raw = '---\ntitle: T\nsource_path: "/srv/x/<private>"\n---\n\nSECRETBODY</private> and more\n'
    d = run_gate(make_note(kb, raw=raw), kb)

    assert d.reasons == ["frontmatter_broken_by_strip"]


def test_an_unclosed_private_span_in_the_body_is_held_not_truncated(kb):
    d = run_gate(make_note(kb, body="visible <private>never closed\nmore\n"), kb)

    assert d.reasons == ["private_span_unclosed"] and d.private_stripped and d.text == ""


def test_an_unclosed_private_span_in_a_sidecar_is_held(kb):
    side = _sidecar(kb, "document_id: x\nentities:\n  - name: A\n    description: <private>oops\n")

    assert run_gate(side, kb).reasons == ["private_span_unclosed"]


def test_a_stray_closing_private_tag_is_not_a_span(kb):
    d = run_gate(make_note(kb, body="a </private> b\n"), kb)

    assert d.allowed and "a </private> b" in d.text


def test_a_key_that_stripping_turns_into_visibility_local_is_held(kb):
    raw = _raw('"vis<system-reminder>x</system-reminder>ibility": local\n')
    d = run_gate(make_note(kb, raw=raw), kb)

    assert d.reasons == ["visibility_local"]


def test_a_key_that_stripping_turns_into_a_duplicate_is_held(kb):
    raw = _raw("ti<system-reminder>x</system-reminder>tle: A\n")
    d = run_gate(make_note(kb, raw=raw), kb)

    assert d.reasons == ["duplicate_key"]


def test_stripping_cannot_create_an_anchor(kb):
    raw = _raw("x: <system-reminder>y</system-reminder>&a 1\n")

    assert run_gate(make_note(kb, raw=raw), kb).reasons == ["yaml_alias"]


def test_an_ordinary_note_is_shared_byte_for_byte_after_the_second_check(kb):
    raw = _raw("project: app\ntags: [a, b]\n", body="Plain body with a/b and C:\\x.\n")

    assert run_gate(make_note(kb, raw=raw), kb).text == raw


def test_a_note_with_a_private_span_in_the_body_does_not_count_as_a_path_rewrite(kb):
    d = run_gate(make_note(kb, body="a <private>x</private> b\n"), kb)

    assert d.allowed and d.private_stripped and not d.paths_rewritten


@pytest.mark.parametrize("lines", [
    "files: >\n  a.py\n  secret/b.py\n",
    "files: a.py\n  secret/b.py\n",
    "files: \"alpha\\Lsecret\"\n",
    "files: \"alpha\\Nsecret\"\n",
    "files: \"alpha\\vsecret\"\n",
    "files: \"alpha\\fsecret\"\n",
    'files: "see src\\\\secret\\\\x.py now"\n',
])
def test_folded_multi_line_and_unicode_breaks_are_split(kb, lines):
    d = run_gate(make_note(kb, raw=_raw(lines)), kb, policy=EXCLUDE_SECRET)

    assert d.reasons == ["excluded_project"]


@pytest.mark.parametrize("lines", [
    "summary: >\n  notes about secret things\n  and more\n",
    "files: >\n  a.py\n  b/c.py\n",
    'files: "see src/main.py and the README"\n',
])
def test_folded_prose_and_other_paths_stay_shared(kb, lines):
    assert run_gate(make_note(kb, raw=_raw(lines)), kb, policy=EXCLUDE_SECRET).allowed


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_an_unreadable_folder_is_a_scan_error_not_a_clean_scan(kb, home, monkeypatch, tmp_path):
    make_note(kb, "a.md")
    make_note(kb, "b.md", sub="locked")
    locked = kb / "documents" / "locked"
    locked.chmod(0)
    try:
        report = outbound.scan_kb(kb, policy=Policy(), home=home, scan=NO_GITLEAKS)
        _cli_env(tmp_path, monkeypatch, home)
        result = _sync_check(kb)
    finally:
        locked.chmod(0o755)

    assert report["scan_errors"] == 1 and report["notes"]["total"] == 1
    assert result.exit_code == 1 and "scan errors: 1" in result.output


def test_a_readable_kb_reports_no_scan_errors(kb, home):
    make_note(kb, "a.md")

    assert outbound.scan_kb(kb, policy=Policy(), home=home, scan=NO_GITLEAKS)["scan_errors"] == 0


@pytest.mark.parametrize("name", ["/", "\u200b", "%2F", " ; "])
def test_a_policy_with_an_empty_name_cannot_be_built(name):
    with pytest.raises(outbound.OutboundConfigError):
        Policy(exclude_projects=frozenset({name}))


def test_the_environment_list_splits_on_commas_semicolons_and_newlines(tmp_path, monkeypatch):
    _config_env(tmp_path, monkeypatch)
    monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "one; two,three\nfour")

    assert outbound.load_policy().exclude_projects == {"one", "two", "three", "four"}


@pytest.mark.parametrize("name", ["a,b", "a;b", "a\nb"])
def test_a_name_that_looks_like_two_names_is_a_config_error(name):
    with pytest.raises(outbound.OutboundConfigError):
        Policy(exclude_projects=frozenset({name}))


def test_percent_encoding_is_decoded_until_stable(kb):
    from urllib.parse import quote

    value = "/x/bob/secret/a"
    for _ in range(6):
        value = quote(value, safe="")
    d = run_gate(make_note(kb, raw=_raw("source_path: " + json.dumps(value) + "\n")), kb, policy=EXCLUDE_SECRET)

    assert d.reasons == ["excluded_project"]


# ---------------------------------------------------------------- quoted paths and counts-only config errors


@pytest.mark.parametrize("value", [
    "fix in `secret/api.py`",
    '"secret/api.py"',
    "(secret/api.py)",
    "[secret/api.py]",
    "{secret/api.py}",
    "<secret/api.py>",
    "'secret/api.py'",
    "see (`secret/api.py`) now",
    "see \"secret/api.py\", then stop",
    "\u201csecret/api.py\u201d",
    "fix in (\"secret\\\\api.py\")",
    "ends with secret/api.py.",
])
def test_an_excluded_path_wrapped_in_quotes_backticks_or_brackets_is_held(kb, value):
    raw = _raw("summary: " + json.dumps(value) + "\n")

    assert run_gate(make_note(kb, raw=raw), kb, policy=EXCLUDE_SECRET).reasons == ["excluded_project"]


@pytest.mark.parametrize("value", [
    "fix in `other/api.py`",
    '"other/api.py"',
    "(see secrets/api.py)",
    "call `secret` now",
    'the "secret" word and (parens) and [lists]',
    "<b>bold</b> text with a/b",
    "notes about secret things",
])
def test_wrapped_paths_of_other_projects_and_plain_prose_stay_shared(kb, value):
    raw = _raw("summary: " + json.dumps(value) + "\n")

    assert run_gate(make_note(kb, raw=raw), kb, policy=EXCLUDE_SECRET).allowed


def test_a_wrapped_excluded_path_in_a_sidecar_value_is_held(kb):
    side = _sidecar(kb, "document_id: x\nentities:\n  - name: A\n    description: \"fix in (`secret/api.py`)\"\n")

    assert run_gate(side, kb, policy=EXCLUDE_SECRET).reasons == ["excluded_project"]


def test_a_config_error_names_the_entry_by_position_never_by_value(tmp_path, monkeypatch):
    user, _project = _config_env(tmp_path, monkeypatch)
    user.write_text('[sync]\nexclude_projects = ["fine", "acme;internal"]\n')

    with pytest.raises(outbound.OutboundConfigError) as caught:
        outbound.load_policy()

    message = str(caught.value)
    assert "entry 2" in message and "acme" not in message and "internal" not in message


def test_an_empty_entry_error_names_the_position_too(tmp_path, monkeypatch):
    user, _project = _config_env(tmp_path, monkeypatch)
    user.write_text('[sync]\nexclude_projects = ["fine", "fine2", "%2F"]\n')

    with pytest.raises(outbound.OutboundConfigError) as caught:
        outbound.load_policy()

    assert "entry 3" in str(caught.value) and "%2F" not in str(caught.value)


def test_an_environment_entry_error_names_the_position(tmp_path, monkeypatch):
    _config_env(tmp_path, monkeypatch)
    monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "fine,/")

    with pytest.raises(outbound.OutboundConfigError) as caught:
        outbound.load_policy()

    assert "REFLECT_SYNC_EXCLUDE_PROJECTS" in str(caught.value) and "entry 2" in str(caught.value)


@pytest.mark.parametrize("name", ["acme;internal", "acme,internal"])
def test_a_policy_built_in_code_does_not_echo_the_name_either(name):
    with pytest.raises(outbound.OutboundConfigError) as caught:
        Policy(exclude_projects=frozenset({name}))

    assert "acme" not in str(caught.value) and "internal" not in str(caught.value)


def test_sync_check_prints_no_project_name_for_a_bad_entry(kb, home, monkeypatch, tmp_path):
    make_note(kb, "a.md")
    user, _project = _config_env(tmp_path, monkeypatch)
    user.write_text('[sync]\nexclude_projects = ["acme;internal"]\n')
    monkeypatch.setattr(outbound, "gitleaks_scan", NO_GITLEAKS)
    monkeypatch.setattr(outbound.shutil, "which", lambda name: "/bin/true" if name == "gitleaks" else None)
    result = _sync_check(kb)

    assert result.exit_code == 2 and "acme" not in result.output and "internal" not in result.output


# ---------------------------------------------------------------- PR 90 round 2


@pytest.mark.parametrize("value", [
    'see "code/secret", then stop',
    'see "code/secret".',
    'see ("a/b/secret"), ok',
    "see (see `secret/a.py`).",
    "[x](secret/a.py)",
    'a [x](secret/a.py) b',
    '<a href="secret/a">link</a>',
    "**secret/a.py**",
    "_secret/a.py_",
    "|secret/a.py|",
    "\u00absecret/a\u00bb",
    "~~secret/a~~",
    "see **`secret/a.py`**, please",
])
def test_punctuation_after_a_closing_quote_and_inner_markup_do_not_hide_an_excluded_path(kb, value):
    raw = _raw("summary: " + json.dumps(value) + "\n")

    assert run_gate(make_note(kb, raw=raw), kb, policy=EXCLUDE_SECRET).reasons == ["excluded_project"]


@pytest.mark.parametrize("name, value", [
    (".secret", "see .secret/api.py"),
    ("[legacy]", "see [legacy]/x"),
    ("_secret", "see _secret/api.py"),
    ("-home-x-secret", "see -home-x-secret/a"),
    ("~secret", "see ~secret/a.py"),
])
def test_a_name_that_starts_with_punctuation_still_matches_the_original_piece(kb, name, value):
    raw = _raw("summary: " + json.dumps(value) + "\n")
    d = run_gate(make_note(kb, raw=raw), kb, policy=Policy(exclude_projects=frozenset({name})))

    assert d.reasons == ["excluded_project"]


@pytest.mark.parametrize("value", [
    "see .secret/api.py",
    "see ..secret/api.py",
    "see !secret/api.py",
])
def test_a_leading_dot_or_bang_makes_another_project_not_the_excluded_one(kb, value):
    raw = _raw("summary: " + json.dumps(value) + "\n")

    assert run_gate(make_note(kb, raw=raw), kb, policy=EXCLUDE_SECRET).allowed


@pytest.mark.parametrize("value", [
    "**bold** and _italic_ with [link](other/page.md)",
    "a=b and c|d and e~f",
    'see "src/main.py", then stop',
    '<a href="docs/index.html">home</a>',
    "plain prose, with commas. And a/b.",
])
def test_ordinary_markdown_and_markup_stay_shared(kb, value):
    raw = _raw("summary: " + json.dumps(value) + "\n")

    assert run_gate(make_note(kb, raw=raw), kb, policy=EXCLUDE_SECRET).allowed


def _cwd_config(tmp_path, monkeypatch, cwd_name="secretproj", home_name="secrethome"):
    home = tmp_path / home_name
    (home / ".reflect").mkdir(parents=True)
    work = tmp_path / cwd_name
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(work)
    for var in ("REFLECT_SYNC_EXCLUDE_PROJECTS", "REFLECT_CONFIG", "REFLECT_STATE_DIR"):
        monkeypatch.delenv(var, raising=False)
    return home / ".reflect" / "reflect.toml", work / ".reflect.toml"


def test_a_bad_project_layer_is_named_by_level_never_by_path(tmp_path, monkeypatch):
    _user, project = _cwd_config(tmp_path, monkeypatch)
    project.write_text("[sync\nbroken")

    with pytest.raises(outbound.OutboundConfigError) as caught:
        outbound.load_policy()

    message = str(caught.value)
    assert "project layer" in message and "secret" not in message and str(tmp_path) not in message


def test_a_bad_user_layer_is_named_by_level_never_by_path(tmp_path, monkeypatch):
    user, _project = _cwd_config(tmp_path, monkeypatch)
    user.write_text("[sync\nbroken")

    with pytest.raises(outbound.OutboundConfigError) as caught:
        outbound.load_policy()

    assert "user layer" in str(caught.value) and "secret" not in str(caught.value)


def test_a_missing_named_config_is_reported_as_reflect_config_not_its_path(tmp_path, monkeypatch):
    _cwd_config(tmp_path, monkeypatch)
    monkeypatch.setenv("REFLECT_CONFIG", str(tmp_path / "secretcfg" / "x.toml"))

    with pytest.raises(outbound.OutboundConfigError) as caught:
        outbound.load_policy()

    assert "REFLECT_CONFIG" in str(caught.value) and "secret" not in str(caught.value)


def test_a_config_that_is_a_folder_or_not_a_table_is_reported_without_a_path(tmp_path, monkeypatch):
    user, _project = _cwd_config(tmp_path, monkeypatch)
    user.mkdir()

    with pytest.raises(outbound.OutboundConfigError) as caught:
        outbound.load_policy()
    assert "not a regular file" in str(caught.value) and "secret" not in str(caught.value)

    user.rmdir()
    user.write_text('sync = "x"\n')
    with pytest.raises(outbound.OutboundConfigError) as caught:
        outbound.load_policy()
    assert "secret" not in str(caught.value)


def test_sync_check_stderr_has_no_config_path(kb, tmp_path, monkeypatch):
    make_note(kb, "a.md")
    _user, project = _cwd_config(tmp_path, monkeypatch)
    project.write_text("[sync\nbroken")
    result = _sync_check(kb)

    assert result.exit_code == 2 and "project layer" in result.output
    assert "secret" not in result.output and str(tmp_path) not in result.output


# ---------------------------------------------------------------- PR 90 round 3


@pytest.mark.parametrize("value", [
    "see \u201dsecret/api.py\u201d",
    "see \u201esecret/api.py\u201c",
    "see \u2019secret/api.py\u2019",
    "see \u201asecret/api.py\u2018",
    "see \u00bbsecret/api.py\u00ab",
    "see \u2039secret/api.py\u203a",
    "see \u201csecret/api.py\u201d",
    "see \u00absecret/api.py\u00bb",
])
def test_curly_quotes_and_guillemets_count_in_either_direction(kb, value):
    raw = _raw("summary: " + json.dumps(value) + "\n")

    assert run_gate(make_note(kb, raw=raw), kb, policy=EXCLUDE_SECRET).reasons == ["excluded_project"]


@pytest.mark.parametrize("value", [
    "see \u201dother/api.py\u201d",
    "see \u00bbother/api.py\u00ab and plain prose",
])
def test_curly_quoted_paths_of_other_projects_stay_shared(kb, value):
    raw = _raw("summary: " + json.dumps(value) + "\n")

    assert run_gate(make_note(kb, raw=raw), kb, policy=EXCLUDE_SECRET).allowed


@pytest.mark.parametrize("value", [
    "(" * 33 + "secret/a" + ")" * 33,
    "(" * 22 + "code/secret" + ")" * 22,
    "[" * 100 + "secret/a" + "]" * 100,
    '"' * 70 + "secret/a",
    "secret/a" + "." * 90,
    "(" * 40 + "x/secret/a.py" + ")" * 40 + ",",
])
def test_a_deeply_wrapped_path_is_still_tested_in_its_fully_unwrapped_form(kb, value):
    raw = _raw("summary: " + json.dumps("see " + value + " now") + "\n")

    assert run_gate(make_note(kb, raw=raw), kb, policy=EXCLUDE_SECRET).reasons == ["excluded_project"]


def test_a_deeply_wrapped_path_of_another_project_stays_shared(kb):
    value = "see " + "(" * 40 + "other/a.py" + ")" * 40 + " now"

    assert run_gate(make_note(kb, raw=_raw("summary: " + json.dumps(value) + "\n")), kb, policy=EXCLUDE_SECRET).allowed


def test_the_forms_tried_for_one_piece_are_bounded():
    value = "see " + "(" * 200 + "other/a.py" + ")" * 200 + " now"

    assert len(outbound._folder_lists(value)) < 60


# ---------------------------------------------------------------- #88 follow-ups


# A <private> tag in code is held like any other unclosed tag (fail closed): none of these may be shared.
_FENCE_LEAKS = {
    "inline": "Use `<private>` tags to hide text.\n",
    "fence": "Example:\n\n```\n<private>\nnot a span\n```\n\nafter.\n",
    "tilde_fence": "Example:\n\n~~~xml\n<private>\nnot a span\n~~~\n\nafter.\n",
    "indented_fence": "   ```\n<private>\n   ```\nafter.\n",
    "double_ticks": "Double ticks ``<private>`` work too.\n",
    "escaped_backtick": "Use \\`<private>LEAKESC\\` here.\n",
    "four_tilde_fence": "~~~~\n~~~\n<private>LEAK4T\n~~~~\n",
    "four_tilde_then_prose": "~~~~\ncode\n~~~~\n<private>LEAKAFTER4T\n~~~~\n",
    "tick_inside_a_matched_span": "<private>S `</private> <private>LEAKCS `\n",
    "crlf_fence": "```\r\n<private>LEAKCRLF\r\n```\r\n",
    "crlf_fence_pair": "```\r\nx\r\n```\r\n<private>LEAKCRLF2\r\n```\r\nx\r\n```\r\n",
    "sentinel_character": "Use `<private>` here \ue000 and \ue0000\ue001 more.\n",
    "code_then_real_opener": "Use `<private>` tags. Then <private>secret oops\n",
    "open_fence": "```\n<private>secret\nnever closed fence\n",
    "open_tick": "an open tick `<private>secret\n",
    "code_pair_then_opener": "`<private>` `</private>` <private>secret\n",
    "real_span_next_to_a_code_mention": "Use `<private>` tags: <private>TOPSECRET</private> done.\n",
}


@pytest.mark.parametrize("body", list(_FENCE_LEAKS.values()), ids=list(_FENCE_LEAKS))
def test_a_private_tag_in_code_is_held_like_any_other_unclosed_tag(kb, body):
    d = run_gate(make_note(kb, body=body), kb)

    assert d.reasons == ["private_span_unclosed"] and d.text == ""


def test_a_code_fence_line_in_frontmatter_does_not_make_a_body_tag_code(kb):
    # a fence line in a YAML block scalar once paired with a body fence and hid an unclosed tag
    raw = "---\nsummary: |\n  ```\nvisibility: shared\n---\n<private>LEAKB\nmore text\n```\n"
    d = run_gate(make_note(kb, raw=raw), kb)

    assert not d.allowed and "LEAKB" not in d.text


def test_a_tag_in_frontmatter_between_a_scalar_fence_and_a_body_fence_is_held(kb):
    raw = "---\nsummary: |\n  ```\n  <private>LEAKFM\nvisibility: shared\n---\nbody\n```\n"
    d = run_gate(make_note(kb, raw=raw), kb)

    assert not d.allowed and "LEAKFM" not in d.text


def test_a_private_tag_in_code_in_frontmatter_and_in_a_sidecar_is_held(kb):
    note = run_gate(make_note(kb, raw=_raw('summary: "Use `<private>` tags"\n')), kb)
    side = run_gate(_sidecar(kb, "document_id: x\nentities:\n  - name: A\n    description: 'the `<private>` tag'\n"), kb)

    assert not note.allowed and note.text == ""
    assert not side.allowed and side.text == ""


@pytest.mark.parametrize("body", [
    "Use `&lt;private&gt;` tags to hide text.\n",
    "Use `< private >` tags to hide text.\n",
    "Use `<priv\u200bate>` tags to hide text.\n",
])
def test_a_quoted_tag_that_the_filter_does_not_read_is_shared(kb, body):
    d = run_gate(make_note(kb, body=body), kb)

    assert d.allowed and not d.private_stripped and body in d.text


def test_a_code_quoted_opener_closed_later_is_a_real_span_and_is_removed(kb):
    d = run_gate(make_note(kb, body="x `<private>` TOPSECRET </private> tail\n"), kb)

    assert d.allowed and d.private_stripped and "TOPSECRET" not in d.text and "tail" in d.text


@pytest.fixture(autouse=False)
def _fresh_plugin_cfg():
    yield
    outbound._plugin_module("reflect_config").load_config(force_reload=True)


def _plugin_cfg():
    return outbound._plugin_module("reflect_config")


def test_both_loaders_split_the_exclusion_env_var_the_same_way(tmp_path, monkeypatch, _fresh_plugin_cfg):
    _config_env(tmp_path, monkeypatch)
    for raw in ("one; two,three\nfour", "a,b", "a;b;c", "  x ,, ;y\r\nz  ", "only"):
        monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", raw)
        plugin_side = {n.casefold() for n in _plugin_cfg().load_config(force_reload=True)["sync"]["exclude_projects"]}

        assert plugin_side == set(outbound.load_policy().exclude_projects), raw


def test_other_list_variables_still_split_on_commas_only(tmp_path, monkeypatch, _fresh_plugin_cfg):
    _config_env(tmp_path, monkeypatch)
    monkeypatch.setenv("REFLECT_PROVIDERS", "a;b,c")

    assert _plugin_cfg().load_config(force_reload=True)["discovery"]["enabled_providers"] == ["a;b", "c"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_sync_check_json_also_prints_the_scan_error_message_on_stderr(kb, home, monkeypatch, tmp_path):
    make_note(kb, "a.md")
    make_note(kb, "b.md", sub="locked")
    locked = kb / "documents" / "locked"
    locked.chmod(0)
    try:
        _cli_env(tmp_path, monkeypatch, home)
        result = _sync_check(kb, "--json")
    finally:
        locked.chmod(0o755)

    assert result.exit_code == 1 and json.loads(result.stdout)["scan_errors"] == 1
    assert "scan errors: 1" in result.stderr and "scan errors" not in result.stdout


def _quoted(value, times):
    from urllib.parse import quote

    for _ in range(times):
        value = quote(value, safe="")
    return value


def test_text_still_changing_after_the_decode_cap_is_held(kb):
    raw = _raw("source_path: " + json.dumps(_quoted("/x/bob/secret/a", 11)) + "\n")
    d = run_gate(make_note(kb, raw=raw), kb, policy=EXCLUDE_SECRET)

    assert d.reasons == ["undecodable_value"] and d.text == ""


def test_text_that_settles_at_the_decode_cap_is_still_matched(kb):
    raw = _raw("source_path: " + json.dumps(_quoted("/x/bob/secret/a", 10)) + "\n")

    assert run_gate(make_note(kb, raw=raw), kb, policy=EXCLUDE_SECRET).reasons == ["excluded_project"]


def test_a_sidecar_value_still_changing_after_the_cap_is_held(kb):
    side = _sidecar(kb, "document_id: x\nentities:\n  - name: A\n    description: " + json.dumps(_quoted("a/b", 12)) + "\n")

    assert run_gate(side, kb, policy=EXCLUDE_SECRET).reasons == ["undecodable_value"]


def test_percent_text_that_settles_early_is_not_held(kb):
    raw = _raw("summary: " + json.dumps("100% sure, 50%25 off, a%2Fb") + "\n")

    assert run_gate(make_note(kb, raw=raw), kb, policy=EXCLUDE_SECRET).allowed


def test_an_exclusion_name_that_never_settles_is_a_config_error():
    with pytest.raises(outbound.OutboundConfigError):
        Policy(exclude_projects=frozenset({_quoted("a/b", 12)}))


def test_the_form_cap_holds_on_every_insertion():
    deep = "(" * 300 + "x/a" + ")" * 300
    assert len(outbound._unwrapped(deep)) == outbound._MAX_FORMS
    for piece in ("x/a", "(x/a)", "\"'(x/a)'\".", "(" * 46 + "x/a" + ")" * 46, "(" * 8 + "x/a" + ")" * 9,
                  "[" * 24 + "q" + "]" * 24):
        assert len(outbound._unwrapped(piece)) <= outbound._MAX_FORMS


# ---------------------------------------------------------------- a plain-string provenance from the older auto-memory import

def imported(path: str, digest: str = "ab12cd34", name: str = "claude") -> str:
    return f"{name} auto-memory: {path} (content_hash {digest})"


def test_an_imported_provenance_string_is_shared_with_its_path_made_project_relative(kb, home):
    raw = _raw(f"project: app\nprovenance: \"{imported(str(home / 'code' / 'app' / 'mem' / 'a.md'))}\"\n")
    d = run_gate(make_note(kb, raw=raw), kb, home=home)
    assert d.allowed, d.reasons
    assert okf.parse_note(d.text)[0]["provenance"] == "claude auto-memory: mem/a.md (content_hash ab12cd34)"
    assert str(home) not in d.text


@pytest.mark.parametrize("where", ["home-no-project", "tilde"])
def test_an_imported_provenance_whose_path_cannot_be_made_relative_is_dropped_like_source_path(kb, home, where):
    path = str(home / "x" / "mem" / "a.md") if where == "home-no-project" else "~/x/mem/a.md"
    d = run_gate(make_note(kb, raw=_raw(f"project: app\nprovenance: \"{imported(path)}\"\n")), kb, home=home)
    assert d.allowed, d.reasons
    assert "provenance" not in okf.parse_note(d.text)[0] and str(home) not in d.text and "~/x" not in d.text


def test_an_imported_provenance_with_a_path_outside_the_home_folder_follows_the_same_rule(kb, home):
    inside = run_gate(make_note(kb, name="a.md", raw=_raw(f"project: app\nprovenance: \"{imported('/srv/data/app/mem/a.md')}\"\n")), kb, home=home)
    assert inside.allowed and okf.parse_note(inside.text)[0]["provenance"] == imported("mem/a.md")
    other = run_gate(make_note(kb, name="b.md", raw=_raw(f"project: app\nprovenance: \"{imported('/srv/data/other/b.md')}\"\n")), kb, home=home)
    assert other.allowed and "provenance" not in okf.parse_note(other.text)[0] and "/srv" not in other.text


@pytest.mark.parametrize("project", ["app", "elsewhere"])
def test_an_imported_provenance_with_a_secret_in_it_holds_the_note(kb, home, project):
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4P5q6R7s8"
    raw = _raw(f"project: {project}\nprovenance: \"{imported(str(home / 'code' / 'app' / token / 'a.md'))}\"\n")
    d = run_gate(make_note(kb, raw=raw), kb, home=home)
    assert not d.allowed and any(r.startswith("secret:") for r in d.reasons), d.reasons
    assert token not in d.text


@pytest.mark.parametrize("value", [
    "reflect-drain",
    "free text about where this came from",
    imported("(mem)/a.md"),
    imported("/home/u/code/app/a.md", digest="not-hex"),
    imported("/home/u/code/app/a.md", name="acme"),
    "note: " + imported("/home/u/code/app/a.md"),
    imported("/home/u/code/app/a.md") + " and more",
])
def test_any_other_plain_string_provenance_stays_held(kb, value):
    d = run_gate(make_note(kb, raw=_raw(f"provenance: \"{value}\"\n")), kb)
    assert not d.allowed and d.reasons == ["provenance_unsupported"]


def test_a_provenance_list_stays_held_even_of_imported_strings(kb):
    d = run_gate(make_note(kb, raw=_raw(f"provenance:\n  - \"{imported('/home/u/code/app/a.md')}\"\n")), kb)
    assert not d.allowed and d.reasons == ["provenance_unsupported"]


@pytest.mark.parametrize("tail", ["mem/a.md", "-notes/a.md", "a-b/-c.md", "~backup/a.md", "mem/~x/a.md", "C:x/a.md", "http:x/a.md"])
def test_the_shared_copy_of_an_imported_provenance_passes_the_receiving_gate_unchanged(kb, home, tmp_path, tail):
    raw = _raw(f"project: app\nprovenance: \"{imported(str(home / 'code' / 'app') + '/' + tail)}\"\n")
    first = run_gate(make_note(kb, raw=raw), kb, home=home)
    assert first.allowed
    other = tmp_path / "other-kb"
    (other / "documents").mkdir(parents=True)
    again = run_gate(make_note(other, raw=first.text), other, home=tmp_path / "other-home")     # another machine judges the copy
    assert again.allowed and again.text == first.text


def test_a_relative_path_in_an_imported_provenance_stays_as_it_is(kb):
    d = run_gate(make_note(kb, raw=_raw(f"provenance: \"{imported('mem/a.md')}\"\n")), kb)
    assert d.allowed and okf.parse_note(d.text)[0]["provenance"] == imported("mem/a.md")


def test_an_imported_provenance_that_climbs_out_with_dots_is_dropped(kb):
    d = run_gate(make_note(kb, raw=_raw(f"provenance: \"{imported('../../etc/a.md')}\"\n")), kb)
    assert d.allowed and "provenance" not in okf.parse_note(d.text)[0]
