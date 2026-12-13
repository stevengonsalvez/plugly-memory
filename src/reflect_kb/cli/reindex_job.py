"""Resumable, bounded-memory GraphRAG reindex that never wipes the live index.

The live cache (``<cache>``) is only ever replaced by a *complete* staged
build, so a killed, OOM'd or timed-out run leaves recall working:

    docs ──batch──▶ <cache>.build/ ──(complete)──▶ swap ──▶ <cache>/
                       │  progress.json            ▲
                       └─ killed? next run resumes ┘

* Memory: documents stream through in batches of ``batch_size``; one batch is
  in memory at a time, and each batch is committed to the staged cache by
  nano-graphrag before the next starts.
* Resume: ``full_docs`` is NOT proof of a commit. nano-graphrag saves it FIRST
  in ``_insert_done`` (then chunks, vdb, graph), so a SIGKILL in between leaves
  docs in ``full_docs`` with no vectors or graph, and its own insert skips any
  doc already in ``full_docs``. A doc counts as done only when it is in the
  progress file's ``committed`` key set, which is written atomically after
  ``insert_documents_batch`` returns. A stage holding ``full_docs`` keys
  outside that set is torn and is discarded (the run restarts from live); a
  stage that no longer parses (killed mid-write) is discarded the same way.
* Disk: a stage is a full copy of the live cache, so an incremental run needs
  about twice the cache size on disk until it publishes.
* Incremental: the stage is seeded from the live cache and only docs whose
  content hash is not indexed are inserted. A run with nothing new touches
  nothing and never loads the embedding model.
* Stop: SIGTERM/SIGINT or ``max_seconds`` finish the current batch, then stop
  (exit-code 75 upstream); a second SIGTERM/SIGINT kills at once. An
  incremental stop publishes the committed prefix (the stage is a superset of
  live); a forced rebuild keeps its stage to resume.
"""

from __future__ import annotations

import json
import shutil
import signal
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from reflect_kb import _filelock

PROGRESS_FILE = "reindex_progress.json"
DEFAULT_BATCH_SIZE = 50


class ReindexBusy(Exception):
    """Another reindex holds the lock for this cache."""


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


def _swap_in(live: Path, stage: Path) -> None:
    """Replace ``live`` with ``stage``; keeps the old index until the new one is in."""
    prev = _prev_dir(live)
    if prev.exists():
        shutil.rmtree(prev)
    if live.exists():
        live.rename(prev)
    stage.rename(live)
    shutil.rmtree(prev, ignore_errors=True)


def recover_interrupted_swap(live: Path) -> None:
    """A crash between the two renames of ``_swap_in`` leaves only ``.prev``."""
    prev = _prev_dir(live)
    if not live.exists() and prev.exists():
        prev.rename(live)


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
) -> ReindexResult:
    """Index ``docs`` into ``live`` via a staged build. See module docstring.

    ``make_engine(dir)`` returns an engine with ``insert_documents_batch``;
    ``indexed_keys(dir)`` / ``doc_key(text)`` say which docs a cache holds.
    ``prepare(doc)`` returns ``(text, entities)`` for one document.
    Raises ``ReindexBusy`` when another reindex holds the cache.
    """
    with reindex_lock(live) as locked_live:
        return _run_locked(
            locked_live, docs, text_of, prepare, make_engine, indexed_keys, doc_key,
            force, max(1, int(batch_size)), max_seconds, log,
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
                force, batch_size, max_seconds, log) -> ReindexResult:
    stage = _stage_dir(live)
    recover_interrupted_swap(live)
    result = ReindexResult()
    engine = None  # lazily built: a run with nothing new never loads the model

    # Base to continue from: an intact interrupted stage, else live (or nothing).
    progress = (_read_progress(stage) if stage.is_dir() else None) or {}
    committed = progress.get("committed")
    resuming = (
        isinstance(committed, list)
        and cache_is_valid(stage)
        and (not force or progress.get("mode") == "force")
        # torn: a batch reached full_docs but never finished (see module doc)
        and not (indexed_keys(stage) - set(committed))
    )
    if stage.is_dir() and not resuming:
        shutil.rmtree(stage)
    mode = progress.get("mode", "incremental") if resuming else ("force" if force else "incremental")
    base: Path | None = stage if resuming else (None if force else live)
    indexed = set(indexed_keys(base)) if base is not None and cache_is_valid(base) else set()
    if resuming:
        indexed &= set(committed)
        seed = indexed_keys(live) if mode == "incremental" else set()
        result.resumed = len(indexed - seed)
        log(f"resuming interrupted build: {result.resumed} docs already committed")

    stop = threading.Event()
    started = time.monotonic()
    limit_heap_growth()

    def stop_reason() -> str | None:
        if stop.is_set():
            return "signal"
        if max_seconds is not None and time.monotonic() - started >= max_seconds:
            return "time budget"
        return None

    failed = False
    try:
        with _stop_on_signal(stop):
            for chunk in batched(docs, batch_size):
                result.total += len(chunk)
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
                        if not force and not resuming and live.is_dir() and cache_is_valid(live):
                            shutil.copytree(live, stage)
                        else:
                            stage.mkdir(parents=True)
                    engine = make_engine(stage)
                engine.insert_documents_batch([prepare(d) for d in fresh])
                indexed.update(doc_key(text_of(d)) for d in fresh)
                result.indexed += len(fresh)
                trim_heap()
                _write_progress(stage, mode=mode, committed=sorted(indexed), updated=time.time())
                log(f"committed {result.indexed} new docs ({result.skipped} already indexed)")
    except BaseException:
        failed = True
        raise
    finally:
        if failed:
            # nano-graphrag persists half-applied state from its own `finally`;
            # live is untouched, so drop the stage and retry from clean.
            shutil.rmtree(stage, ignore_errors=True)
        elif stage.is_dir():
            if not cache_is_valid(stage):
                shutil.rmtree(stage, ignore_errors=True)
            elif result.complete or mode == "incremental":
                (stage / PROGRESS_FILE).unlink(missing_ok=True)
                _swap_in(live, stage)
                result.published = True
    return result
