"""Index the notes that arrive from other machines (slice 3b, part 2b).

A note another machine shared lives only in the outbox: it is never written into the local KB. To be
recalled it is indexed from the outbox, with two extra frontmatter keys put in the indexed text only:
source_host (the machine whose commit wrote it, read from the git history, never from the note) and
shared_copy: true. Recall shows such a note as quoted data from that machine.

What is indexed: notes in this machine's host branch that this machine did not share itself, that are not
held back, and that are not retired or superseded. A path held back here is not in the host branch, so it
cannot be indexed here; it is also checked against the held-back list. When something leaves that set (the
other machine edited it, removed it, retired it, or this machine now holds it back), the index is rebuilt
through the staged job of reindex_job (its time budget, signal stop and atomic swap), because nano-graphrag
cannot delete one document. Only additions run incrementally.
"""

from __future__ import annotations

import itertools
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from reflect_kb import okf, outbound, outbox, outbox_sync, outbox_trust
from reflect_kb.cli import reindex_job
from reflect_kb.outbox import OutboxError, git

TRACKED = "incoming-indexed.json"
_OURS = re.compile(r"""(?i)^\s*["']?(source_host|shared_copy)["']?\s*:""")


@dataclass
class Kit:
    """The engine pieces; tests pass a fake, the real ones need the graph extra."""

    make_engine: Callable[[Path], Any]
    indexed_keys: Callable[[Path], set]
    doc_key: Callable[[str], str]
    prepare_local: Callable[[dict], tuple[str, str | None]]
    required_files: tuple[str, ...] = ("kv_store_full_docs.json", "vdb_chunks.json")
    clear: Callable[[Path], None] = field(default=lambda live: None)


@dataclass
class IndexResult:
    indexed: int = 0
    rebuilt: bool = False
    complete: bool = True
    total: int = 0
    stop_reason: str | None = None


def real_kit() -> Kit:
    from reflect_kb.cli import learnings_cli
    from reflect_kb.cli.graph_engine import LearningsGraphEngine

    def make_engine(cache_dir: Path):
        engine = LearningsGraphEngine(cache_dir)
        engine.use_daemon = learnings_cli.sys.platform != "darwin"
        return engine

    return Kit(make_engine, LearningsGraphEngine.indexed_doc_keys, LearningsGraphEngine.doc_key,
               learnings_cli._prepare_for_index, tuple(learnings_cli.NANO_GRAPHRAG_STORES),
               lambda live: LearningsGraphEngine(live).clear_cache())


def _source_host(repo: Path, rel: str) -> str:
    """The machine whose commit last wrote this path (merge commits do not count), named by the key that signed
    that commit, or "unknown". The author field is never read: any machine can write anything there."""
    return outbox_trust.source_host(repo, rel)


def _committed_text(repo: Path, rel: str) -> str | None:
    """The text of a note as committed in HEAD, within the gate's size cap: never a file a merge is writing."""
    size = git(repo, "cat-file", "-s", f"HEAD:{rel}", check=False).stdout.strip()
    if not size.isdigit() or int(size) > outbound.MAX_NOTE_BYTES:
        return None
    done = git(repo, "cat-file", "blob", f"HEAD:{rel}", check=False)
    return done.stdout if done.returncode == 0 else None


def label(text: str, host: str) -> str | None:
    """text with source_host and shared_copy set by us (any the sender wrote are dropped); None if not a note."""
    lines = text.split("\n")
    end = okf._closing_delimiter(lines)
    if end is None:
        return None
    head = [line for line in lines[1:end] if not _OURS.match(line)]
    labelled = "\n".join([lines[0], *head, f"source_host: {host}", "shared_copy: true", *lines[end:]])
    # The label is checked, not assumed: the text is read back and must be plain YAML (no repeated or escaped key
    # that another reader could resolve differently) with our two keys at our values.
    block = "\n".join([*head, f"source_host: {host}", "shared_copy: true"])
    if outbound._yaml_shape_reason(block):
        return None
    try:
        fm, _ = okf.parse_note(labelled)
    except ValueError:
        return None
    if fm.get("source_host") != host or fm.get("shared_copy") is not True:
        return None
    return labelled


def incoming_docs(repo: Path, kb: Path) -> list[dict]:
    """The notes to index that came from other machines. Raises OutboxError when the held-back list is unreadable."""
    synced = outbox._read_json(outbox.sync_dir() / "synced.json", {})
    held, damaged = outbox_sync.held_list()
    if damaged:
        raise OutboxError("the held-back list is unreadable: nothing from other machines is indexed")
    docs: list[dict] = []
    rels = sorted(outbox._head_notes(repo))
    sources = outbox_trust.source_hosts(repo, rels)            # one walk of the history; named by the signing key
    for rel in rels:
        if rel in synced or rel in held or outbound.classify(rel) != "note":
            continue
        text = _committed_text(repo, rel)
        if text is None:
            continue
        try:
            fm, _body = okf.parse_note(text)
        except ValueError:
            continue
        if okf.is_tombstone(fm.get("status"), fm.get("superseded_by")):
            continue
        host = sources.get(rel, "unknown")
        labelled = label(text, host)
        if labelled is None:
            continue
        docs.append({"title": str(fm.get("title", rel)), "_path": str(repo / rel), "_full_content": labelled,
                     "_source_host": host, "_rel": rel})
    return docs


def _prepare_incoming(doc: dict) -> tuple[str, str | None]:
    """(text, entities) from the shared sidecar if there is one; nothing is written into the outbox."""
    path = Path(doc["_path"])
    side = path.with_name(path.stem + outbound.SIDECAR_SUFFIX)
    try:
        from reflect_kb.cli.entity_store import DocumentEntities

        return doc["_full_content"], DocumentEntities.from_yaml_file(side).to_graphrag_format()
    except Exception:  # noqa: BLE001  (no sidecar, or an unreadable one: index without entities)
        return doc["_full_content"], None


def update_index(
    kb: Path, kit: Kit | None = None, *, local_docs: Iterable[dict] | None = None, force: bool = False,
    batch_size: int | None = None, max_seconds: float | None = None, log: Callable[[str], None] = lambda m: None,
) -> IndexResult | None:
    """Bring the index in line with the local KB plus the notes that came from other machines. None without an outbox."""
    repo = outbox.outbox_repo()
    if repo is None:
        return None
    kb = Path(kb)
    if outbox._real(kb) != outbox.bound_kb():
        raise OutboxError("this machine's outbox is bound to another KB")
    kit = kit or real_kit()
    incoming = incoming_docs(repo, kb)
    expected = {kit.doc_key(d["_full_content"]): d["_rel"] for d in incoming}
    path = outbox.sync_dir() / TRACKED
    live = kb / "nano_graphrag_cache"
    tracked = outbox._read_json(path, None)
    if not isinstance(tracked, dict):                          # lost or unreadable: an index that may hold stale notes
        tracked = {}
        lost = bool(kit.indexed_keys(live))
    else:
        lost = False
    leaving = lost or bool(set(tracked) - set(expected))       # something this machine indexed is gone from its view
    source_errors: list[str] = []
    if local_docs is None:
        from reflect_kb.cli import learnings_cli

        local_docs = learnings_cli.iter_documents(errors=source_errors)
    it = iter(local_docs)
    first = next(it, None)
    if first is None and not incoming:
        if leaving or force:
            kit.clear(live)                                    # nothing is left to index: the index must be empty too
        outbox._write_state(path, json.dumps({}))
        return IndexResult(rebuilt=leaving, total=0)
    docs = itertools.chain([] if first is None else [first], it, incoming)
    # written BEFORE the run: whatever a stopped run indexed is on the list, so a later removal is still seen
    outbox._write_state(path, json.dumps({**tracked, **expected}, sort_keys=True))
    result = reindex_job.run_reindex(
        live, docs, required_files=kit.required_files, source_errors=source_errors,
        text_of=lambda d: d["_full_content"],
        prepare=lambda d: _prepare_incoming(d) if d.get("_source_host") else kit.prepare_local(d),
        make_engine=kit.make_engine, indexed_keys=kit.indexed_keys, doc_key=kit.doc_key,
        force=force or leaving, batch_size=batch_size or reindex_job.DEFAULT_BATCH_SIZE,
        max_seconds=max_seconds, log=log)
    if result.complete:
        outbox._write_state(path, json.dumps(expected, sort_keys=True))
    return IndexResult(indexed=result.indexed, rebuilt=force or leaving, complete=result.complete,
                       total=result.total, stop_reason=result.stop_reason)
