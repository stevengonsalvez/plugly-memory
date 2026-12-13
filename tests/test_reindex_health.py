# ABOUTME: Behavioural tests for `reflect reindex` health: bounded batches,
# ABOUTME: resume after a kill, no wipe on failure, CPU embedding on macOS.
"""`reflect reindex` must survive OOM kills, timeouts and macOS Metal aborts.

The job-level tests drive ``run_reindex`` with a fake engine that commits to
disk the way nano-graphrag does (``kv_store_full_docs.json`` after each
batch), so they run on the slim CI install. The real-engine tests need the
``[graph]`` extra and skip without it.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import types
from pathlib import Path
from typing import ClassVar

import pytest

from reflect_kb import _filelock
from reflect_kb import device as device_mod
from reflect_kb.cli import reindex_job
from reflect_kb.cli.reindex_job import ReindexBusy, run_reindex

# graph_engine's shim imports networkx at import time. On the slim CI install
# a stub (possibly already put there by test_embed_mmr) keeps it importable.
try:
    import networkx  # noqa: F401
except ImportError:  # pragma: no cover
    _nx_stub = types.ModuleType("networkx")
    _nx_stub.Graph = object
    sys.modules.setdefault("networkx", _nx_stub)

FULL_DOCS = "kv_store_full_docs.json"


# ── fakes ───────────────────────────────────────────────────────────────────

def key_of(text: str) -> str:
    return "doc-" + text.strip()


def indexed_keys(cache: Path) -> set:
    try:
        return set(json.loads((Path(cache) / FULL_DOCS).read_text()))
    except (OSError, ValueError):
        return set()


class FakeEngine:
    """Commits each batch to <cache>/kv_store_full_docs.json, like nano-graphrag."""

    batches: ClassVar[list[int]] = []          # size of every batch ever inserted
    seen: ClassVar[list[str]] = []             # every text ever inserted
    on_batch = None                  # hook(batch_no, cache_dir)

    def __init__(self, cache: Path):
        self.cache = Path(cache)
        self.cache.mkdir(parents=True, exist_ok=True)

    def insert_documents_batch(self, batch):
        FakeEngine.batches.append(len(batch))
        docs = {k: 1 for k in indexed_keys(self.cache)}
        for text, _entities in batch:
            FakeEngine.seen.append(text)
            docs[key_of(text)] = 1
        (self.cache / FULL_DOCS).write_text(json.dumps(docs))
        (self.cache / "vdb_chunks.json").write_text(json.dumps({"n": len(docs)}))
        if FakeEngine.on_batch:
            FakeEngine.on_batch(len(FakeEngine.batches), self.cache)


@pytest.fixture(autouse=True)
def _reset_fake():
    FakeEngine.batches, FakeEngine.seen, FakeEngine.on_batch = [], [], None


def make_docs(n: int, start: int = 0):
    return [{"text": f"note-{i:04d}"} for i in range(start, start + n)]


def reindex(live: Path, docs, **kw):
    made = []

    def factory(cache):
        made.append(cache)
        return FakeEngine(cache)

    result = run_reindex(
        live, docs,
        text_of=lambda d: d["text"],
        prepare=lambda d: (d["text"], None),
        make_engine=factory,
        indexed_keys=indexed_keys,
        doc_key=key_of,
        **kw,
    )
    result.engines_made = len(made)
    return result


def live_keys(live: Path) -> set:
    return indexed_keys(live)


# ── batching bounds work ────────────────────────────────────────────────────

def test_batch_size_bounds_documents_in_flight(tmp_path):
    live = tmp_path / "cache"
    pulled = 0

    def stream():
        nonlocal pulled
        for d in make_docs(23):
            pulled += 1
            yield d

    in_flight = []
    FakeEngine.on_batch = lambda n, cache: in_flight.append(pulled - len(FakeEngine.seen))

    result = reindex(live, stream(), batch_size=5)

    assert FakeEngine.batches == [5, 5, 5, 5, 3]
    assert max(FakeEngine.batches) <= 5
    assert in_flight and max(in_flight) == 0, "docs were read ahead of the batch being indexed"
    assert result.complete and result.indexed == 23
    assert live_keys(live) == {key_of(d["text"]) for d in make_docs(23)}


# ── incremental skips what is indexed ───────────────────────────────────────

def test_incremental_skips_indexed_docs_and_never_builds_an_engine(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(12), batch_size=4)
    FakeEngine.batches, FakeEngine.seen = [], []

    again = reindex(live, make_docs(12), batch_size=4)

    assert again.engines_made == 0, "a no-op reindex must not load the model"
    assert (again.indexed, again.skipped, again.complete) == (0, 12, True)
    assert FakeEngine.seen == []
    assert not (tmp_path / "cache.build").exists()


def test_incremental_inserts_only_new_docs_and_keeps_old_ones(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(10), batch_size=4)
    FakeEngine.batches, FakeEngine.seen = [], []

    result = reindex(live, make_docs(12), batch_size=4)

    assert FakeEngine.seen == ["note-0010", "note-0011"]
    assert result.published
    assert live_keys(live) == {key_of(d["text"]) for d in make_docs(12)}


# ── a failed run keeps the previous index ───────────────────────────────────

def test_failed_run_keeps_previous_index(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(6), batch_size=3)
    before = {p.name: p.read_bytes() for p in live.iterdir()}

    def boom(n, cache):
        if n == 2:
            raise RuntimeError("encoder exploded")

    FakeEngine.batches = []
    FakeEngine.on_batch = boom
    with pytest.raises(RuntimeError):
        reindex(live, make_docs(20), batch_size=3)

    assert {p.name: p.read_bytes() for p in live.iterdir()} == before
    assert not (tmp_path / "cache.build").exists(), "half-applied stage must be dropped"


def test_forced_rebuild_failure_never_wipes_live(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(6), batch_size=3)
    before = live_keys(live)

    FakeEngine.on_batch = lambda n, cache: (_ for _ in ()).throw(RuntimeError("x"))
    with pytest.raises(RuntimeError):
        reindex(live, make_docs(6), force=True, batch_size=2)

    assert live_keys(live) == before


def test_empty_or_corrupt_live_cache_is_rebuilt(tmp_path):
    live = tmp_path / "cache"
    live.mkdir()
    (live / FULL_DOCS).write_text('{"doc-note-0000": 1')   # truncated mid-write
    (live / "vdb_chunks.json").write_text("")

    result = reindex(live, make_docs(4), batch_size=2)

    assert result.indexed == 4 and result.complete
    assert live_keys(live) == {key_of(d["text"]) for d in make_docs(4)}


def test_crash_between_swap_renames_is_recovered(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(3), batch_size=3)
    live.rename(tmp_path / "cache.prev")        # what a crash mid-swap leaves
    FakeEngine.seen = []

    result = reindex(live, make_docs(3), batch_size=3)

    assert live.is_dir() and result.indexed == 0
    assert FakeEngine.seen == []


# ── a killed run resumes where it stopped ───────────────────────────────────

_KILLED_CHILD = textwrap.dedent("""
    import json, os, sys, time
    from pathlib import Path
    sys.path.insert(0, {tests_dir!r})
    from test_reindex_health import FakeEngine, reindex, make_docs

    def stall_once_second_batch_is_recorded(msg):
        if msg.startswith("committed 5 "):      # logged after progress.json is written
            Path({marker!r}).write_text("committed")
            time.sleep(120)          # parent SIGKILLs us here, mid-run

    reindex(Path({live!r}), make_docs(10), batch_size=3, log=stall_once_second_batch_is_recorded)
""")


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL semantics")
def test_sigkilled_run_resumes_and_finishes(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(4), batch_size=4)       # previous, valid index
    previous = live_keys(live)
    FakeEngine.batches, FakeEngine.seen = [], []
    marker = tmp_path / "marker"

    child = subprocess.Popen([
        sys.executable, "-c",
        _KILLED_CHILD.format(tests_dir=str(Path(__file__).parent), marker=str(marker), live=str(live)),
    ])
    try:
        for _ in range(300):
            if marker.exists() or child.poll() is not None:
                break
            threading.Event().wait(0.1)
        assert marker.exists(), "child never committed its second batch"
        child.kill()
        child.wait()
    finally:
        if child.poll() is None:
            child.kill()

    # Killed mid-run: the live index is exactly what it was, recall still works.
    assert live_keys(live) == previous
    assert (tmp_path / "cache.build").is_dir()

    result = reindex(live, make_docs(10), batch_size=3)

    # 0000-0003 were indexed before; the dead run committed 0004-0008 (two inserts),
    # so only 0009 is left and nothing committed may be inserted again.
    assert result.resumed == 5
    assert FakeEngine.seen == ["note-0009"]
    assert result.complete and result.published
    assert live_keys(live) == {key_of(d["text"]) for d in make_docs(10)}
    assert not (tmp_path / "cache.build").exists()


class NanoOrderEngine(FakeEngine):
    """Mimics nano-graphrag: full_docs is saved FIRST, vectors after, and a doc
    already in full_docs is skipped (its ``filter_keys``). ``die_after_full_docs``
    is hit between the two writes, like a SIGKILL inside ``_insert_done``."""

    die_after_full_docs = None       # callable(batch_no) -> None, may kill the process
    vdb: ClassVar[list[str]] = []

    def insert_documents_batch(self, batch):
        have = indexed_keys(self.cache)
        new = [t for t, _ in batch if key_of(t) not in have]
        NanoOrderEngine.batches_seen = getattr(NanoOrderEngine, "batches_seen", 0) + 1
        docs = {k: 1 for k in have} | {key_of(t): 1 for t in new}
        (self.cache / FULL_DOCS).write_text(json.dumps(docs))
        if NanoOrderEngine.die_after_full_docs:
            NanoOrderEngine.die_after_full_docs(NanoOrderEngine.batches_seen)
        vdb_file = self.cache / "vdb_chunks.json"
        have_vec = json.loads(vdb_file.read_text()) if vdb_file.exists() else []
        vdb_file.write_text(json.dumps(have_vec + [key_of(t) for t in new]))


_TORN_CHILD = textwrap.dedent("""
    import os, signal, sys
    from pathlib import Path
    sys.path.insert(0, {tests_dir!r})
    from test_reindex_health import NanoOrderEngine, run_reindex, indexed_keys, key_of, make_docs

    NanoOrderEngine.die_after_full_docs = (
        lambda n: os.kill(os.getpid(), signal.SIGKILL) if n == 2 else None)
    run_reindex(
        Path({live!r}), make_docs(6),
        text_of=lambda d: d["text"], prepare=lambda d: (d["text"], None),
        make_engine=NanoOrderEngine, indexed_keys=indexed_keys, doc_key=key_of,
        batch_size=3,
    )
""")


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL semantics")
def test_kill_after_full_docs_is_not_trusted_on_resume(tmp_path):
    """SIGKILL between nano-graphrag's full_docs write and its vdb write leaves
    docs in full_docs with no vectors. Resume must re-index them, not skip them."""
    live = tmp_path / "cache"
    child = subprocess.run([
        sys.executable, "-c",
        _TORN_CHILD.format(tests_dir=str(Path(__file__).parent), live=str(live)),
    ], check=False)
    assert child.returncode == -signal.SIGKILL
    stage = tmp_path / "cache.build"
    assert len(indexed_keys(stage)) == 6          # torn batch is in full_docs...
    assert len(json.loads((stage / "vdb_chunks.json").read_text())) == 3  # ...but has no vectors

    NanoOrderEngine.die_after_full_docs = None
    result = run_reindex(
        live, make_docs(6),
        text_of=lambda d: d["text"], prepare=lambda d: (d["text"], None),
        make_engine=NanoOrderEngine, indexed_keys=indexed_keys, doc_key=key_of,
        batch_size=3,
    )

    want = {key_of(d["text"]) for d in make_docs(6)}
    assert result.complete and result.published
    assert indexed_keys(live) == want
    assert set(json.loads((live / "vdb_chunks.json").read_text())) == want   # every doc has vectors


def test_progress_file_lists_committed_keys_and_old_counter_is_not_trusted(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(2), batch_size=2)
    stage = tmp_path / "cache.build"
    stage.mkdir()
    (stage / FULL_DOCS).write_text(json.dumps({key_of("note-0000"): 1}))
    (stage / reindex_job.PROGRESS_FILE).write_text(json.dumps({"mode": "incremental", "committed": 1}))
    FakeEngine.seen = []

    reindex(live, make_docs(3), batch_size=3)       # counter, not a key list: stage discarded

    assert FakeEngine.seen == ["note-0002"]
    assert live_keys(live) == {key_of(d["text"]) for d in make_docs(3)}


def test_stage_truncated_by_kill_is_discarded_not_trusted(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(2), batch_size=2)
    stage = tmp_path / "cache.build"
    stage.mkdir()
    (stage / reindex_job.PROGRESS_FILE).write_text(json.dumps({"mode": "incremental"}))
    (stage / FULL_DOCS).write_text('{"doc-note-0009": 1, "do')    # killed mid-write
    FakeEngine.seen = []

    result = reindex(live, make_docs(4), batch_size=2)

    assert result.resumed == 0 and result.complete
    assert FakeEngine.seen == ["note-0002", "note-0003"]
    assert live_keys(live) == {key_of(d["text"]) for d in make_docs(4)}


# ── commit evidence, validated publish, safe swap (review round 2) ─────────

def nano_reindex(live: Path, docs, **kw):
    return run_reindex(
        live, docs,
        text_of=lambda d: d["text"], prepare=lambda d: (d["text"], None),
        make_engine=NanoOrderEngine, indexed_keys=indexed_keys, doc_key=key_of,
        **kw,
    )


def vdb_keys(cache: Path) -> list:
    return json.loads((Path(cache) / "vdb_chunks.json").read_text())


def keys_of(n: int) -> set:
    return {key_of(d["text"]) for d in make_docs(n)}


def test_forced_rebuild_refuses_to_drop_an_unreadable_source_doc(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(3), batch_size=3)
    errors = ["note-0001.md: boom"]                       # iterator skipped it

    with pytest.raises(reindex_job.ReindexError, match="could not be read"):
        reindex(live, [d for d in make_docs(3) if d["text"] != "note-0001"],
                force=True, batch_size=3, source_errors=errors)

    assert live_keys(live) == keys_of(3)                   # nothing removed
    assert not (tmp_path / "cache.build").exists()


def test_incremental_run_with_an_unreadable_doc_still_publishes_the_rest(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(2), batch_size=2)

    result = reindex(live, [d for d in make_docs(4) if d["text"] != "note-0003"],
                     batch_size=2, source_errors=["note-0003.md: boom"])

    assert result.published and live_keys(live) == keys_of(3)   # old docs kept, none dropped


def test_iter_documents_reports_unreadable_files(tmp_path, monkeypatch):
    from reflect_kb.cli import learnings_cli

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(tmp_path / ".learnings"))
    docs = tmp_path / ".learnings" / "documents"
    docs.mkdir(parents=True)
    (docs / "ok.md").write_text("---\ntitle: T\ncategory: patterns\nkey_insight: k\n---\n\nbody\n")
    (docs / "bad.md").write_bytes(b"\xff\xfe not utf-8")
    errors: list = []

    got = [d["title"] for d in learnings_cli.iter_documents(errors=errors)]

    assert got == ["T"] and len(errors) == 1 and errors[0].startswith("bad.md")


def test_crash_mid_swap_is_recovered_even_if_live_was_recreated_empty(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(3), batch_size=3)
    live.rename(tmp_path / "cache.prev")      # crash between the two renames...
    live.mkdir()                               # ...then something (add, mkdir) recreated live
    FakeEngine.seen = []

    result = reindex(live, make_docs(3), batch_size=3)

    assert result.indexed == 0 and FakeEngine.seen == []
    assert live_keys(live) == keys_of(3)
    assert not (tmp_path / "cache.prev").exists()


def test_stale_prev_is_dropped_when_live_is_a_published_stage(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(3), batch_size=3)
    (tmp_path / "cache.prev").mkdir()
    (tmp_path / "cache.prev" / FULL_DOCS).write_text(json.dumps({"doc-old": 1}))

    reindex_job.recover_interrupted_swap(live, indexed_keys)

    assert live_keys(live) == keys_of(3) and not (tmp_path / "cache.prev").exists()


def test_failed_second_rename_puts_the_old_index_back(tmp_path, monkeypatch):
    live = tmp_path / "cache"
    reindex(live, make_docs(2), batch_size=2)
    real_rename = Path.rename

    def flaky(self, target):
        if self.name == "cache.build":
            raise OSError("disk says no")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", flaky)
    with pytest.raises(OSError, match="disk says no"):
        reindex(live, make_docs(5), batch_size=5)
    monkeypatch.undo()

    assert live_keys(live) == keys_of(2)                  # live is back, not missing
    assert not (tmp_path / "cache.prev").exists()


def test_legacy_live_without_commit_record_is_rebuilt_not_trusted(tmp_path):
    live = tmp_path / "cache"
    live.mkdir()
    (live / FULL_DOCS).write_text(json.dumps({k: 1 for k in keys_of(2)}))   # older version: no record
    (live / "vdb_chunks.json").write_text("[]")                              # ...and no vectors
    log: list = []

    result = nano_reindex(live, make_docs(3), batch_size=3, log=log.append)

    assert any("rebuilding it once" in m for m in log)
    assert result.indexed == 3 and set(vdb_keys(live)) == keys_of(3)        # every doc has vectors


def test_live_torn_by_an_interrupted_add_is_rebuilt_not_trusted(tmp_path):
    live = tmp_path / "cache"
    nano_reindex(live, make_docs(3), batch_size=3)
    # an `add` killed after nano-graphrag's full_docs write: key present, no vectors, no record
    docs = indexed_keys(live) | {key_of("note-0003")}
    (live / FULL_DOCS).write_text(json.dumps({k: 1 for k in docs}))

    nano_reindex(live, make_docs(4), batch_size=4)

    assert set(vdb_keys(live)) == keys_of(4)


def test_record_commit_tracks_add_and_leaves_legacy_caches_alone(tmp_path):
    live = tmp_path / "cache"
    live.mkdir()
    reindex_job.record_commit(live, "doc-a", indexed_keys)             # fresh cache: record starts
    (live / FULL_DOCS).write_text(json.dumps({"doc-a": 1, "doc-b": 1}))
    reindex_job.record_commit(live, "doc-b", indexed_keys)
    assert reindex_job.trusted_keys(live, indexed_keys) == {"doc-a", "doc-b"}

    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / FULL_DOCS).write_text(json.dumps({"doc-x": 1, "doc-y": 1}))
    reindex_job.record_commit(legacy, "doc-y", indexed_keys)
    assert reindex_job.trusted_keys(legacy, indexed_keys) is None       # still unproven, no bogus record


def test_stage_cut_from_a_live_that_changed_is_not_resumed(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(2), batch_size=2)
    stage = tmp_path / "cache.build"
    import shutil
    shutil.copytree(live, stage)
    reindex_job._write_progress(stage, mode="incremental", committed=sorted(keys_of(2) | {key_of("note-0002")}),
                                base=reindex_job._digest(keys_of(2)), updated=0)
    (stage / FULL_DOCS).write_text(json.dumps({k: 1 for k in keys_of(3)}))
    # meanwhile an `add` committed a different doc to live
    (live / FULL_DOCS).write_text(json.dumps({k: 1 for k in keys_of(2) | {key_of("note-0099")}}))
    reindex_job.record_commit(live, key_of("note-0099"), indexed_keys)
    FakeEngine.seen = []

    result = reindex(live, make_docs(3), batch_size=3)

    assert result.resumed == 0                              # stale stage thrown away
    assert FakeEngine.seen == ["note-0002"]                 # rebuilt from the live that exists now
    assert key_of("note-0099") in live_keys(live)           # and the added doc survived


def test_invalid_stage_is_an_error_not_a_silent_success(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(2), batch_size=2)
    FakeEngine.on_batch = lambda n, cache: (cache / "vdb_chunks.json").write_text('{"trunc')

    with pytest.raises(reindex_job.ReindexError, match="truncated"):
        reindex(live, make_docs(4), batch_size=2)

    assert live_keys(live) == keys_of(2) and not (tmp_path / "cache.build").exists()


def test_stage_missing_a_required_store_is_not_published(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(2), batch_size=2)

    with pytest.raises(reindex_job.ReindexError, match="missing graph.graphml"):
        reindex(live, make_docs(4), batch_size=2, required_files=("graph.graphml",))

    assert live_keys(live) == keys_of(2)


def test_batch_that_cannot_finish_inside_the_budget_is_not_started(tmp_path, monkeypatch):
    live = tmp_path / "cache"
    now = [0.0]
    monkeypatch.setattr(reindex_job.time, "monotonic", lambda: now[0])
    FakeEngine.on_batch = lambda n, cache: now.__setitem__(0, now[0] + 4)   # every batch takes 4s

    result = reindex(live, make_docs(9), batch_size=3, max_seconds=10)

    # t=0 -> batch (no estimate yet), t=4 -> 4+4<10 runs, t=8 -> 8+4>=10 stops: never SIGKILLed mid-batch
    assert FakeEngine.batches == [3, 3]
    assert result.stop_reason == "time budget" and result.published
    assert live_keys(live) == keys_of(6)


# ── final round: never delete what we cannot vouch for ─────────────────────

def test_recovery_keeps_both_dirs_when_live_is_unmarked_but_holds_data(tmp_path):
    """crash mid-swap, then `add` committed one doc into a recreated live: .prev holds the real KB."""
    live = tmp_path / "cache"
    reindex(live, make_docs(5), batch_size=5)
    live.rename(tmp_path / "cache.prev")
    live.mkdir()
    (live / FULL_DOCS).write_text(json.dumps({"doc-new": 1}))
    reindex_job.record_commit(live, "doc-new", indexed_keys)       # a valid record, but not `published`

    with pytest.raises(reindex_job.ReindexError, match="neither was touched"):
        reindex(live, make_docs(5), batch_size=5)

    assert live_keys(live) == {"doc-new"}
    assert indexed_keys(tmp_path / "cache.prev") == keys_of(5)       # the KB survives


def test_recovery_does_not_trust_a_published_mark_on_a_torn_live(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(3), batch_size=3)
    prev = tmp_path / "cache.prev"
    prev.mkdir()
    (prev / FULL_DOCS).write_text(json.dumps({"doc-old": 1}))
    (live / FULL_DOCS).write_text(json.dumps({k: 1 for k in keys_of(3) | {"doc-extra"}}))   # not in record

    with pytest.raises(reindex_job.ReindexError):
        reindex_job.recover_interrupted_swap(live, indexed_keys)

    assert prev.is_dir()


def test_failed_swap_with_live_recreated_empty_restores_prev(tmp_path, monkeypatch):
    """Windows: the second rename fails because something recreated an empty live in between."""
    live = tmp_path / "cache"
    reindex(live, make_docs(2), batch_size=2)
    real_rename = Path.rename

    def recreate_then_fail(self, target):
        if self.name == "cache.build":
            Path(target).mkdir()
            raise OSError("target exists")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", recreate_then_fail)
    with pytest.raises(OSError, match="target exists"):
        reindex(live, make_docs(5), batch_size=5)
    monkeypatch.undo()

    assert live_keys(live) == keys_of(2)
    assert not (tmp_path / "cache.prev").exists()


def test_failed_swap_never_removes_a_live_that_holds_data(tmp_path, monkeypatch):
    live = tmp_path / "cache"
    reindex(live, make_docs(2), batch_size=2)
    real_rename = Path.rename

    def fill_then_fail(self, target):
        if self.name == "cache.build":
            Path(target).mkdir()
            (Path(target) / "x.json").write_text("{}")
            raise OSError("target exists")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", fill_then_fail)
    with pytest.raises(OSError):
        reindex(live, make_docs(5), batch_size=5)
    monkeypatch.undo()

    assert (live / "x.json").exists()
    assert indexed_keys(tmp_path / "cache.prev") == keys_of(2)


def test_resumed_force_stage_whose_sources_changed_is_not_published(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(2), batch_size=2)
    # a forced rebuild that stopped cleanly after one batch of three docs left this stage
    stage = tmp_path / "cache.build"
    stage.mkdir()
    (stage / FULL_DOCS).write_text(json.dumps({k: 1 for k in keys_of(3)}))
    reindex_job._write_progress(stage, mode="force", committed=sorted(keys_of(3)), base=None, updated=0)

    # note-0001 was deleted from the sources while the stage waited
    sources = [d for d in make_docs(6) if d["text"] != "note-0001"]
    with pytest.raises(reindex_job.ReindexError, match="no longer exist"):
        reindex(live, sources, force=True, batch_size=3)

    assert live_keys(live) == keys_of(2)                  # live untouched
    assert not stage.exists()


def test_force_run_where_every_source_is_unreadable_is_rejected(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(3), batch_size=3)

    with pytest.raises(reindex_job.ReindexError, match="could not be read"):
        reindex(live, [], force=True, batch_size=3, source_errors=["a.md: boom", "b.md: boom"])

    assert live_keys(live) == keys_of(3)


def test_commit_record_with_extra_keys_is_not_trusted(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / FULL_DOCS).write_text(json.dumps({"doc-a": 1}))
    reindex_job._write_progress(cache, mode="incremental", committed=["doc-a", "doc-ghost"], updated=0)

    assert reindex_job.trusted_keys(cache, indexed_keys) is None


def test_cache_missing_a_required_store_is_not_trusted_as_a_seed(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / FULL_DOCS).write_text(json.dumps({"doc-a": 1}))
    reindex_job._write_progress(cache, mode="incremental", committed=["doc-a"], updated=0)

    assert reindex_job.trusted_keys(cache, indexed_keys) == {"doc-a"}
    assert reindex_job.trusted_keys(cache, indexed_keys, ("vdb_chunks.json",)) is None


def test_published_stage_keeps_base_so_a_failed_swap_is_still_resumable(tmp_path, monkeypatch):
    live = tmp_path / "cache"
    reindex(live, make_docs(2), batch_size=2)
    real_rename = Path.rename

    def fail(self, target):
        if self.name == "cache.build":
            raise OSError("no")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", fail)
    with pytest.raises(OSError):
        reindex(live, make_docs(4), batch_size=2)
    monkeypatch.undo()

    rec = json.loads((tmp_path / "cache.build" / reindex_job.PROGRESS_FILE).read_text())
    assert rec["base"] == reindex_job._digest(keys_of(2))        # still tied to the generation it was cut from
    FakeEngine.seen = []
    result = reindex(live, make_docs(4), batch_size=2)
    assert FakeEngine.seen == [] and result.resumed == 2          # nothing re-embedded
    assert live_keys(live) == keys_of(4)


def test_add_does_not_certify_a_torn_key_on_an_identical_retry(tmp_path, monkeypatch):
    """A killed add left the doc in full_docs without vectors; retrying must not record it as committed."""
    learnings_cli, run, calls = _add_env(tmp_path, monkeypatch)
    cache = tmp_path / ".learnings" / "nano_graphrag_cache"
    cache.mkdir(parents=True)
    result = run()                                   # first add succeeds and is recorded
    assert result.exit_code == 0
    (cache / FULL_DOCS).write_text(json.dumps({"doc-torn": 1}))   # a later add died after full_docs: key, no record
    calls.clear()

    result = run()                                   # identical retry

    assert result.exit_code == 0, result.output
    assert calls == {}                               # never inserted into the untrusted cache
    assert "document saved" in result.output or "Not indexed now" in result.output
    rec = json.loads((cache / reindex_job.PROGRESS_FILE).read_text())
    assert "doc-torn" not in rec["committed"]


# ── graceful stop (drain timeout path) ──────────────────────────────────────

@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM semantics")
def test_sigterm_stops_after_batch_and_publishes_valid_prefix(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(4), batch_size=4)

    def term_after_first(n, cache):
        if n == 1:
            os.kill(os.getpid(), signal.SIGTERM)

    FakeEngine.batches, FakeEngine.seen = [], []
    FakeEngine.on_batch = term_after_first
    result = reindex(live, make_docs(15), batch_size=4)

    assert not result.complete and result.stop_reason == "signal"
    assert FakeEngine.batches == [4], "must finish the running batch, then stop"
    assert result.published
    # live is a valid index holding the old docs plus the committed batch
    assert live_keys(live) == {key_of(d["text"]) for d in make_docs(8)}
    assert not (tmp_path / "cache.build").exists()

    # next run (the next drain) picks up the rest
    FakeEngine.on_batch, FakeEngine.seen = None, []
    nxt = reindex(live, make_docs(15), batch_size=4)
    assert nxt.complete and FakeEngine.seen == [d["text"] for d in make_docs(7, start=8)]


_HUNG_CHILD = textwrap.dedent("""
    import sys, time
    from pathlib import Path
    sys.path.insert(0, {tests_dir!r})
    from test_reindex_health import FakeEngine, reindex, make_docs

    def hang(n, cache):
        Path({marker!r}).write_text("in batch")
        time.sleep(120)              # a hung batch

    FakeEngine.on_batch = hang
    reindex(Path({live!r}), make_docs(4), batch_size=2)
""")


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM semantics")
def test_second_sigterm_kills_a_hung_batch(tmp_path):
    marker = tmp_path / "marker"
    child = subprocess.Popen([
        sys.executable, "-c",
        _HUNG_CHILD.format(tests_dir=str(Path(__file__).parent), marker=str(marker), live=str(tmp_path / "cache")),
    ])
    try:
        for _ in range(300):
            if marker.exists() or child.poll() is not None:
                break
            threading.Event().wait(0.1)
        assert marker.exists()
        child.send_signal(signal.SIGTERM)             # 1st: finish the batch (it never does)
        threading.Event().wait(0.5)
        assert child.poll() is None, "first SIGTERM must wait for the batch"
        child.send_signal(signal.SIGTERM)             # 2nd: default action
        assert child.wait(timeout=10) == -signal.SIGTERM
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_time_budget_stops_between_batches(tmp_path, monkeypatch):
    live = tmp_path / "cache"
    clock = iter([0.0, 0.0] + [100.0] * 50)     # started, 1st check ok, then over budget
    monkeypatch.setattr(reindex_job.time, "monotonic", lambda: next(clock))

    result = reindex(live, make_docs(9), batch_size=3, max_seconds=10)

    assert result.stop_reason == "time budget" and not result.complete
    assert FakeEngine.batches == [3]
    assert live_keys(live) == {key_of(d["text"]) for d in make_docs(3)}


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM semantics")
def test_interrupted_forced_rebuild_keeps_old_index_and_resumes(tmp_path):
    live = tmp_path / "cache"
    reindex(live, make_docs(3), batch_size=3)
    old = live_keys(live)

    def term_after_first(n, cache):
        if n == 1:
            os.kill(os.getpid(), signal.SIGTERM)

    FakeEngine.batches = []
    FakeEngine.on_batch = term_after_first
    stopped = reindex(live, make_docs(8), force=True, batch_size=3)

    assert not stopped.complete and not stopped.published
    assert live_keys(live) == old, "a partial forced rebuild must not replace the index"

    FakeEngine.on_batch, FakeEngine.seen = None, []
    done = reindex(live, make_docs(8), force=True, batch_size=3)
    assert done.resumed == 3 and done.complete and done.published
    assert live_keys(live) == {key_of(d["text"]) for d in make_docs(8)}


def test_concurrent_reindex_is_refused(tmp_path):
    live = tmp_path / "cache"
    live.parent.mkdir(exist_ok=True)
    with open(tmp_path / "cache.reindex.lock", "a+") as held:
        _filelock.lock(held)
        with pytest.raises(ReindexBusy):
            reindex(live, make_docs(2))


# ── `reflect add` must not race a reindex swap ──────────────────────────────

def _E_key(tmp_path):
    from reflect_kb.cli.graph_engine import LearningsGraphEngine

    stored = next((tmp_path / ".learnings" / "documents").glob("*.md")).read_text()
    return LearningsGraphEngine.doc_key(stored)


def _add_env(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from reflect_kb.cli import learnings_cli

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(tmp_path / ".learnings"))
    monkeypatch.setattr(learnings_cli, "_sync_qmd", lambda: None)
    note = tmp_path / "note.md"
    note.write_text("---\ntitle: T\ncategory: patterns\nkey_insight: k\n---\n\nbody\n")
    calls = {}

    class Engine:
        def insert_document(self, content, entities_formatted=None):
            from reflect_kb.cli.graph_engine import LearningsGraphEngine as _E

            rec = tmp_path / ".learnings" / "nano_graphrag_cache" / reindex_job.PROGRESS_FILE
            already = json.loads(rec.read_text())["committed"] if rec.exists() else []
            calls["recorded_before_insert"] = _E.doc_key(content) in already
            with open(tmp_path / ".learnings" / "nano_graphrag_cache.reindex.lock", "a+") as probe:
                try:
                    _filelock.lock(probe, blocking=False)
                    calls["lock_held_during_insert"] = False
                except (BlockingIOError, OSError):
                    calls["lock_held_during_insert"] = True

    monkeypatch.setattr(learnings_cli, "_get_graph_engine", lambda: Engine())
    run = lambda: CliRunner().invoke(learnings_cli.cli, ["add", str(note), "--force"])
    return learnings_cli, run, calls


def test_add_indexes_while_holding_the_reindex_lock(tmp_path, monkeypatch):
    _, run, calls = _add_env(tmp_path, monkeypatch)

    result = run()

    assert result.exit_code == 0, result.output
    assert calls == {"lock_held_during_insert": True, "recorded_before_insert": False}
    assert "Indexed into graph" in result.output
    rec = json.loads((tmp_path / ".learnings" / "nano_graphrag_cache" / reindex_job.PROGRESS_FILE).read_text())
    assert rec["committed"] == [_E_key(tmp_path)]   # exactly this doc, recorded only after the insert


def test_add_restores_an_interrupted_swap_before_writing(tmp_path, monkeypatch):
    _, run, _calls = _add_env(tmp_path, monkeypatch)
    live = tmp_path / ".learnings" / "nano_graphrag_cache"
    reindex(live, make_docs(3), batch_size=3)
    live.rename(live.with_name(live.name + ".prev"))      # crashed mid-swap...
    live.mkdir()                                           # ...and live was recreated empty

    result = run()

    assert result.exit_code == 0, result.output
    assert keys_of(3) <= live_keys(live)                  # the old index is back under the new doc
    assert not live.with_name(live.name + ".prev").exists()


def test_add_defers_to_a_running_reindex_instead_of_writing_live(tmp_path, monkeypatch):
    learnings_cli, run, calls = _add_env(tmp_path, monkeypatch)
    monkeypatch.setattr(learnings_cli, "ADD_LOCK_WAIT_S", 0.2)
    cache = tmp_path / ".learnings" / "nano_graphrag_cache"
    cache.parent.mkdir(parents=True, exist_ok=True)

    with open(cache.with_name(cache.name + ".reindex.lock"), "a+") as held:
        _filelock.lock(held)                      # a reindex is running
        result = run()

    assert result.exit_code == 0, result.output
    assert calls == {}                            # live cache untouched
    assert "document saved" in result.output
    assert list((tmp_path / ".learnings" / "documents").glob("*.md"))   # doc is on disk for reindex


# ── device policy ───────────────────────────────────────────────────────────

def test_macos_defaults_to_cpu(monkeypatch):
    monkeypatch.delenv("REFLECT_EMBED_DEVICE", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert device_mod.embedding_device() == "cpu"


def test_linux_keeps_library_default(monkeypatch):
    monkeypatch.delenv("REFLECT_EMBED_DEVICE", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    assert device_mod.embedding_device() is None


def test_env_override_wins_on_macos(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("REFLECT_EMBED_DEVICE", "cuda")
    assert device_mod.embedding_device() == "cuda"


def test_mps_is_never_used_when_encode_is_threaded(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("REFLECT_EMBED_DEVICE", "mps")
    assert device_mod.embedding_device() == "cpu"                       # threaded by default
    assert device_mod.embedding_device(encode_threaded=False) == "mps"  # inline on main: honoured


def test_mps_override_still_encodes_on_cpu_through_the_real_encode_path(monkeypatch, tmp_path):
    """The model is built on the main thread but encoded in asyncio.to_thread
    (nano-graphrag's embedding_func); mps would abort Metal there (rc 134)."""
    import asyncio

    pytest.importorskip("numpy")
    ng_utils = types.ModuleType("nano_graphrag._utils")
    ng_utils.wrap_embedding_func_with_attrs = lambda **_kw: (lambda fn: fn)
    monkeypatch.setitem(sys.modules, "nano_graphrag", types.ModuleType("nano_graphrag"))
    monkeypatch.setitem(sys.modules, "nano_graphrag._utils", ng_utils)
    from reflect_kb import model_daemon
    from reflect_kb.cli.graph_engine import LearningsGraphEngine

    built, encoded_on = [], []

    class FakeST:
        def __init__(self, name, device=None):
            built.append((device, threading.current_thread() is threading.main_thread()))

        def encode(self, texts, normalize_embeddings=True):
            encoded_on.append(threading.current_thread() is threading.main_thread())
            return [[0.0] * 8 for _ in texts]

        def get_sentence_embedding_dimension(self):
            return 8

    fake = types.ModuleType("sentence_transformers")
    fake.SentenceTransformer = FakeST
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake)
    monkeypatch.setenv("REFLECT_EMBED_DEVICE", "mps")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(model_daemon, "acquire_singleflight", lambda *a, **k: None)
    monkeypatch.setattr(model_daemon, "release_singleflight", lambda *a, **k: None)

    engine = LearningsGraphEngine(tmp_path / "c")
    engine.use_daemon = False
    asyncio.run(engine._get_embedding_func()(["a", "b"]))

    assert built == [("cpu", True)]        # built on main, but pinned to cpu
    assert encoded_on == [False]           # encode really is off the main thread


def test_in_process_model_is_loaded_on_cpu_on_macos(monkeypatch, tmp_path):
    from reflect_kb.cli.graph_engine import LearningsGraphEngine

    created = []

    class FakeST:
        def __init__(self, name, device=None):
            created.append(device)

    fake = types.ModuleType("sentence_transformers")
    fake.SentenceTransformer = FakeST
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake)
    monkeypatch.delenv("REFLECT_EMBED_DEVICE", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    from reflect_kb import model_daemon
    monkeypatch.setattr(model_daemon, "acquire_singleflight", lambda *a, **k: None)
    monkeypatch.setattr(model_daemon, "release_singleflight", lambda *a, **k: None)

    LearningsGraphEngine(tmp_path / "c")._load_embedding_model()

    assert created == ["cpu"]


def test_deepcopy_of_graphrag_config_never_touches_the_engine(monkeypatch, tmp_path):
    """Slim-CI guard (no nano-graphrag): nano-graphrag deep-copies its config via
    dataclasses.asdict on every insert. If the llm func were a bound method the
    copy would clone the engine and its torch model; it must be a no-op."""
    import copy
    import dataclasses
    from collections.abc import Callable

    from reflect_kb.cli.graph_engine import LearningsGraphEngine

    def boom(self, memo=None):
        raise AssertionError("deepcopy reached the engine (and so the model)")

    monkeypatch.setattr(LearningsGraphEngine, "__deepcopy__", boom, raising=False)
    engine = LearningsGraphEngine(tmp_path / "c")
    engine._model = object()
    fn = engine._make_llm_func()

    @dataclasses.dataclass
    class StubGraphRAG:                       # shape of nano_graphrag.GraphRAG's funcs
        best_model_func: Callable
        cheap_model_func: Callable

    stub = StubGraphRAG(best_model_func=fn, cheap_model_func=fn)
    copied = copy.deepcopy(dataclasses.asdict(stub))

    assert copied["best_model_func"] is fn
    # and the failure mode is real: a bound method does drag the engine in
    with pytest.raises(AssertionError, match="reached the engine"):
        copy.deepcopy(dataclasses.asdict(StubGraphRAG(engine._llm_complete, engine._llm_complete)))


# ── real engine (needs the [graph] extra) ───────────────────────────────────

class _FakeModel:
    """Deterministic 8-d embedder standing in for sentence-transformers."""

    def encode(self, texts, normalize_embeddings=True):
        import numpy as np

        out = np.zeros((len(texts), 8), dtype=np.float32)
        for i, t in enumerate(texts):
            out[i, hash(t) % 8] = 1.0
        return out

    def get_sentence_embedding_dimension(self):
        return 8


@pytest.fixture
def graph_stack():
    pytest.importorskip("nano_graphrag")
    pytest.importorskip("networkx")
    pytest.importorskip("numpy")


@pytest.fixture
def kb_home(tmp_path, monkeypatch, graph_stack):
    from reflect_kb.cli import graph_engine

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(tmp_path / ".learnings"))
    monkeypatch.setattr(
        graph_engine.LearningsGraphEngine, "_load_embedding_model", lambda self: _FakeModel()
    )
    docs = tmp_path / ".learnings" / "documents"
    docs.mkdir(parents=True)

    def add(n, start=0):
        for i in range(start, start + n):
            (docs / f"d{i:03d}.md").write_text(
                f"---\ntitle: Note {i}\ncategory: patterns\n---\n\nbody about topic{i} cache queue\n"
            )

    return tmp_path, add


def test_llm_func_is_not_a_bound_method_so_deepcopy_cannot_clone_the_model(kb_home):
    """nano-graphrag deep-copies its config on every insert (dataclasses.asdict).
    A bound method drags the whole engine, torch model included, into that copy
    (4+ GiB, minutes). The passthrough LLM must be a plain function."""
    import copy
    import inspect

    from reflect_kb.cli.graph_engine import LearningsGraphEngine

    home, _ = kb_home
    engine = LearningsGraphEngine(home / ".learnings" / "nano_graphrag_cache")
    engine._model = object()
    engine._init_graph()

    for fn in (engine._graph.best_model_func, engine._graph.cheap_model_func):
        assert not inspect.ismethod(fn)
        assert copy.deepcopy(fn) is fn


def test_doc_key_matches_nano_graphrag(graph_stack):
    from nano_graphrag._utils import compute_mdhash_id

    from reflect_kb.cli.graph_engine import LearningsGraphEngine

    text = "  some note \n"
    assert LearningsGraphEngine.doc_key(text) == compute_mdhash_id(text.strip(), prefix="doc-")


def test_reindex_cli_end_to_end_batches_skips_and_resumes(kb_home):
    from click.testing import CliRunner

    from reflect_kb.cli.graph_engine import LearningsGraphEngine
    from reflect_kb.cli.learnings_cli import cli

    home, add = kb_home
    cache = home / ".learnings" / "nano_graphrag_cache"
    add(7)

    r = CliRunner().invoke(cli, ["reindex", "--batch-size", "3"])
    assert r.exit_code == 0, r.output
    assert len(LearningsGraphEngine.indexed_doc_keys(cache)) == 7
    assert not (home / ".learnings" / "nano_graphrag_cache.build").exists()

    inserted = []
    orig = LearningsGraphEngine.insert_documents_batch
    LearningsGraphEngine.insert_documents_batch = lambda self, b: (inserted.append(len(b)), orig(self, b))[1]
    try:
        add(2, start=7)
        r = CliRunner().invoke(cli, ["reindex", "--batch-size", "3"])
    finally:
        LearningsGraphEngine.insert_documents_batch = orig
    assert r.exit_code == 0, r.output
    assert inserted == [2], "incremental run must insert only the two new docs"
    assert len(LearningsGraphEngine.indexed_doc_keys(cache)) == 9


def test_real_add_is_recorded_so_the_next_reindex_extends_instead_of_rebuilding(kb_home):
    from click.testing import CliRunner

    from reflect_kb.cli.graph_engine import LearningsGraphEngine
    from reflect_kb.cli.learnings_cli import cli

    home, add = kb_home
    cache = home / ".learnings" / "nano_graphrag_cache"
    add(3)
    assert CliRunner().invoke(cli, ["reindex"]).exit_code == 0

    note = home / "new.md"
    note.write_text("---\ntitle: Added\ncategory: patterns\nkey_insight: k\n---\n\nadded body\n")
    r = CliRunner().invoke(cli, ["add", str(note), "--force"])
    assert r.exit_code == 0 and "Indexed into graph" in r.output, r.output

    rec = json.loads((cache / reindex_job.PROGRESS_FILE).read_text())
    assert set(rec["committed"]) == LearningsGraphEngine.indexed_doc_keys(cache)
    assert len(rec["committed"]) == 4

    inserted = []
    orig = LearningsGraphEngine.insert_documents_batch
    LearningsGraphEngine.insert_documents_batch = lambda self, b: (inserted.append(len(b)), orig(self, b))[1]
    try:
        r = CliRunner().invoke(cli, ["reindex"])
    finally:
        LearningsGraphEngine.insert_documents_batch = orig
    assert r.exit_code == 0 and "rebuilding it once" not in r.output, r.output
    assert inserted == []                      # the added doc was already committed


def test_reindex_cli_exits_75_when_stopped_early(kb_home, monkeypatch):
    from click.testing import CliRunner

    from reflect_kb.cli.learnings_cli import cli

    _home, add = kb_home
    add(3)
    monkeypatch.setattr(
        reindex_job, "run_reindex",
        lambda *a, **k: reindex_job.ReindexResult(total=3, indexed=1, complete=False, stop_reason="time budget"),
    )
    r = CliRunner().invoke(cli, ["reindex"])
    assert r.exit_code == 75
