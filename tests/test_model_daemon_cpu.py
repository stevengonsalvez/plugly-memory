"""Behaviour tests for the daemon's CPU limits: embedding cache, thread and
priority caps, per-caller counters and the `reflect daemon stats` read-out."""

from __future__ import annotations

import json
import sys
import types

import pytest
from click.testing import CliRunner

from reflect_kb import daemon_stats, model_daemon
from reflect_kb.cli.daemon_cli import daemon_group
from reflect_kb.embed_cache import EmbeddingCache


class _Vec(list):
    def tolist(self):
        return list(self)


class _FakeEmbedder:
    """Encodes each text to a vector derived from it; remembers what it was asked."""

    def __init__(self):
        self.batches: list[list[str]] = []

    def encode(self, texts, normalize_embeddings=True):
        self.batches.append(list(texts))
        return [_Vec([float(len(t)), float(sum(map(ord, t)) % 97)]) for t in texts]


@pytest.fixture()
def server(monkeypatch, tmp_path):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    srv = model_daemon._Server()
    srv._embedder = _FakeEmbedder()
    return srv


def test_cache_hit_returns_stored_vector():
    cache = EmbeddingCache(max_entries=4, ttl_s=0)
    cache.put("a", [1.0])
    assert cache.get("a") == [1.0]
    assert cache.get("b") is None


def test_cache_evicts_least_recently_used():
    cache = EmbeddingCache(max_entries=2, ttl_s=0)
    cache.put("a", 1)
    cache.put("b", 2)
    assert cache.get("a") == 1  # a is now newer than b
    cache.put("c", 3)
    assert cache.get("b") is None
    assert cache.get("a") == 1 and cache.get("c") == 3
    assert len(cache) == 2


def test_cache_entry_expires_after_ttl():
    cache = EmbeddingCache(max_entries=4, ttl_s=60)
    cache.put("a", 1, now=1000.0)
    assert cache.get("a", now=1059.0) == 1
    assert cache.get("a", now=1061.0) is None
    assert len(cache) == 0


def test_cache_size_zero_stores_nothing():
    cache = EmbeddingCache(max_entries=0, ttl_s=0)
    cache.put("a", 1)
    assert cache.get("a") is None


def test_repeat_texts_do_not_reach_the_model_again(server):
    first = server.handle({"op": "embed", "texts": ["alpha", "beta"], "caller": "prompt_hook"})
    second = server.handle({"op": "embed", "texts": ["beta", "gamma", "alpha"], "caller": "prompt_hook"})
    assert server._embedder.batches == [["alpha", "beta"], ["gamma"]]
    assert second["vectors"][0] == first["vectors"][1]
    assert second["vectors"][2] == first["vectors"][0]


def test_duplicate_texts_in_one_request_are_encoded_once(server):
    out = server.handle({"op": "embed", "texts": ["x", "x", "y"]})
    assert server._embedder.batches == [["x", "y"]]
    assert out["vectors"][0] == out["vectors"][1]


def test_cache_can_be_disabled_by_env(monkeypatch, tmp_path):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("REFLECT_EMBED_CACHE_SIZE", "0")
    srv = model_daemon._Server()
    srv._embedder = _FakeEmbedder()
    srv.handle({"op": "embed", "texts": ["alpha"]})
    srv.handle({"op": "embed", "texts": ["alpha"]})
    assert srv._embedder.batches == [["alpha"], ["alpha"]]


def test_cache_size_and_ttl_come_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("REFLECT_EMBED_CACHE_SIZE", "7")
    monkeypatch.setenv("REFLECT_EMBED_CACHE_TTL", "5")
    srv = model_daemon._Server()
    assert (srv.cache.max_entries, srv.cache.ttl_s) == (7, 5.0)


def test_process_limits_set_thread_env_and_lower_priority(monkeypatch):
    monkeypatch.setenv("REFLECT_DAEMON_THREADS", "1")
    monkeypatch.setenv("REFLECT_DAEMON_NICE", "10")
    monkeypatch.setenv("OMP_NUM_THREADS", "16")
    calls = []
    monkeypatch.setattr(model_daemon.os, "getpriority", lambda *_: 3)
    monkeypatch.setattr(model_daemon.os, "nice", lambda inc: calls.append(inc))
    model_daemon._apply_process_limits()
    assert calls == [7]  # raises niceness 3 -> 10
    for name in model_daemon._THREAD_ENV:
        assert model_daemon.os.environ[name] == "1"


def test_priority_is_left_alone_when_already_lower_or_disabled(monkeypatch):
    calls = []
    monkeypatch.setattr(model_daemon.os, "getpriority", lambda *_: 15)
    monkeypatch.setattr(model_daemon.os, "nice", lambda inc: calls.append(inc))
    monkeypatch.setenv("REFLECT_DAEMON_NICE", "10")
    model_daemon._apply_process_limits()
    assert calls == [0]
    calls.clear()
    monkeypatch.setenv("REFLECT_DAEMON_NICE", "0")
    model_daemon._apply_process_limits()
    assert calls == []


def test_torch_threads_are_capped_once_models_load(monkeypatch):
    seen = {}
    torch = types.ModuleType("torch")
    torch.set_num_threads = lambda n: seen.setdefault("intra", n)
    torch.set_num_interop_threads = lambda n: seen.setdefault("inter", n)
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setattr(model_daemon, "_TORCH_LIMITED", False)
    monkeypatch.setenv("REFLECT_DAEMON_THREADS", "2")
    model_daemon._limit_torch_threads()
    assert seen == {"intra": 2, "inter": 2}


def test_zero_threads_leaves_torch_alone(monkeypatch):
    torch = types.ModuleType("torch")
    torch.set_num_threads = lambda n: pytest.fail("must not be called")
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setattr(model_daemon, "_TORCH_LIMITED", False)
    monkeypatch.setenv("REFLECT_DAEMON_THREADS", "0")
    model_daemon._limit_torch_threads()


def test_client_sends_the_caller_tag(monkeypatch):
    sent = []
    monkeypatch.setattr(model_daemon, "_daemon_call", lambda p: sent.append(p) or {"vectors": []})
    monkeypatch.setenv("REFLECT_CALLER", "prompt_hook")
    model_daemon.daemon_embed(["x"])
    monkeypatch.delenv("REFLECT_CALLER")
    model_daemon.daemon_embed(["x"])
    assert [p["caller"] for p in sent] == ["prompt_hook", "other"]


def test_odd_caller_tag_is_counted_as_other():
    assert daemon_stats.clean_caller("Prompt_Hook") == "prompt_hook"
    assert daemon_stats.clean_caller("x" * 80) == "other"
    assert daemon_stats.clean_caller("a b; rm") == "other"
    assert daemon_stats.clean_caller(None) == "other"


def test_stats_count_calls_by_op_caller_and_cache(server, tmp_path):
    server.handle({"op": "embed", "texts": ["a", "b", "c"], "caller": "prompt_hook"})
    server.handle({"op": "embed", "texts": ["a", "b", "d"], "caller": "drain"})
    server.handle({"op": "embed", "texts": ["a"], "caller": "prompt_hook"})
    snap = server.stats.snapshot()
    totals = daemon_stats.summarize(snap, minutes=5)
    assert totals["calls"] == {"embed:drain": 1, "embed:prompt_hook": 2}
    assert totals["texts"] == 7
    assert (totals["cache_hits"], totals["cache_misses"]) == (3, 4)
    assert totals["cache_hit_rate"] == round(3 / 7, 3)


def test_stats_file_is_private_and_holds_no_text(server):
    server.handle({"op": "embed", "texts": ["very secret prompt text"], "caller": "prompt_hook"})
    server.stats._last_flush = 0.0
    server._record("embed", "prompt_hook", [], 0)
    path = model_daemon.stats_path()
    raw = path.read_text()
    assert "secret" not in raw
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert json.loads(raw)["minutes"]


def test_daemon_stats_command_reports_calls_and_skips(server, monkeypatch, tmp_path):
    server.handle({"op": "embed", "texts": ["a", "b"], "caller": "prompt_hook"})
    server.handle({"op": "embed", "texts": ["a"], "caller": "prompt_hook"})
    server.stats._last_flush = 0.0
    server._record("embed", "prompt_hook", [], 0)
    state = tmp_path / "state"
    monkeypatch.setenv("REFLECT_STATE_DIR", str(state))
    skips = state / "notice-skips.jsonl"
    skips.parent.mkdir()
    import time as _t

    skips.write_text(json.dumps({"ts": int(_t.time()), "kind": "fallback_wake", "hash": "x", "chars": 9}) + "\n")
    out = CliRunner().invoke(daemon_group, ["stats", "--json", "--minutes", "5"])
    data = json.loads(out.output)
    assert data["calls"]["embed:prompt_hook"] == 3
    assert data["cache_hits"] == 1
    assert data["notices_skipped"] == {"fallback_wake": 1}
    text = CliRunner().invoke(daemon_group, ["stats"]).output
    assert "embed:prompt_hook: 3" in text and "notices skipped: 1" in text


def test_daemon_stats_command_without_a_daemon(monkeypatch, tmp_path):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    out = CliRunner().invoke(daemon_group, ["stats", "--json"])
    assert json.loads(out.output) == {"available": False}
