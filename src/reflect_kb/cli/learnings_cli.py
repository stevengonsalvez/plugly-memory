#!/usr/bin/env python3
"""
plugly-memory: knowledge base with GraphRAG search.

Provides semantic search over the global learnings repository
using nano-graphrag for vector + graph-based retrieval.
"""

import json
import os
import re
import hashlib
import shutil
import subprocess
import sys
import time
from pathlib import Path
from datetime import datetime
from typing import Optional, List, Dict, Any

import click
from rich.console import Console
from rich.table import Table
from rich.panel import Panel

from reflect_kb import __version__
from reflect_kb import note_identity, okf, outbound, outbox, wordsearch
from reflect_kb.cli import reindex_job
from reflect_kb.metrics import write_metric
from reflect_kb import errors as _err
from reflect_kb.identity import getenv

console = Console(stderr=True)

# Canonical KB root. Matches the plugin recall/ingest pipeline, which treats
# ~/.learnings as authoritative (recall.py resolve_kb_root, corpus.documents_root).
# Overridable via $GLOBAL_LEARNINGS_PATH (see get_repo_path). Previously
# ~/.claude/global-learnings, which diverged from the plugin root so a bare
# `reflect init` seeded an empty KB the recall pipeline never read.
DEFAULT_REPO_PATH = Path.home() / ".learnings"
DOCUMENTS_DIR = "documents"
CACHE_DIR = "nano_graphrag_cache"
WRITE_LOCK_WAIT_S = 10.0  # how long add waits for a migration or another writer


def get_repo_path() -> Path:
    env_path = os.environ.get("GLOBAL_LEARNINGS_PATH")
    if env_path:
        return Path(env_path)
    return DEFAULT_REPO_PATH


def ensure_repo_exists():
    repo = get_repo_path()
    (repo / DOCUMENTS_DIR).mkdir(parents=True, exist_ok=True)
    (repo / CACHE_DIR).mkdir(parents=True, exist_ok=True)


def documents_mtime(repo: Path) -> float:
    """Newest mtime across documents/ — INCLUDING the directory itself.

    The directory stat matters: adding or removing a note (as `reflect serve`
    archive/restore does) bumps the dir mtime even though it doesn't raise the
    max mtime of the surviving *.md files. Shared by the serve read-cache
    invalidation and index_is_stale so both agree on "documents/ changed".
    """
    docs = repo / DOCUMENTS_DIR
    if not docs.exists():
        return 0.0
    stamps = [docs.stat().st_mtime]
    stamps += [p.stat().st_mtime for p in docs.glob("*.md")]
    return max(stamps)


def index_is_stale() -> bool:
    """True when documents/ has changed since the graph cache was built.

    After a manual edit, `reflect add` failure, or a `reflect serve` mutation
    (including archive/restore), the nano-graphrag cache lags documents/ until
    `reflect reindex`. This lets `search` warn instead of silently returning
    stale results.
    """
    repo = get_repo_path()
    cache = repo / CACHE_DIR / "graph_chunk_entity_relation.graphml"
    if not cache.exists():
        return False
    try:
        return documents_mtime(repo) > cache.stat().st_mtime
    except OSError:
        return False


def parse_frontmatter(content: str) -> tuple[Dict[str, Any], str]:
    """(frontmatter, stripped body); ({}, content) when absent or unparseable.

    Splits only on `---` delimiter LINES (okf.parse_note): splitting on the
    text `---` let a value such as `title: cost --- benefit` truncate the
    block, and every reader (add, serve, importer) lost the note's metadata.
    """
    if not okf.has_frontmatter(content):
        return {}, content
    try:
        frontmatter, body = okf.parse_note(content)
    except ValueError:
        return {}, content
    return frontmatter, body.strip()


def generate_document_id(title: str, body: str = "") -> str:
    """Stable doc_id = slug(title) + sha256(title + body)[:6].

    Previously hashed title-only, which produced identical ids for any two
    docs sharing a slug-able title (capitalisation / punctuation collapses
    them). Under non-interactive subprocess that triggered click.confirm,
    which silently aborted — entire ingests dropped files. Including body
    in the hash makes collisions content-aware: same title + same body =>
    same id (idempotent re-ingest); same title + different body => distinct
    ids.
    """
    slug = okf.title_slug(title)
    hash_input = (title + "\n" + body).encode("utf-8", errors="replace")
    hash_suffix = hashlib.sha256(hash_input).hexdigest()[:6]
    return f"{slug}-{hash_suffix}"


def _existing_keys(note: Path, how: str) -> dict[str, str]:
    """The identity keys of the note about to be overwritten. A note whose keys cannot be read with
    certainty is never overwritten from elsewhere (its tombstone would be a guess)."""
    try:
        return note_identity.identity_of(note)
    except ValueError as exc:
        if how == "self":
            return {}
        console.print(f"[red]Error: {note.name} cannot be read safely ({exc}); fix it by hand first.[/red]")
        sys.exit(2)


def _refuse_ambiguous(what: str, matches: list[Path]) -> None:
    console.print(
        f"[red]Error: {len(matches)} notes already carry this {what} ({', '.join(p.name for p in matches)}); "
        f"the add is refused, --force does not change that. Give the file the exact uid of the note to "
        f"edit.[/red]")
    sys.exit(2)


def _check_in_place_copies(docs_dir: Path, source: Path, uid: str) -> None:
    """An in-place add leaves two notes with one uid when another file carries it (cp, a sync-conflict
    copy, a template, a hard link: a replace gives the edited file a new inode, so a link is a separate
    carrier too). The note is the file named `<slug>-<uid8>.md`: adding it passes, with a warning naming
    the other carriers; adding any other carrier is refused, naming the note."""
    here = source.resolve()
    carriers = note_identity.find_by_uid(docs_dir, uid)
    others = [p for p in carriers if p.resolve() != here]
    if not others:
        return
    owners = [p for p in carriers if p.stem.endswith("-" + okf.uid8(uid))]
    if len(owners) == 1 and owners[0].resolve() == here:
        console.print(
            f"[yellow]Warning: {', '.join(p.name for p in others)} also carry this uid: copies of "
            f"{source.name}. Remove the uid line from each copy.[/yellow]")
        return
    names = ", ".join(p.name for p in carriers)
    which = (f"{owners[0].name} is the note" if len(owners) == 1
             else "the note is the one named <slug>-<uid8>.md")
    console.print(
        f"[red]Error: {names} carry the same uid, so {source.name} may be a copy; nothing was written. "
        f"{which}: remove the uid line from the copy, then add again.[/red]")
    sys.exit(2)


def _resolve_note_target(
    docs_dir: Path, source: Path, frontmatter: Dict[str, Any], body: str,
) -> tuple[str, Path, str]:
    """(uid, destination, how the destination was found).

    A note edited where it lives is rewritten in place. A file from elsewhere updates an
    existing note only when it names that note's exact `uid`; one that matches by the old
    shared id, the pre-uid file name or the same text needs --force (see _confirm_overwrite),
    and several matches are refused outright. Otherwise a new `<slug>-<uid8>.md` is made.
    """
    try:
        return _resolve_note_target_unchecked(docs_dir, source, frontmatter, body)
    except note_identity.NoteUnreadable as exc:
        console.print(f"[red]Error: {exc}; fix it by hand first.[/red]")
        sys.exit(2)


def _resolve_note_target_unchecked(
    docs_dir: Path, source: Path, frontmatter: Dict[str, Any], body: str,
) -> tuple[str, Path, str]:
    src_uid = frontmatter.get("uid")
    src_uid = src_uid if okf.is_uid(src_uid) else None
    note_id = str(frontmatter.get("id") or "").strip() or None

    existing, how = None, ""
    try:
        if source.resolve().parent == docs_dir.resolve():
            existing, how = source, "self"
            if src_uid:      # an in-place add of a copy would leave two notes with one uid for good
                _check_in_place_copies(docs_dir, source, src_uid)
    except OSError:
        pass
    if existing is None and src_uid:
        by_uid = note_identity.find_by_uid(docs_dir, src_uid)
        if len(by_uid) > 1:
            _refuse_ambiguous("uid", by_uid)
        if by_uid:
            existing, how = by_uid[0], "uid"
    if existing is None and note_id:
        by_id = note_identity.find_by_id(docs_dir, note_id)
        if len(by_id) > 1:
            _refuse_ambiguous("id", by_id)
        if by_id:
            existing, how = by_id[0], "id"
    if existing is None:
        legacy = docs_dir / f"{generate_document_id(frontmatter['title'], body)}.md"
        if note_identity.is_plain_note(legacy):     # a symlink is never a target
            existing, how = legacy, "name"
        else:
            same = note_identity.find_same_text(docs_dir, str(frontmatter["title"]), body)
            if len(same) > 1:
                _refuse_ambiguous("text", same)
            if same:
                existing, how = same[0], "text"
    if existing is not None:
        kept = _existing_keys(existing, how).get("uid")
        return (kept if okf.is_uid(kept) else (src_uid or okf.new_uid())), existing, how

    uid = src_uid or okf.new_uid()
    dest = docs_dir / f"{okf.note_stem(frontmatter['title'], uid)}.md"
    while dest.exists():
        uid = okf.new_uid()
        dest = docs_dir / f"{okf.note_stem(frontmatter['title'], uid)}.md"
    return uid, dest, "new"


def _write_note_under_lock(
    repo: Path, source: Path, raw: bytes, frontmatter: Dict[str, Any], body: str, force: bool, restore: bool,
) -> tuple[str, Path, str, str]:
    """Resolve the target and write the note while the KB write lock is held.

    Returns (stored text, destination, uid, how the destination was found).
    """
    uid, dest, how = _resolve_note_target(repo / DOCUMENTS_DIR, source, frontmatter, body)
    content = raw.decode("utf-8")
    if how == "self" and note_identity.read_bytes(source) != raw:
        # The source was read before the lock; an edit got in while this add waited. Storing the old
        # snapshot would overwrite it.
        console.print(f"[red]Error: {source.name} changed while this add waited for the notes lock; "
                      f"nothing was written. Run the add again.[/red]")
        sys.exit(2)
    _confirm_overwrite(dest, how, force)

    for _attempt in range(5):
        # What the replacement is made from, taken for the target found NOW (a retry may find another):
        # the file itself for an in-place edit, else the target's bytes. A target that cannot be read
        # is never overwritten.
        expect = _expected_bytes(dest, how, raw)
        stored = _stored_text(raw, source, dest, uid, how, frontmatter, restore)
        if how != "new":
            if stored is not raw or source.resolve() != dest.resolve():
                try:
                    # bytes: no newline translation, CRLF survives
                    note_identity.write_note(dest, stored, expect=expect)
                except note_identity.NoteChanged as exc:
                    console.print(f"[red]Error: {exc}; nothing was written. Run the add again.[/red]")
                    sys.exit(2)
                if source.resolve() != dest.resolve():
                    shutil.copymode(source, dest)
            break
        try:
            note_identity.create_note(dest, stored)   # exclusive: a name taken meanwhile is never overwritten
        except FileExistsError:
            uid, dest, how = _resolve_note_target(repo / DOCUMENTS_DIR, source, frontmatter, body)
            _confirm_overwrite(dest, how, force)   # the clash may now point at an existing note
            continue
        shutil.copymode(source, dest)
        break
    else:
        console.print("[red]Error: could not find a free file name for the new note.[/red]")
        sys.exit(2)
    if stored is not raw:
        content = stored.decode("utf-8")

    return content, dest, uid, how


def _expected_bytes(dest: Path, how: str, raw: bytes) -> Optional[bytes]:
    if how == "new":
        return None
    if how == "self":
        return raw
    current = note_identity.read_bytes(dest)
    if current is None:
        console.print(f"[red]Error: {dest.name} cannot be read, so it is not overwritten.[/red]")
        sys.exit(2)
    return current


def _confirm_overwrite(dest: Path, how: str, force: bool) -> None:
    """Only a note edited where it lives is a plain edit. A file from elsewhere that names the
    note's exact uid overwrites it with --force, or a confirmation (exit 2 without a TTY; Click's
    Exit(0) when the user declines). One found any other way (old id, pre-uid name, same text)
    is never a prompt: only --force overwrites it."""
    if not dest.exists() or how == "self":
        return
    if force:
        return
    if how in ("id", "name", "text"):
        console.print(
            f"[red]Error: {dest.name} matches this file only by its old id, name or text. The add is "
            f"refused. Give the file the note's uid to edit it, or re-run with --force to overwrite it.[/red]")
        sys.exit(2)
    if not sys.stdin.isatty():
        console.print(
            f"[red]Error: document {dest.name} already exists and stdin is not a TTY.[/red]\n"
            f"[red]Re-run with --force to overwrite, or update the source title/body so the "
            f"generated id differs.[/red]"
        )
        sys.exit(2)
    if not click.confirm(f"Document {dest.name} exists. Overwrite?"):
        raise click.exceptions.Exit(0)


def _stored_text(
    raw: bytes, source: Path, dest: Path, uid: str, how: str, frontmatter: Dict[str, Any], restore: bool,
) -> bytes:
    """The bytes to store: OKF keys the note is missing, its uid, and any tombstone it already has.

    OKF v0.2 profile: only frontmatter lines are added; body bytes never change. An
    already-conformant note with a uid is stored byte-for-byte. An edit never revives a
    retired or superseded note: its tombstone stays whatever the source says, unless
    `add --restore` was given.
    """
    stored = raw
    old = _existing_keys(dest, how) if how != "new" else {}
    kept = {} if restore or not okf.is_tombstone(old.get("status"), old.get("superseded_by")) else {
        k: old[k] for k in ("status", "superseded_by") if old.get(k) not in (None, "")}
    try:
        text = raw.decode("utf-8")
        normalized = okf.normalize_note(
            text, actor=okf.writer_actor("reflect-cli"), now=okf.file_mtime(source))
        try:
            normalized = okf.adopt_uid(normalized, uid)
        except ValueError as e:
            console.print(f"[yellow]Warning: no uid written, run 'reflect migrate-ids': {e}[/yellow]")
        if normalized != text:
            stored = normalized.encode("utf-8")
    except (UnicodeDecodeError, ValueError) as e:
        console.print(f"[yellow]Warning: stored verbatim, could not add OKF keys: {e}[/yellow]")
    if kept:
        try:
            stored = okf.set_keys(stored.decode("utf-8"), kept).encode("utf-8")
        except (UnicodeDecodeError, ValueError) as e:
            console.print(f"[red]Error: {dest.name} is tombstoned and this edit cannot keep that: {e}[/red]")
            sys.exit(2)
    # A note's uid is permanent: never store a uid line that is not the selected uid. A note that has no
    # uid line and cannot take one is stored as it is, with the migrate-ids warning (no uid is reported).
    if _stored_uid(stored) != uid:
        if _has_uid_line(stored) or okf.is_uid(old.get("uid")):    # a uid that exists is never lost
            console.print(f"[red]Error: this edit cannot keep the uid of {dest.name} ({uid}); "
                          f"nothing was written. Fix the file's uid line by hand.[/red]")
            sys.exit(2)
        console.print(f"[yellow]Warning: {dest.name} has no uid and none could be written, run "
                      f"'reflect migrate-ids'.[/yellow]")
    return stored


def _stored_uid(stored: bytes) -> Optional[str]:
    try:
        return okf.read_keys(stored.decode("utf-8"), "uid").get("uid")
    except (UnicodeDecodeError, ValueError):
        return None


def _has_uid_line(stored: bytes) -> bool:
    return re.search(rb"(?m)^uid[ \t]*:", stored.split(b"\n---", 1)[0]) is not None


def iter_documents(errors: Optional[List[str]] = None):
    """Yield parsed documents one at a time (the KB is never held whole).

    A document that cannot be read or parsed is skipped with a warning; when
    ``errors`` is given the failure is also appended to it, so a caller that
    would act on a partial listing (a forced rebuild) can refuse to.
    """
    repo = get_repo_path()
    docs_dir = repo / DOCUMENTS_DIR

    for doc_path in sorted(docs_dir.glob("*.md")):
        try:
            content = doc_path.read_text()
            frontmatter, body = parse_frontmatter(content)
            if frontmatter:
                frontmatter["_path"] = str(doc_path)
                frontmatter["_body"] = body
                frontmatter["_full_content"] = content
                yield frontmatter
        except Exception as e:
            console.print(f"[yellow]Warning: Could not parse {doc_path}: {e}[/yellow]")
            if errors is not None:
                errors.append(f"{doc_path.name}: {e}")


def get_all_documents() -> List[Dict[str, Any]]:
    return list(iter_documents())


# Files a complete nano-graphrag index holds; a stage lacking one is not published.
NANO_GRAPHRAG_STORES = (
    "kv_store_full_docs.json",
    "kv_store_text_chunks.json",
    "vdb_chunks.json",
    "vdb_entities.json",
    "graph_chunk_entity_relation.graphml",
)
ADD_LOCK_WAIT_S = 10.0  # how long `add` waits on a running reindex before deferring to it


def _get_graph_engine():
    """Create a LearningsGraphEngine instance."""
    from reflect_kb.cli.graph_engine import LearningsGraphEngine, GraphEngineError

    repo = get_repo_path()
    cache_dir = repo / CACHE_DIR
    return LearningsGraphEngine(cache_dir)


def _graph_extras_missing(exc: Exception) -> bool:
    """True when `exc` says the optional graph stack is not installed.

    A shared Postgres workspace that was asked for is never replaced by a local
    search: its own errors (including missing Postgres packages) are reported."""
    if getenv("REFLECT_PG_DSN") and getenv("REFLECT_WORKSPACE_ID"):
        return False
    if isinstance(exc, ImportError):  # graph_engine itself imports networkx
        return True
    try:
        from reflect_kb.cli.graph_engine import GraphEngineError
    except ImportError:
        return False
    return isinstance(exc, GraphEngineError) and str(exc).startswith(
        ("nano-graphrag not installed", "sentence-transformers not installed")
    )


def _search_context(query: str, mode: str, limit: int) -> tuple[str, bool]:
    """(context, used_word_search): the graph engine, or on a base install without
    the graph extras a plain word search over the notes."""
    try:
        return _get_graph_engine().search(query, mode=mode, only_context=True), False
    except Exception as e:
        if not _graph_extras_missing(e):
            raise
    return wordsearch.search_context(get_repo_path() / DOCUMENTS_DIR, query, limit), True


@click.group()
@click.version_option(version=__version__)
@click.pass_context
def cli(ctx):
    """plugly-memory: knowledge base with GraphRAG search."""
    if ctx.invoked_subcommand not in ("migrate", "sync"):
        ensure_repo_exists()


@cli.command()
@click.argument("query")
@click.option(
    "--mode", "-m", default="naive",
    type=click.Choice(["naive", "local", "global"]),
    help="Search mode: naive (vector), local (graph neighborhood), global (communities)",
)
@click.option("--tags", "-t", help="Filter by tags (comma-separated, appended to query)")
@click.option("--category", "-c", help="Filter by category (appended to query)")
@click.option("--limit", "-l", default=10, help="Maximum results (default: 10)")
@click.option(
    "--format", "-f", "output_format", default="rich",
    type=click.Choice(["rich", "json", "simple"]),
)
def search(query: str, mode: str, tags: Optional[str], category: Optional[str],
           limit: int, output_format: str):
    """Search learnings using GraphRAG.

    Modes:
      naive  - Vector similarity only (fast, good for exact symptom matching)
      local  - Entity neighborhood search (finds related concepts via graph)
      global - Community-based search (broad patterns across all learnings)

    Examples:
        learnings search "tokio runtime panic"
        learnings search "async timeout" --mode local
        learnings search "n+1 query" --tags rust,performance
    """
    # Build enriched query with filters
    search_query = query
    if tags:
        search_query += f" tags: {tags}"
    if category:
        search_query += f" category: {category}"

    start = time.monotonic()
    try:
        context, word_search = _search_context(search_query, mode, limit)
    except Exception as e:
        write_metric(
            "search",
            query=query,
            mode=mode,
            error=str(e),
            hits=0,
            latency_ms=int((time.monotonic() - start) * 1000),
        )
        if output_format == "json":
            click.echo(json.dumps({
                "query": query, "mode": mode, "error": str(e), "results": []
            }))
        else:
            console.print(f"[red]Search error: {e}[/red]")
            console.print("[dim]Try running 'learnings reindex' to rebuild the graph.[/dim]")
        return

    # Warn (to stderr, so JSON stdout stays clean) when the graph cache lags
    # documents/ — e.g. after a `reflect serve` archive/confidence edit.
    if not word_search and index_is_stale():
        console.print(
            "[yellow]⚠ index is older than documents/ — results may be stale. "
            "Run `reflect reindex` to refresh.[/yellow]"
        )

    if not context or context.strip() == "":
        if output_format == "json":
            click.echo(json.dumps({
                "query": query, "mode": mode, "results": [],
                "message": "No results found",
            }))
        else:
            console.print("[yellow]No relevant results found.[/yellow]")
        return

    if output_format == "json":
        out = {"query": query, "mode": mode, "context": context}
        if word_search:
            out["search"] = "words"
        click.echo(json.dumps(out, indent=2, default=str))

    elif output_format == "simple":
        click.echo(context)

    else:
        console.print(f"\n[bold green]Results for:[/bold green] {query}")
        console.print(
            "[dim]Word search (graph extras not installed)[/dim]\n" if word_search
            else f"[dim]Mode: {mode}[/dim]\n"
        )
        console.print(Panel(
            context,
            title="[bold]GraphRAG Context[/bold]",
            border_style="green",
        ))

    write_metric(
        "search",
        query=query,
        mode=mode,
        hits=len(context) if context else 0,
        latency_ms=int((time.monotonic() - start) * 1000),
    )


@cli.command("rerank")
@click.argument("query")
@click.option(
    "--batch-size", default=20, show_default=True,
    help="Cross-encoder prediction batch size",
)
@click.option(
    "--model", "model_name", default=None,
    help="Override the cross-encoder model (default: ms-marco-MiniLM-L-6-v2)",
)
def rerank(query: str, batch_size: int, model_name: Optional[str]):
    """Score (query, candidate) pairs with a local cross-encoder (R2).

    Reads JSON from stdin:  {"candidates": [{"id": "...", "text": "..."}]}
    Writes JSON to stdout:  {"available": true, "model": "...",
                             "scores": {"<id>": <raw_logit>, ...}}

    The model auto-downloads on first use and is cached under
    ~/.reflect/models/ thereafter. On the slim build (no
    sentence-transformers) or any scoring failure this emits
    {"available": false, ...} and exits 0 — callers degrade silently.
    """
    from reflect_kb.recall.cross_encoder import (
        cross_encoder_available,
        get_reranker,
    )

    start = time.monotonic()
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else None
    except json.JSONDecodeError:
        payload = None
    candidates = payload.get("candidates") if isinstance(payload, dict) else None
    if not isinstance(candidates, list):
        click.echo(json.dumps({"available": False, "error": "invalid payload"}))
        return

    if not cross_encoder_available():
        click.echo(json.dumps({
            "available": False,
            "error": "sentence-transformers not installed (slim build)",
        }))
        return

    ids: List[str] = []
    texts: List[str] = []
    for cand in candidates:
        if isinstance(cand, dict) and "id" in cand and isinstance(cand.get("text"), str):
            ids.append(str(cand["id"]))
            texts.append(cand["text"])

    try:
        reranker = get_reranker(model_name=model_name, batch_size=batch_size)
        scores = reranker.score(query, texts)
    except Exception as e:  # model download/load/predict failure — degrade
        write_metric(
            "rerank",
            query=query,
            candidates=len(ids),
            error=str(e),
            latency_ms=int((time.monotonic() - start) * 1000),
        )
        click.echo(json.dumps({"available": False, "error": str(e)}))
        return

    click.echo(json.dumps({
        "available": True,
        "model": reranker.model_name,
        "scores": dict(zip(ids, scores)),
    }))
    write_metric(
        "rerank",
        query=query,
        candidates=len(ids),
        latency_ms=int((time.monotonic() - start) * 1000),
    )


@cli.command("embed")
@click.argument("query")
def embed(query: str):
    """Embed the query + candidate texts with the index embedding model (R3).

    Reads JSON from stdin:  {"candidates": [{"id": "...", "text": "..."}]}
    Writes JSON to stdout:  {"available": true, "model": "all-mpnet-base-v2",
                             "query_embedding": [...],
                             "embeddings": {"<id>": [<float>, ...], ...}}

    Vectors are unit-normalized all-mpnet-base-v2 — the SAME model
    nano-graphrag indexes chunks with, so recall's MMR diversity step
    measures similarity in the index's embedding space. On the slim build
    (no sentence-transformers) or any failure this emits
    {"available": false, ...} and exits 0 — callers degrade silently.
    """
    from reflect_kb.cli.graph_engine import EMBEDDING_MODEL_NAME

    start = time.monotonic()
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else None
    except json.JSONDecodeError:
        payload = None
    candidates = payload.get("candidates") if isinstance(payload, dict) else None
    if not isinstance(candidates, list):
        click.echo(json.dumps({"available": False, "error": "invalid payload"}))
        return

    ids: List[str] = []
    texts: List[str] = []
    for cand in candidates:
        if isinstance(cand, dict) and "id" in cand and isinstance(cand.get("text"), str):
            ids.append(str(cand["id"]))
            texts.append(cand["text"])

    try:
        engine = _get_graph_engine()
        vectors = engine.embed_texts([query] + texts)
    except Exception as e:  # slim build / model load failure — degrade
        write_metric(
            "embed",
            query=query,
            candidates=len(ids),
            error=str(e),
            latency_ms=int((time.monotonic() - start) * 1000),
        )
        click.echo(json.dumps({"available": False, "error": str(e)}))
        return

    # 6 decimals keeps stdout (and the caller's per-query cache) compact
    # without measurably moving cosine similarities.
    rounded = [[round(x, 6) for x in vec] for vec in vectors]
    click.echo(json.dumps({
        "available": True,
        "model": EMBEDDING_MODEL_NAME,
        "query_embedding": rounded[0],
        "embeddings": dict(zip(ids, rounded[1:])),
    }))
    write_metric(
        "embed",
        query=query,
        candidates=len(ids),
        latency_ms=int((time.monotonic() - start) * 1000),
    )


@cli.command()
@click.argument("file_path", type=click.Path(exists=True))
@click.option(
    "--entities", "-e", type=click.Path(exists=True),
    help="Path to .entities.yaml sidecar with pre-extracted entities",
)
@click.option(
    "--force", "-f", is_flag=True, default=False,
    help="Overwrite an existing document with the same generated ID without prompting.",
)
@click.option(
    "--restore", is_flag=True, default=False,
    help="Let this file's status/superseded_by replace a retired or superseded note's tombstone.",
)
@click.option(
    "--porcelain", is_flag=True, default=False,
    help="Also print one JSON line {\"uid\", \"path\"} on stdout for the stored note (for scripts).",
)
def add(file_path: str, entities: Optional[str], force: bool, restore: bool, porcelain: bool = False):
    """Add a learning document to the knowledge base.

    The document should have YAML frontmatter with at least:
    title, category, key_insight

    Examples:
        reflect add ./my-solution.md
        reflect add ./my-solution.md --entities ./my-solution.entities.yaml
        reflect add --force ./my-solution.md   # non-interactive overwrite
    """
    source = Path(file_path)
    raw = source.read_bytes()          # read once: what is parsed is exactly what is stored
    content = raw.decode("utf-8")

    frontmatter, body = parse_frontmatter(content)

    if not frontmatter:
        console.print("[red]Error: Document must have YAML frontmatter.[/red]")
        return

    required = ["title", "category", "key_insight"]
    missing = [f for f in required if f not in frontmatter]
    if missing:
        console.print(f"[red]Error: Missing required fields: {', '.join(missing)}[/red]")
        return

    repo = get_repo_path()
    (repo / DOCUMENTS_DIR).mkdir(parents=True, exist_ok=True)
    try:
        lock = note_identity.acquire_kb_write_lock(repo / DOCUMENTS_DIR, WRITE_LOCK_WAIT_S)
    except note_identity.KbBusy as exc:
        console.print(f"[red]Error: {exc}. Nothing was written; retry when it finishes.[/red]")
        sys.exit(2)
    try:
        content, dest, uid, how = _write_note_under_lock(repo, source, raw, frontmatter, body, force, restore)
    finally:
        note_identity.release_kb_write_lock(lock)
    if porcelain:     # machine-readable, on stdout: the human report (stderr) wraps and colours
        if _stored_uid(content.encode("utf-8")) == uid:     # only a uid the stored note carries
            click.echo(json.dumps({"uid": uid, "path": str(dest)}), nl=True)
        else:
            console.print("[yellow]Warning: --porcelain reports nothing: the stored note has no such uid.[/yellow]")

    # Load or auto-generate entity sidecar
    entities_formatted = None
    entity_count = 0
    rel_count = 0

    from reflect_kb.cli.entity_store import DocumentEntities, find_sidecar, auto_extract_entities, write_sidecar

    if entities:
        # Explicit sidecar provided — use it as-is
        entities_path = Path(entities)
        doc_entities = DocumentEntities.from_yaml_file(entities_path)
        entities_formatted = doc_entities.to_graphrag_format()
        entity_count = doc_entities.entity_count
        rel_count = doc_entities.relationship_count

        # Save sidecar alongside document
        sidecar_dest = dest.with_suffix(".entities.yaml")
        shutil.copy(entities_path, sidecar_dest)
    else:
        # Auto-generate entities from document content (heuristic, no LLM)
        try:
            doc_entities = auto_extract_entities(content, frontmatter)
            if doc_entities.entity_count > 0:
                entities_formatted = doc_entities.to_graphrag_format()
                entity_count = doc_entities.entity_count
                rel_count = doc_entities.relationship_count

                write_sidecar(dest, doc_entities)
                console.print(f"[dim]Auto-generated sidecar: {entity_count} entities, {rel_count} relationships[/dim]")
            else:
                console.print("[dim]No entities extracted (document too short or generic)[/dim]")
        except Exception as e:
            console.print(f"[yellow]Warning: Auto-extraction failed: {e}[/yellow]")

    if outbox.commit_on_write(repo, dest) == "refused":     # never raises; a no-op unless sync.enabled
        click.echo(outbox.refusal_notice(), err=True)

    # Insert into graph. The reindex lock keeps a concurrent reindex's final
    # swap from replacing the cache under us and dropping this doc; if a
    # reindex holds it past the wait, the doc is already saved and that run
    # (or the next incremental one) indexes it.
    try:
        live = repo / CACHE_DIR
        with reindex_job.reindex_lock(live, wait=ADD_LOCK_WAIT_S):
            from reflect_kb.cli.graph_engine import LearningsGraphEngine

            reindex_job.recover_interrupted_swap(live, LearningsGraphEngine.indexed_doc_keys)
            if reindex_job.trusted_keys(
                live, LearningsGraphEngine.indexed_doc_keys, NANO_GRAPHRAG_STORES
            ) is None:
                # An earlier add may have died after full_docs and before the vectors; nano-graphrag
                # would skip this doc as a duplicate and we would certify it. Leave it to a rebuild.
                raise reindex_job.ReindexError("the index cannot be extended safely")
            engine = _get_graph_engine()
            with console.status("[bold green]Indexing document..."):
                engine.insert_document(content, entities_formatted=entities_formatted)
            # only now is the doc committed: full_docs is written before its vectors
            reindex_job.record_commit(
                live, LearningsGraphEngine.doc_key(content), LearningsGraphEngine.indexed_doc_keys
            )
        console.print(f"[green]Indexed into graph[/green]")
    except reindex_job.ReindexBusy:
        console.print(
            "[yellow]A reindex is running; document saved, it will be indexed "
            "by that run or the next 'reflect reindex'.[/yellow]"
        )
    except reindex_job.ReindexError as e:
        console.print(
            f"[yellow]Not indexed now ({e}); document saved. "
            "Run 'reflect reindex' to rebuild the index.[/yellow]"
        )
    except Exception as e:
        console.print(f"[yellow]Warning: Graph indexing failed: {e}[/yellow]")
        console.print("[dim]Document saved. Run 'learnings reindex' to retry.[/dim]")

    _sync_qmd()

    console.print(f"[green]{'Updated' if how != 'new' else 'Added'}:[/green] {dest}")
    console.print(f"[dim]uid: {uid}[/dim]")
    console.print(f"[dim]Title: {frontmatter['title']}[/dim]")
    console.print(f"[dim]Category: {frontmatter['category']}[/dim]")
    if entity_count:
        console.print(f"[dim]Entities: {entity_count}, Relationships: {rel_count}[/dim]")


def _sync_qmd() -> None:
    """Keep QMD in sync with the KB (if installed).

    `qmd embed` only embeds files QMD already tracks, so we MUST run
    `qmd update` first to rescan the collection for newly-added files —
    otherwise new docs are visible to GraphRAG but silently missing from
    QMD. Graceful if qmd absent.

    Both subprocesses are synchronous and can take ~10s-2min on large KBs.
    Echo progress so a user isn't staring at a silent terminal.
    """
    if shutil.which("qmd"):
        try:
            console.print("[dim]QMD: rescanning collection…[/dim]")
            subprocess.run(["qmd", "update"], capture_output=True, timeout=30)
            console.print("[dim]QMD: embedding new docs (up to 2 min on large KBs)…[/dim]")
            subprocess.run(["qmd", "embed"], capture_output=True, timeout=120)
            console.print("[green]QMD index + embeddings updated[/green]")
        except Exception as e:
            console.print(f"[yellow]Warning: QMD sync failed: {e}[/yellow]")


# Exit code for "stopped early, progress saved, run again" (BSD EX_TEMPFAIL).
REINDEX_INCOMPLETE_RC = 75


def _prepare_for_index(doc: Dict[str, Any]):
    """(text, entities_formatted) for one document; writes a missing sidecar."""
    from reflect_kb.cli.entity_store import (
        DocumentEntities, find_sidecar, auto_extract_entities, write_sidecar,
    )

    doc_path = Path(doc["_path"])
    title = doc.get("title", doc.get("name", doc_path.name))

    if not find_sidecar(doc_path):
        try:
            fm = {k: v for k, v in doc.items() if not k.startswith("_")}
            doc_entities = auto_extract_entities(doc["_full_content"], fm)
            if doc_entities.entity_count > 0:
                write_sidecar(doc_path, doc_entities)
        except Exception as e:
            msg = f"Auto-extract failed for {title}: {e}"
            console.print(f"  [yellow]Warning: {msg}[/yellow]")
            _err.append(
                severity="warn", source="parse",
                kind="autoextract_" + type(e).__name__.lower(),
                message=msg,
                context={"path": str(doc_path), "title": title},
            )

    entities_formatted = None
    sidecar_path = find_sidecar(doc_path)
    if sidecar_path:
        try:
            doc_entities = DocumentEntities.from_yaml_file(sidecar_path)
            entities_formatted = doc_entities.to_graphrag_format()
            console.print(f"  [dim]{title} - {doc_entities.entity_count} entities[/dim]")
        except Exception as e:
            msg = f"Bad sidecar for {title}: {e}"
            console.print(f"  [yellow]Warning: {msg}[/yellow]")
            _err.append(
                severity="warn", source="parse",
                kind="sidecar_" + type(e).__name__.lower(),
                message=msg,
                context={"path": str(sidecar_path), "title": title},
            )
    else:
        console.print(f"  [dim]{title} - no sidecar (placeholder entities)[/dim]")
    return doc["_full_content"], entities_formatted


@cli.command()
@click.option("--force", is_flag=True, help="Rebuild every document (the live index is replaced only when the rebuild finishes)")
@click.option(
    "--batch-size", type=click.IntRange(min=1), envvar="REFLECT_REINDEX_BATCH",
    default=None, help="Documents per batch; bounds memory (default 50)",
)
@click.option(
    "--max-seconds", type=click.FloatRange(min=1), envvar="REFLECT_REINDEX_MAX_SECONDS",
    default=None, help="Stop after the current batch once this many seconds have passed (exit 75; run again to continue)",
)
def reindex(force: bool, batch_size: Optional[int] = None, max_seconds: Optional[float] = None):
    """Index new documents into the GraphRAG graph.

    Incremental by default: documents already indexed (same content) are
    skipped. Work happens in a staging copy in batches and replaces the live
    index only on success, so a killed or failed run never leaves recall
    empty and the next run resumes where it stopped. --force rebuilds
    everything from scratch (still staged; the old index stays until done).

    Examples:
        learnings reindex
        learnings reindex --force
        learnings reindex --max-seconds 240
    """
    from reflect_kb.cli.graph_engine import LearningsGraphEngine

    repo = get_repo_path()
    live = repo / CACHE_DIR
    docs_dir = repo / DOCUMENTS_DIR
    from reflect_kb import outbox, outbox_index

    if outbox.outbox_repo() is not None and outbox._real(repo) == outbox.bound_kb():
        # notes that came from other machines are indexed from the sync outbox: one job covers both
        try:
            done = outbox_index.update_index(
                repo, force=force, batch_size=batch_size, max_seconds=max_seconds,
                log=lambda m: console.print(f"[dim]{m}[/dim]"))
        except reindex_job.ReindexBusy:
            console.print("[yellow]Another reindex is running; skipping.[/yellow]")
            return
        except Exception as e:
            console.print(f"\n[red]Indexing error: {e}[/red]")
            sys.exit(1)
        if done is not None:
            console.print(f"\n[green]Indexed {done.indexed} new documents[/green] ({done.total} total)")
            if done.indexed or done.rebuilt:
                _sync_qmd()
            if not done.complete:
                sys.exit(REINDEX_INCOMPLETE_RC)
            return
    if not any(docs_dir.glob("*.md")):
        console.print("[yellow]No documents to index.[/yellow]")
        return

    def make_engine(cache_dir: Path):
        engine = LearningsGraphEngine(cache_dir)
        # The model daemon loads its model without the CPU pin and encodes on
        # its own worker threads, which aborts Metal on Apple Silicon; embed
        # in-process (CPU, see reflect_kb.device) for this batch job instead.
        engine.use_daemon = sys.platform != "darwin"
        return engine

    source_errors: List[str] = []
    try:
        result = reindex_job.run_reindex(
            live,
            iter_documents(errors=source_errors),
            required_files=NANO_GRAPHRAG_STORES,
            source_errors=source_errors,
            text_of=lambda d: d["_full_content"],
            prepare=_prepare_for_index,
            make_engine=make_engine,
            indexed_keys=LearningsGraphEngine.indexed_doc_keys,
            doc_key=LearningsGraphEngine.doc_key,
            force=force,
            batch_size=batch_size or reindex_job.DEFAULT_BATCH_SIZE,
            max_seconds=max_seconds,
            log=lambda m: console.print(f"[dim]{m}[/dim]"),
        )
    except reindex_job.ReindexBusy:
        console.print("[yellow]Another reindex is running; skipping.[/yellow]")
        return
    except Exception as e:
        console.print(f"\n[red]Indexing error: {e}[/red]")
        console.print("[dim]The previous index is untouched; run 'learnings reindex' to retry.[/dim]")
        sys.exit(1)

    console.print(
        f"\n[green]Indexed {result.indexed} new documents[/green] "
        f"({result.skipped} already indexed, {result.total} total)"
    )
    if result.indexed or result.published:
        _sync_qmd()
    if not result.complete:
        console.print(
            f"[yellow]Stopped early ({result.stop_reason}); progress saved. "
            "Run 'learnings reindex' again to continue.[/yellow]"
        )
        sys.exit(REINDEX_INCOMPLETE_RC)


@cli.command("generate-sidecars")
@click.option("--force", is_flag=True, help="Regenerate all sidecars, even existing ones")
def generate_sidecars(force: bool):
    """Generate entity sidecars for documents missing them.

    Uses heuristic extraction (no LLM required) to create .entities.yaml
    sidecar files from document content. This ensures every document
    contributes entities and relationships to the knowledge graph.

    Use --force to regenerate all sidecars, replacing existing ones.

    Examples:
        learnings generate-sidecars
        learnings generate-sidecars --force
    """
    documents = get_all_documents()

    if not documents:
        console.print("[yellow]No documents found.[/yellow]")
        return

    from reflect_kb.cli.entity_store import find_sidecar, auto_extract_entities, write_sidecar

    generated = 0
    skipped = 0
    failed = 0

    for doc in documents:
        doc_path = Path(doc["_path"])
        title = doc.get("title", doc.get("name", doc_path.name))

        existing_sidecar = find_sidecar(doc_path)
        if existing_sidecar and not force:
            skipped += 1
            continue

        try:
            fm = {k: v for k, v in doc.items() if not k.startswith("_")}
            doc_entities = auto_extract_entities(doc["_full_content"], fm)

            if doc_entities.entity_count > 0:
                write_sidecar(doc_path, doc_entities)
                generated += 1
                console.print(
                    f"  [green]{title}[/green] - "
                    f"{doc_entities.entity_count} entities, "
                    f"{doc_entities.relationship_count} relationships"
                )
            else:
                skipped += 1
                console.print(f"  [dim]{title} - no entities extracted[/dim]")
        except Exception as e:
            failed += 1
            console.print(f"  [yellow]{title} - failed: {e}[/yellow]")

    console.print(f"\n[bold]Results:[/bold]")
    console.print(f"  Generated: {generated}")
    console.print(f"  Skipped:   {skipped}")
    if failed:
        console.print(f"  Failed:    {failed}")
    console.print(
        f"\n[dim]Run 'learnings reindex --force' to rebuild the graph with new sidecars.[/dim]"
    )


@cli.command()
def init():
    """Initialize the global learnings repository.

    Creates the directory structure at ~/.learnings/
    and initializes a git repository.
    """
    repo = get_repo_path()

    console.print(f"[bold]Initializing global learnings at {repo}[/bold]")

    (repo / DOCUMENTS_DIR).mkdir(parents=True, exist_ok=True)
    (repo / CACHE_DIR).mkdir(parents=True, exist_ok=True)

    # Initialize git if not already a repo
    if not (repo / ".git").exists():
        import subprocess

        subprocess.run(["git", "init"], cwd=str(repo), capture_output=True)
        console.print("[green]Git repository initialized[/green]")

        # Create .gitignore if missing
        gitignore = repo / ".gitignore"
        if not gitignore.exists():
            gitignore.write_text(outbound.kb_gitignore_text())

        subprocess.run(
            ["git", "add", "."], cwd=str(repo), capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "Initialize global learnings", "--quiet"],
            cwd=str(repo), capture_output=True,
        )
    else:
        console.print("[dim]Git repository already exists[/dim]")

    console.print(f"[green]Ready.[/green]")
    console.print(f"[dim]Documents: {repo / DOCUMENTS_DIR}[/dim]")
    console.print(f"[dim]Graph cache: {repo / CACHE_DIR}[/dim]")


@cli.command("critical-patterns")
@click.option("--language", "-l", help="Filter by programming language")
@click.option("--domain", "-d", help="Filter by domain (backend, frontend, etc.)")
def critical_patterns(language: Optional[str], domain: Optional[str]):
    """Show critical patterns that should always be considered.

    These are high-confidence, widely-applicable patterns.

    Examples:
        learnings critical-patterns
        learnings critical-patterns --language rust
    """
    documents = get_all_documents()

    patterns = [
        d for d in documents
        if d.get("confidence") == "high"
        and d.get("category") in ["architecture-decisions", "patterns"]
    ]

    if language:
        patterns = [
            d for d in patterns
            if d.get("language", "").lower() == language.lower()
            or language.lower() in [t.lower() for t in d.get("tags", [])]
        ]

    if domain:
        patterns = [
            d for d in patterns
            if domain.lower() in d.get("_body", "").lower()
            or domain.lower() in [t.lower() for t in d.get("tags", [])]
        ]

    if not patterns:
        console.print("[yellow]No critical patterns found matching filters.[/yellow]")
        return

    console.print(f"[bold]Critical Patterns ({len(patterns)})[/bold]\n")

    for p in patterns:
        console.print(Panel(
            f"[bold]{p.get('title', 'Untitled')}[/bold]\n\n"
            f"{p.get('key_insight', 'No insight provided')}",
            border_style="red",
        ))


@cli.command()
def stats():
    """Show statistics about the knowledge base."""
    repo = get_repo_path()
    documents = get_all_documents()

    table = Table(title="Knowledge Base Statistics")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", style="green")

    table.add_row("Total Documents", str(len(documents)))
    table.add_row("Repository", str(repo))

    # Graph stats
    try:
        engine = _get_graph_engine()
        graph_stats = engine.get_stats()
        table.add_row("Graph Entities", str(graph_stats.get("entity_count", 0)))
        table.add_row("Graph Relationships", str(graph_stats.get("relationship_count", 0)))
    except Exception:
        table.add_row("Graph Status", "Not initialized")

    # Entity sidecar stats
    from reflect_kb.cli.entity_store import find_sidecar

    docs_with_entities = 0
    for doc in documents:
        if find_sidecar(Path(doc["_path"])):
            docs_with_entities += 1
    table.add_row("Docs with Entities", f"{docs_with_entities}/{len(documents)}")

    console.print(table)

    if not documents:
        console.print("[yellow]Knowledge base is empty.[/yellow]")
        return

    # Category breakdown
    categories: Dict[str, int] = {}
    for doc in documents:
        cat = doc.get("category", "uncategorized")
        categories[cat] = categories.get(cat, 0) + 1

    cat_table = Table(title="\nBy Category")
    cat_table.add_column("Category", style="cyan")
    cat_table.add_column("Count", style="green")

    for cat, count in sorted(categories.items(), key=lambda x: -x[1]):
        cat_table.add_row(cat, str(count))

    console.print(cat_table)

    # Confidence breakdown
    confidence: Dict[str, int] = {}
    for doc in documents:
        conf = doc.get("confidence", "unknown")
        confidence[conf] = confidence.get(conf, 0) + 1

    conf_table = Table(title="\nBy Confidence")
    conf_table.add_column("Confidence", style="cyan")
    conf_table.add_column("Count", style="green")

    for conf, count in sorted(confidence.items()):
        conf_table.add_row(conf, str(count))

    console.print(conf_table)


@cli.command('timeline')
@click.option('--explain', 'explain_row', default=None,
              help='Print drill-down for a single row (REC, MEM, ING, DRN, TOK, ERR, COM, AGT) or "all".')
def timeline(explain_row):
    """Show or drill into the reflect timeline dashboard.

    Without --explain, prints a usage hint. With --explain, shells out to
    the agents-in-a-box reflect plugin's reflect_timeline.sh helper to
    render the drill-down. The helper is auto-discovered via
    $CLAUDE_PLUGIN_ROOT, then via the newest matching plugin cache dir
    the active plugly-memory (or legacy reflect) plugin install.
    """
    if not explain_row:
        click.echo("Live dashboard renders on your Claude Code statusline.")
        click.echo(
            "Run `reflect timeline --explain <ROW>` for drill-down. "
            "ROW = REC|MEM|ING|DRN|TOK|ERR|COM|AGT|all"
        )
        return

    # Only an enabled, in-scope install of plugly-memory or the legacy reflect plugin, in any
    # marketplace. CLAUDE_PLUGIN_ROOT is honoured only when it IS one of those installs; the
    # post-split layout nests scripts under <root>/plugin/scripts/.
    from reflect_kb.identity import plugin_roots

    roots = plugin_roots()
    plugin_root = os.environ.get('CLAUDE_PLUGIN_ROOT')
    if plugin_root and os.path.realpath(plugin_root) in {os.path.realpath(r) for r in roots}:
        roots = [plugin_root]
    matches = [str(Path(root) / sub / 'reflect_timeline.sh') for root in roots
               for sub in ('plugin/scripts', 'scripts')]
    matches = [m for m in matches if os.path.isfile(m)]
    helper = max(matches, key=os.path.getmtime) if matches else None

    if not helper:
        click.echo(click.style("error: reflect plugin not found.", fg='red'), err=True)
        click.echo("Install with: `claude plugin marketplace add stevengonsalvez/plugly-memory` then `claude plugin install plugly-memory@plugly-memory`", err=True)
        raise click.Abort()

    rc = subprocess.call([helper, '--explain', explain_row])
    raise click.exceptions.Exit(rc)


def _claude_settings_envs() -> list[dict[str, str]]:
    """The `env` block of each Claude settings file, one dict per file (never merged: a later file
    that sets the same variable must not hide an earlier file's value)."""
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
    files = [config / "settings.json", Path.cwd() / ".claude" / "settings.json",
             Path.cwd() / ".claude" / "settings.local.json"]
    out: list[dict[str, str]] = []
    for f in files:
        try:
            env = json.loads(f.read_text(encoding="utf-8")).get("env", {})
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(env, dict):
            out.append({str(k): str(v) for k, v in env.items()})
    return out


def _live_documents_dirs() -> list[Path]:
    """Every documents/ folder a live KB uses: the default, the env, and what the hooks see.

    The hooks read REFLECT_LEARNINGS_DIR (or its PLUGLY_MEMORY_ name) from Claude settings,
    which a CLI shell may not have, so the process env and every settings file are read, each on its own.
    """
    sources = [dict(os.environ), *_claude_settings_envs()]
    dirs = [DEFAULT_REPO_PATH / DOCUMENTS_DIR, get_repo_path() / DOCUMENTS_DIR]
    for env in sources:
        for name in ("REFLECT_LEARNINGS_DIR", "PLUGLY_MEMORY_LEARNINGS_DIR"):
            if env.get(name):
                dirs.append(Path(env[name]).expanduser())
        if env.get("GLOBAL_LEARNINGS_PATH"):
            dirs.append(Path(env["GLOBAL_LEARNINGS_PATH"]).expanduser() / DOCUMENTS_DIR)
    return dirs


def _is_real_kb(kb: Path) -> bool:
    """True when `kb`'s documents/ is the same directory (samefile: symlinks, case) as a live one."""
    docs = kb.expanduser() / DOCUMENTS_DIR
    for live in _live_documents_dirs():
        try:
            if os.path.samefile(docs, live):
                return True
        except OSError:
            continue  # one of them does not exist: not the same directory
    return False


def _check_report_path(report: Path, kb: Path) -> Path:
    """Refuse a report path in a notes folder or one that already exists (a symlink included)."""
    target = Path(os.path.abspath(report.expanduser()))
    folders = [kb.expanduser() / DOCUMENTS_DIR, *_live_documents_dirs()]
    for folder in folders:
        try:
            inside = folder.resolve() in (target.parent.resolve(), *target.parent.resolve().parents)
        except OSError:
            continue
        if inside:
            click.echo(f"refusing to write the report inside a notes folder ({folder}).", err=True)
            raise click.exceptions.Exit(2)
    if os.path.lexists(target):
        click.echo(f"cannot create the report {target}: it must not exist yet", err=True)
        raise click.exceptions.Exit(2)
    return target


def _create_report(target: Path) -> int:
    """Create the report exclusively (never over a file or a symlink), after the run holds its lock."""
    try:
        return os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        click.echo(f"cannot create the report {target}: {exc.strerror} (it must not exist yet)", err=True)
        raise click.exceptions.Exit(2) from exc


@cli.command("migrate-ids")
@click.option("--kb", "kb", required=True, type=click.Path(file_okay=False, path_type=Path),
              help="KB home: the directory that holds documents/")
@click.option("--apply/--dry-run", "apply_", default=False,
              help="Write the changes (default: dry run, writes nothing)")
@click.option("--i-have-a-backup", "backed_up", is_flag=True,
              help="Required to run on the live KB (~/.learnings, $GLOBAL_LEARNINGS_PATH, or the hooks' folder)")
@click.option("--review-list", "review_list", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Also write the review list WITH titles and file names to this NEW file (mode 600)")
def migrate_ids(kb: Path, apply_: bool, backed_up: bool, review_list: Optional[Path]):
    """One-time migration to stable note ids (uid).

    Close any editor that has notes open and take a backup (reflect export) first: a note saved
    between the last read and the replace is left as it is, but a bad run cannot be undone.

    Adds a uid line to every note that has none and changes nothing else: no note is
    folded, retired, renamed or deleted. Exact duplicates (same frontmatter id and same
    body after trimming), notes sharing an id with another body, and notes sharing a
    title are only listed for you to decide. Dry run unless --apply. Reindex after
    applying: note text changed.

    Examples:
        reflect migrate-ids --kb ./copy-of-kb
        reflect migrate-ids --kb ./copy-of-kb --apply --review-list ./report.txt
    """
    from reflect_kb import note_id_migration

    if _is_real_kb(kb) and not backed_up:
        click.echo(
            f"refusing to run on the live KB ({kb}). Run it on a copy, or take a backup "
            "(reflect export) and pass --i-have-a-backup.", err=True)
        raise click.exceptions.Exit(2)
    docs = kb / DOCUMENTS_DIR
    if not docs.is_dir():
        click.echo(f"no {DOCUMENTS_DIR}/ under {kb}", err=True)
        raise click.exceptions.Exit(2)
    report_path = _check_report_path(review_list, kb) if review_list is not None else None

    report_fd: list[int] = []
    try:
        report = note_id_migration.migrate(
            docs, apply=apply_,
            before_first_write=(lambda: report_fd.append(_create_report(report_path))) if report_path else None)
    except note_id_migration.MigrationBusy as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(2) from exc
    click.echo(f"mode: {'apply' if apply_ else 'dry-run'}")
    click.echo(f"files before: {report.files_before}")
    click.echo(f"files after: {report.files_after}")
    click.echo(f"notes given a uid: {report.uids_assigned}")
    click.echo(f"groups for the owner to review: {len(report.review)}")
    click.echo(f"notes without frontmatter (left as is): {report.notes_without_frontmatter}")
    click.echo(f"files that cannot be read (left as is): {report.unreadable_files}")
    click.echo(f"symlinked notes (left as is): {report.symlinks}")
    click.echo(f"skipped (frontmatter not safe to edit, or changed during the run): {len(report.skipped)}")
    click.echo("nothing is folded or retired: duplicates are only listed")
    click.echo("review list (nothing changed, each as uid8/title-hash8):")
    for line in report.anonymous_review_lines():
        click.echo(f"  {line}")
    if report_fd:
        with os.fdopen(report_fd[0], "w", encoding="utf-8") as fh:
            fh.write("\n".join(report.detailed_lines()) + "\n")
    if apply_ and report.uids_assigned:
        click.echo("note text changed: run 'reflect reindex --force' to refresh the index")


@click.group("errors")
def errors_group():
    """Triage the reflect error sink (~/.reflect/errors.json).

    Exposed on the installed `reflect` binary so callers (statusline badge,
    drain hook, errors-ack skill) get a fast hot-path instead of bare
    `python3 -m reflect_kb.errors`, which only works when reflect_kb is
    importable by *system* python3 (it usually isn't — it lives in the uv
    tool venv). The legacy `python -m reflect_kb.errors` entrypoint keeps
    working for back-compat.
    """


@errors_group.command("count")
def errors_count():
    """Print the number of un-acked errors (drives the statusline badge)."""
    click.echo(_err.count_unacked())


@errors_group.command("ack")
@click.argument("ids", nargs=-1)
def errors_ack(ids):
    """Acknowledge errors by id (all un-acked if none given); prints the count acked."""
    click.echo(_err.ack(list(ids) or None))


@errors_group.command("append")
@click.option("--severity", default="error", type=click.Choice(["error", "warn", "info"]))
@click.option("--source", required=True)
@click.option("--kind", required=True)
@click.option("--message", required=True)
@click.option("--context", default="{}", help="JSON object string")
def errors_append(severity, source, kind, message, context):
    """Append an error record; prints the (deduped) error id."""
    try:
        ctx = json.loads(context)
    except Exception:
        ctx = {}
    click.echo(_err.append(severity, source, kind, message, ctx))


# Register subcommand groups. Import here (after `cli` exists) to keep
# circular-import risk at zero.
from reflect_kb.cli.metrics_cli import metrics_group as _metrics_group  # noqa: E402
from reflect_kb.cli.issues_cli import issues_group as _issues_group  # noqa: E402
from reflect_kb.cli.serve_cli import serve_command as _serve_command  # noqa: E402
from reflect_kb.cli.fleet_cli import fleet_group as _fleet_group  # noqa: E402
from reflect_kb.cli.sync_cli import sync_group as _sync_group  # noqa: E402
from reflect_kb.cli.daemon_cli import daemon_group as _daemon_group  # noqa: E402

cli.add_command(_metrics_group)
cli.add_command(errors_group)
cli.add_command(_issues_group)
cli.add_command(_serve_command)
cli.add_command(_fleet_group)
cli.add_command(_sync_group)
cli.add_command(_daemon_group)


if __name__ == "__main__":
    cli()
