"""`reflect search` on a base install: word search over the notes, no extras needed.

The subprocess tests run the real CLI in an interpreter where networkx,
nano-graphrag and sentence-transformers cannot be imported, which is what a
base install looks like.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

import reflect_kb
from reflect_kb import wordsearch
from reflect_kb.cli import learnings_cli

NOTES = {
    "lrn-locks": ("Migrations lock the users table",
                  "Adding a column with a default rewrote the whole table and blocked writes. "
                  "Add it nullable first, backfill in batches."),
    "lrn-retry": ("Retry loop hammered the payment gateway",
                  "The client retried at once without limit. Use exponential backoff with jitter "
                  "and an idempotency key."),
    "lrn-cache": ("Docker build cache invalidated on every commit",
                  "COPY came before the dependency install. Copy the lockfile first."),
    "lrn-time": ("Timezone bug shifted the nightly report",
                 "Local time was stored without an offset. Store timestamps in UTC."),
}


def _write_notes(root: Path, notes=NOTES) -> Path:
    docs = root / "documents"
    docs.mkdir(parents=True)
    for name, (title, body) in notes.items():
        (docs / f"{name}.md").write_text(
            f'---\nid: {name}\ntitle: "{title}"\nconfidence: high\n---\n\n# {title}\n\n{body}\n'
        )
    return docs


def _ids(context: str) -> list[str]:
    return [
        line[4:].strip()
        for chunk in context.split(wordsearch.CHUNK_SEPARATOR)
        for line in chunk.splitlines()
        if line.startswith("id: ")
    ]


@pytest.fixture
def docs(tmp_path) -> Path:
    return _write_notes(tmp_path)


# ------------------------------------------------------------------ the ranking

def test_a_paraphrase_finds_the_note_with_endings_folded(docs):
    out = wordsearch.search_context(docs, "payment client retrying with no backoff")
    assert _ids(out)[0] == "lrn-retry"


def test_a_title_word_outranks_a_body_word(tmp_path):
    docs = _write_notes(tmp_path, {
        "lrn-body": ("Something else", "The cache was cold after the deploy."),
        "lrn-title": ("Cache warmup", "Fill it before the traffic arrives."),
    })
    assert _ids(wordsearch.search_context(docs, "cache"))[0] == "lrn-title"


def test_whole_notes_come_back_joined_by_the_engine_separator(docs):
    out = wordsearch.search_context(docs, "docker build cache lockfile")
    assert out.startswith("---\nid: lrn-cache")
    assert "Copy the lockfile first." in out


def test_limit_caps_the_results(docs):
    query = "first column default copy lockfile"  # two notes hold three of these words each
    assert len(_ids(wordsearch.search_context(docs, query))) == 2
    assert len(_ids(wordsearch.search_context(docs, query, limit=1))) == 1


@pytest.mark.parametrize("query", [
    "what is a good recipe for sourdough bread",  # nothing in common
    "best time of year to visit lisbon",  # one shared word ("time") in a longer query is not a match
    "is it what we are",  # only words that carry no topic
    "",
])
def test_an_unrelated_or_empty_query_matches_nothing(docs, query):
    assert wordsearch.search_context(docs, query) == ""


def test_a_one_or_two_word_query_needs_only_one_shared_word(docs):
    assert _ids(wordsearch.search_context(docs, "idempotency")) == ["lrn-retry"]
    assert _ids(wordsearch.search_context(docs, "idempotency pizza")) == ["lrn-retry"]


def test_inflections_of_one_word_count_once_toward_the_two_word_gate(docs):
    assert wordsearch.search_context(docs, "cache caches pizza sourdough") == ""
    assert _ids(wordsearch.search_context(docs, "cache caches lockfile"))[0] == "lrn-cache"


def test_words_in_other_scripts_and_accents_are_kept(tmp_path):
    docs = _write_notes(tmp_path, {
        "lrn-cafe": ("Ein Café in Köln", "Die Größe des Raums."),
        "lrn-zh": ("部署失败", "部署失败 时 回滚"),
    })
    assert wordsearch.query_words("café") == ["café"]
    assert wordsearch.query_words("部署失败") == ["部署失败"]
    assert _ids(wordsearch.search_context(docs, "cafe"))[0] == "lrn-cafe"  # accents folded
    assert _ids(wordsearch.search_context(docs, "部署失败"))[0] == "lrn-zh"


def test_a_missing_folder_or_unreadable_note_is_not_an_error(tmp_path, docs):
    assert wordsearch.search_context(tmp_path / "nope", "cache") == ""
    (docs / "lrn-bad.md").write_bytes(b"\xff\xfe cache lockfile")
    assert "lrn-cache" in _ids(wordsearch.search_context(docs, "docker cache lockfile"))


def test_plain_ranking_counts_each_word_once_and_scales(docs, monkeypatch):
    monkeypatch.setattr(wordsearch, "_rank_fts5", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("x")))
    assert wordsearch.search_context(docs, "cache caches pizza sourdough") == ""
    many = {f"lrn-{i}": ("Cache note", "the cache was cold") for i in range(3000)}
    big = _write_notes(docs.parent / "big", many)
    assert len(_ids(wordsearch.search_context(big, "cache cold deploy", limit=5))) == 5


def test_without_fts5_the_plain_ranking_finds_the_same_notes(docs, monkeypatch):
    def no_fts5(*args, **kwargs):
        raise sqlite3.OperationalError("no such module: fts5")

    monkeypatch.setattr(wordsearch, "_rank_fts5", no_fts5)
    assert _ids(wordsearch.search_context(docs, "payment client retrying with no backoff"))[0] == "lrn-retry"
    assert _ids(wordsearch.search_context(docs, "nightly report timezone"))[0] == "lrn-time"
    assert wordsearch.search_context(docs, "what is a good recipe for sourdough bread") == ""


# ------------------------------------------------- the CLI on a base install (no extras)

_NO_EXTRAS = (
    "import sys\n"
    "for m in ('networkx', 'nano_graphrag', 'sentence_transformers'): sys.modules[m] = None\n"
    "from reflect_kb.cli.main import main\nmain()\n"
)


def _reflect(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("REFLECT_", "GLOBAL_LEARNINGS"))}
    env.update(
        HOME=str(tmp_path / "home"),
        GLOBAL_LEARNINGS_PATH=str(tmp_path),
        REFLECT_NO_DAEMON="1",
        PYTHONPATH=str(Path(reflect_kb.__file__).parent.parent),
    )
    return subprocess.run([sys.executable, "-c", _NO_EXTRAS, *args], env=env, capture_output=True, text=True)


def test_search_works_without_the_extras(tmp_path, docs):
    run = _reflect(tmp_path, "search", "payment client retrying with no backoff", "--format", "json")
    out = json.loads(run.stdout)
    assert run.returncode == 0 and "error" not in out
    assert out["search"] == "words" and _ids(out["context"])[0] == "lrn-retry"


def test_an_unrelated_search_without_the_extras_says_no_results(tmp_path, docs):
    run = _reflect(tmp_path, "search", "what is a good recipe for sourdough bread", "--format", "json")
    out = json.loads(run.stdout)
    assert out["results"] == [] and out["message"] == "No results found" and "error" not in out


def test_plain_output_names_word_search_and_shows_the_note(tmp_path, docs):
    run = _reflect(tmp_path, "search", "docker build cache lockfile")
    shown = run.stdout + run.stderr  # the console writes to stderr
    assert "Word search" in shown and "lockfile first" in shown


# --------------------------------------------- the full install behaves as it did

def _search(monkeypatch, tmp_path, engine) -> dict:
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(tmp_path))
    monkeypatch.setattr(learnings_cli, "_get_graph_engine", lambda: engine)
    res = CliRunner().invoke(learnings_cli.cli, ["search", "anything at all", "--format", "json"])
    return json.loads(res.stdout)


def test_with_the_graph_engine_its_answer_is_used_and_word_search_is_not(monkeypatch, tmp_path, docs):
    class Engine:
        def search(self, query, mode, only_context):
            return "---\nid: from-engine\n---\nbody"

    out = _search(monkeypatch, tmp_path, Engine())
    assert out["context"].startswith("---\nid: from-engine") and "search" not in out


def test_a_requested_postgres_workspace_is_never_replaced_by_a_local_search(monkeypatch, tmp_path, docs):
    class Engine:
        def search(self, query, mode, only_context):
            raise ImportError("No module named 'psycopg'")

    monkeypatch.setenv("REFLECT_PG_DSN", "postgresql://x/y")
    monkeypatch.setenv("REFLECT_WORKSPACE_ID", "w")
    out = _search(monkeypatch, tmp_path, Engine())
    assert "psycopg" in out["error"] and "context" not in out


def test_a_real_engine_failure_is_still_reported_not_hidden_by_word_search(monkeypatch, tmp_path, docs):
    class Engine:
        def search(self, query, mode, only_context):
            raise RuntimeError("index is corrupt")

    out = _search(monkeypatch, tmp_path, Engine())
    assert out["error"] == "index is corrupt" and out["results"] == []
