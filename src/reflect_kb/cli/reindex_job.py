"""Resumable GraphRAG reindex that never wipes the live index.

The live cache (``<cache>``) is only ever replaced by a *validated* staged
build, so a killed, OOM'd or timed-out run leaves recall working:

    docs ──batch──▶ <cache>.build/ ──(validated)──▶ swap ──▶ <cache>/
                       │  progress.json                 ▲
                       └─ killed? next run resumes ─────┘

* Memory: documents stream through in batches of ``batch_size``; one batch of
  documents (and its embeddings) is in memory at a time. The index itself is
  not bounded by that: nano-graphrag loads each JSON store whole, and the
  commit record below holds one key per indexed document, so memory still
  grows slowly with the size of the KB.
* Commit record: ``full_docs`` is NOT proof of a commit. nano-graphrag saves it
  FIRST in ``_insert_done`` (then chunks, vdb, graph), so a SIGKILL in between
  leaves docs in ``full_docs`` with no vectors or graph, and its own insert
  skips any doc already in ``full_docs``. A doc counts as done only when the
  cache's ``progress.json`` lists it. ``insert_documents_batch`` returns, then
  the key set is written atomically; ``reflect add`` does the same for live.
  A cache holding ``full_docs`` keys outside its record is torn.
* Resume: a stage resumes only if it is not torn, parses, and (incremental) was
  cut from the live generation that is still live. Otherwise it is discarded and
  the run restarts. A live cache that is torn, or has docs but no record (older
  version), is not extended: it is rebuilt once, like ``--force``.
* Publish: before a stage replaces live it must parse, contain the required
  stores and agree with its record, and a forced rebuild must not have skipped
  an unreadable source document. Failing that raises ``ReindexError`` and leaves
  live untouched. The swap renames live to ``.prev`` first and rolls back if the
  second rename fails; a crash between them is undone by
  ``recover_interrupted_swap`` (also run by ``add``).
* Disk: a stage is a full copy of the live cache, so an incremental run needs
  about twice the cache size on disk until it publishes.
* Incremental: the stage is seeded from the live cache and only docs whose
  content hash is not indexed are inserted. A run with nothing new touches
  nothing and never loads the embedding model.
* Stop: SIGTERM/SIGINT or ``max_seconds`` finish the current batch, then stop
  (exit-code 75 upstream); a second SIGTERM/SIGINT kills at once. A batch is not
  started if the slowest batch so far would overrun ``max_seconds``. An
  incremental stop publishes the committed prefix (the stage is a superset of
  live); a forced rebuild keeps its stage to resume.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import signal
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from reflect_kb import _filelock

PROGRESS_FILE = "reindex_progress.json"
DEFAULT_BATCH_SIZE = 50


class ReindexBusy(Exception):
    """Another reindex holds the lock for this cache."""


class ReindexError(Exception):
    """The staged build was rejected before publishing; the live index is untouched."""


@dataclass
class ReindexResult:
    total: int = 0          # documents seen
    indexed: int = 0        # inserted by this run
    skipped: int = 0        # already indexed
    resumed: int = 0        # docs a previous, interrupted run had committed
    complete: bool = True   # every doc is indexed
    published: bool = False  # live cache was replaced by the stage
    stop_reason: str | None = None  # "signal" | "time budget" | None


def _stage_dir(live: Path) -> Path:
    return live.with_name(live.name + ".build")


def _prev_dir(live: Path) -> Path:
    return live.with_name(live.name + ".prev")


def cache_is_valid(path: Path) -> bool:
    """True when every JSON/GraphML file in ``path`` is complete (missing dir: True).

    nano-graphrag rewrites these files in place, so a kill mid-write leaves a
    truncated one; GraphML is checked for its closing tag.
    """
    if not path.is_dir():
        return True
    try:
        for f in path.iterdir():
            if f.suffix == ".json":
                json.loads(f.read_text(encoding="utf-8"))
            elif f.suffix == ".graphml" and "</graphml>" not in f.read_text(encoding="utf-8")[-64:]:
                return False
    except (OSError, ValueError):
        return False
    return True


def _read_progress(stage: Path) -> dict | None:
    try:
        return json.loads((stage / PROGRESS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_progress(stage: Path, **fields) -> None:
    tmp = stage / (PROGRESS_FILE + ".tmp")
    tmp.write_text(json.dumps(fields), encoding="utf-8")
    tmp.replace(stage / PROGRESS_FILE)


def _digest(keys) -> str:
    return hashlib.sha256("\n".join(sorted(keys)).encode()).hexdigest()


def trusted_keys(cache: Path, indexed_keys: Callable[[Path], set],
                 required_files: Sequence[str] = ()) -> set | None:
    """Keys proven fully committed in ``cache``, or ``None`` when it cannot be trusted.

    ``full_docs`` alone is not proof (nano-graphrag writes it first), so the
    commit record (``PROGRESS_FILE``) must list exactly the ``full_docs`` keys.
    ``None`` for a cache that does not parse, holds docs but lacks a store in
    ``required_files``, has no record while holding docs (older version, or an
    interrupted ``add``), or whose record and ``full_docs`` differ in either
    direction (a batch that died mid-write, or a stale record). A missing or
    empty cache is trusted as empty.
    """
    if not cache.is_dir():
        return set()
    if not cache_is_valid(cache):
        return None
    have = set(indexed_keys(cache))
    if have and any(not (cache / n).is_file() for n in required_files):
        return None
    rec = _read_progress(cache)
    committed = rec.get("committed") if rec else None
    if isinstance(committed, list):
        return have if have == set(committed) else None
    return None if have else set()


def record_commit(live: Path, key: str, indexed_keys: Callable[[Path], set]) -> None:
    """Add ``key`` to ``live``'s commit record after a successful single insert.

    Call with the reindex lock held. A cache that already holds docs but has no
    record (older version) is left alone: the next reindex rebuilds it once.
    """
    rec = _read_progress(live)
    committed = rec.get("committed") if rec else None
    if isinstance(committed, list):
        if key not in committed:
            _write_progress(live, **{**rec, "committed": sorted({*committed, key}), "updated": time.time()})
    elif not (set(indexed_keys(live)) - {key}):
        _write_progress(live, mode="incremental", committed=[key], updated=time.time())


def _stage_problem(stage: Path, indexed: set, indexed_keys: Callable[[Path], set],
                   required_files: Sequence[str]) -> str | None:
    """Why ``stage`` must not replace the live index, or ``None`` when it may."""
    if not cache_is_valid(stage):
        return "the staged index is truncated or unreadable"
    if indexed:
        missing = [n for n in required_files if not (stage / n).is_file()]
        if missing:
            return f"the staged index is missing {', '.join(missing)}"
        if set(indexed_keys(stage)) != indexed:
            return "the staged documents do not match the committed keys"
    return None


def _swap_in(live: Path, stage: Path) -> None:
    """Replace ``live`` with ``stage``; keeps the old index until the new one is in."""
    prev = _prev_dir(live)
    if prev.exists():
        shutil.rmtree(prev)
    if live.exists():
        live.rename(prev)
    try:
        stage.rename(live)
    except BaseException:
        # Something may have recreated an empty live between the renames (and
        # Windows then refuses the rename onto it): clear only a verified-empty
        # dir, never one that holds data, and put the old index back.
        if prev.exists():
            if live.is_dir() and not any(live.iterdir()):
                live.rmdir()
            if not live.exists():
                prev.rename(live)
        raise
    shutil.rmtree(prev, ignore_errors=True)


def recover_interrupted_swap(live: Path, indexed_keys: Callable[[Path], set]) -> None:
    """Undo a crash between the two renames of ``_swap_in``; never delete data it cannot vouch for.

    * no live dir: the old index is in ``.prev``, restore it.
    * live is an empty dir (something recreated it): replace it with ``.prev``.
    * live carries the ``published`` mark and validates: it is the new index
      and ``.prev`` is leftover, drop ``.prev``.
    * anything else (live holds data of unknown origin) is ambiguous: keep both
      and raise ``ReindexError`` so a person decides.
    """
    prev = _prev_dir(live)
    if not prev.exists():
        return
    if not live.exists():
        prev.rename(live)
        return
    if live.is_dir() and not any(live.iterdir()):
        live.rmdir()
        prev.rename(live)
        return
    rec = _read_progress(live)
    if rec and rec.get("published") and trusted_keys(live, indexed_keys) is not None:
        shutil.rmtree(prev, ignore_errors=True)
        return
    raise ReindexError(
        f"both {live.name} and {prev.name} hold data and {live.name} is not a verified published "
        f"index; neither was touched, move one aside (keep the one with more documents) and rerun"
    )


@contextmanager
def _stop_on_signal(flag: threading.Event) -> Iterator[None]:
    """First SIGTERM/SIGINT sets ``flag`` (finish the batch) instead of killing mid-write.

    The handler then puts the default back, so a second signal terminates the
    process at once: a hung batch must not make the run unkillable.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def first(signum, _frame):
        flag.set()
        signal.signal(signum, signal.SIG_DFL if signum == signal.SIGTERM else signal.default_int_handler)

    saved = {s: signal.signal(s, first) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for s, handler in saved.items():
            signal.signal(s, handler)


def _glibc():
    """libc handle when it is glibc (Linux), else None; never raises."""
    try:
        import ctypes
        import ctypes.util

        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
        return libc if hasattr(libc, "malloc_trim") else None
    except (OSError, ImportError):
        return None


def limit_heap_growth() -> None:
    """Cap glibc malloc arenas at 2 before torch spawns its worker threads.

    Each encode thread otherwise gets its own arena and freed activation
    memory stays pinned there: RSS grew ~2 MB per document indexed (measured,
    250 docs: 2.3 GiB peak vs 1.8 GiB flat with 2 arenas). No-op off glibc.
    """
    libc = _glibc()
    if libc is not None:
        libc.mallopt(-8, 2)  # M_ARENA_MAX


def trim_heap() -> None:
    """Return freed heap pages to the OS between batches (glibc only)."""
    libc = _glibc()
    if libc is not None:
        libc.malloc_trim(0)


def batched(items: Iterable, size: int) -> Iterator[list]:
    it = iter(items)
    while chunk := list(islice(it, size)):
        yield chunk


def run_reindex(
    live: Path,
    docs: Iterable[dict],
    *,
    text_of: Callable[[dict], str],
    prepare: Callable[[dict], tuple[str, str | None]],
    make_engine: Callable[[Path], object],
    indexed_keys: Callable[[Path], set],
    doc_key: Callable[[str], str],
    force: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_seconds: float | None = None,
    log: Callable[[str], None] = lambda _msg: None,
    required_files: Sequence[str] = (),
    source_errors: Sequence | None = None,
) -> ReindexResult:
    """Index ``docs`` into ``live`` via a staged build. See module docstring.

    ``make_engine(dir)`` returns an engine with ``insert_documents_batch``;
    ``indexed_keys(dir)`` / ``doc_key(text)`` say which docs a cache holds.
    ``prepare(doc)`` returns ``(text, entities)`` for one document.
    ``required_files`` must exist in a stage before it may replace live.
    ``source_errors`` is a list the ``docs`` iterator appends to when it skips
    an unreadable document; a rebuild that would drop one is rejected.
    Raises ``ReindexBusy`` when another reindex holds the cache and
    ``ReindexError`` when the stage is rejected (live is left as it was).
    """
    with reindex_lock(live) as locked_live:
        return _run_locked(
            locked_live, docs, text_of, prepare, make_engine, indexed_keys, doc_key,
            force, max(1, int(batch_size)), max_seconds, log, required_files, source_errors,
        )


@contextmanager
def reindex_lock(live: Path, wait: float = 0.0) -> Iterator[Path]:
    """Hold the exclusive reindex lock for ``live``; ``ReindexBusy`` after ``wait`` seconds.

    Anything that writes the live cache (a reindex's final swap, ``reflect add``)
    must hold this, or one of them silently overwrites the other's work.
    """
    live = Path(live)
    live.parent.mkdir(parents=True, exist_ok=True)
    deadline = None
    with open(live.with_name(live.name + ".reindex.lock"), "a+") as handle:
        while True:
            try:
                _filelock.lock(handle, blocking=False)
                break
            except (BlockingIOError, OSError):
                now = time.monotonic()
                deadline = now + wait if deadline is None else deadline
                if now >= deadline:
                    raise ReindexBusy(str(live)) from None
                time.sleep(0.1)
        try:
            yield live
        finally:
            _filelock.unlock(handle)


def _run_locked(live, docs, text_of, prepare, make_engine, indexed_keys, doc_key,
                force, batch_size, max_seconds, log, required_files, source_errors) -> ReindexResult:
    stage = _stage_dir(live)
    recover_interrupted_swap(live, indexed_keys)
    result = ReindexResult()
    engine = None  # lazily built: a run with nothing new never loads the model

    # live is only a base to extend when its commit record vouches for it.
    live_trust = trusted_keys(live, indexed_keys, required_files)
    rebuild = force or live_trust is None
    if live_trust is None and not force:
        log("live index has no usable commit record (older version, or an interrupted add): rebuilding it once")

    # Base to continue from: an intact interrupted stage, else live (or nothing).
    progress = (_read_progress(stage) if stage.is_dir() else None) or {}
    stage_trust = trusted_keys(stage, indexed_keys, required_files) if progress else None
    resuming = (
        isinstance(progress.get("committed"), list)
        and stage_trust is not None
        and (
            progress.get("mode") == "force"
            # an incremental stage is only valid on the live generation it was cut from
            or (not rebuild and progress.get("base") == _digest(live_trust))
        )
    )
    if stage.is_dir() and not resuming:
        shutil.rmtree(stage)
    mode = progress["mode"] if resuming else ("force" if rebuild else "incremental")
    indexed = set(stage_trust) if resuming else (set() if rebuild else set(live_trust))
    base_digest = progress.get("base") if resuming else (_digest(live_trust) if mode == "incremental" else None)
    if resuming:
        seed = (live_trust or set()) if mode == "incremental" else set()
        result.resumed = len(indexed - seed)
        log(f"resuming interrupted build: {result.resumed} docs already committed")

    def checkpoint() -> None:
        _write_progress(stage, mode=mode, committed=sorted(indexed), base=base_digest, updated=time.time())

    stop = threading.Event()
    started = time.monotonic()
    seen_keys: set = set()  # every source doc this run saw (stale-force-stage check)
    last_batch = 0.0  # slowest batch so far: do not start one that cannot finish in budget
    limit_heap_growth()

    def stop_reason() -> str | None:
        if stop.is_set():
            return "signal"
        if max_seconds is not None and time.monotonic() - started + last_batch >= max_seconds:
            return "time budget"
        return None

    try:
        with _stop_on_signal(stop):
            for chunk in batched(docs, batch_size):
                result.total += len(chunk)
                if mode == "force":
                    seen_keys.update(doc_key(text_of(d)) for d in chunk)
                fresh = [d for d in chunk if doc_key(text_of(d)) not in indexed]
                result.skipped += len(chunk) - len(fresh)
                if not fresh:
                    continue
                result.stop_reason = stop_reason()
                if result.stop_reason:
                    result.complete = False
                    break
                if engine is None:
                    if not stage.is_dir():
                        if mode == "incremental" and live_trust:
                            shutil.copytree(live, stage)
                        else:
                            stage.mkdir(parents=True)
                        checkpoint()
                    engine = make_engine(stage)
                began = time.monotonic()
                engine.insert_documents_batch([prepare(d) for d in fresh])
                last_batch = max(last_batch, time.monotonic() - began)
                indexed.update(doc_key(text_of(d)) for d in fresh)
                result.indexed += len(fresh)
                trim_heap()
                checkpoint()
                log(f"committed {result.indexed} new docs ({result.skipped} already indexed)")
    except BaseException:
        # nano-graphrag persists half-applied state from its own `finally`;
        # live is untouched, so drop the stage and retry from clean.
        shutil.rmtree(stage, ignore_errors=True)
        raise
    problem = None
    if mode == "force" and result.complete and source_errors:
        problem = (f"{len(source_errors)} documents could not be read ({source_errors[0]}) "
                   "and a rebuild would drop them from the index")
    elif stage.is_dir():
        problem = _stage_problem(stage, indexed, indexed_keys, required_files)
        if not problem and mode == "force" and result.complete and indexed - seen_keys:
            # resumed a force stage built from sources that have since changed
            problem = (f"{len(indexed - seen_keys)} documents in the resumed rebuild no longer exist "
                       "in the sources (deleted or edited since it started)")
    if problem:
        shutil.rmtree(stage, ignore_errors=True)
        raise ReindexError(f"{problem}; the live index was left as it was, rerun to rebuild")
    if stage.is_dir() and (result.complete or mode == "incremental"):
        # `published` marks the stage as a finished index for recover_interrupted_swap;
        # `base` stays so a stage that dies before the rename is still resumable
        _write_progress(stage, mode=mode, committed=sorted(indexed), base=base_digest,
                        published=True, updated=time.time())
        _swap_in(live, stage)
        result.published = True
    return result
