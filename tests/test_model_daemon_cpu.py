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

    def copy(self):
        return _Vec(self)


class _FakeEmbedder:
    """Encodes each text to a vector derived from it; remembers what it was asked."""

    def __init__(self):
        self.batches: list[list[str]] = []

    def encode(self, texts, normalize_embeddings=True):
        self.batches.append(list(texts))
        return [_Vec([float(len(t)), float(sum(map(ord, t)) % 97)]) for t in texts]


@pytest.fixture(autouse=True)
def _private_stats_file(monkeypatch, tmp_path):
    """Never write under the real runtime dir of the user running the tests."""
    monkeypatch.setattr(model_daemon, "_stats_path", lambda: tmp_path / "stats.json")


@pytest.fixture(autouse=True)
def _thread_env_restored(monkeypatch):
    """_apply_process_limits writes these into os.environ; make monkeypatch undo it."""
    for name in model_daemon._THREAD_ENV:
        monkeypatch.setenv(name, "orig")


@pytest.fixture()
def server():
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


def test_cache_can_be_disabled_by_env(monkeypatch):
    monkeypatch.setenv("REFLECT_EMBED_CACHE_SIZE", "0")
    srv = model_daemon._Server()
    srv._embedder = _FakeEmbedder()
    srv.handle({"op": "embed", "texts": ["alpha"]})
    srv.handle({"op": "embed", "texts": ["alpha"]})
    assert srv._embedder.batches == [["alpha"], ["alpha"]]


def test_cache_size_and_ttl_come_from_env(monkeypatch):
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
        want = "false" if name == "TOKENIZERS_PARALLELISM" else "1"
        assert model_daemon.os.environ[name] == want
    assert "TOKENIZERS_PARALLELISM" in model_daemon._THREAD_ENV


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


def test_stats_file_is_private_and_holds_no_text(server, tmp_path):
    server.handle({"op": "embed", "texts": ["very secret prompt text"], "caller": "prompt_hook"})
    server.flush_stats(force=True)
    path = tmp_path / "stats.json"
    raw = path.read_text()
    assert "secret" not in raw
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert json.loads(raw)["minutes"]


def test_daemon_stats_command_reports_calls_and_skips(server, monkeypatch, tmp_path):
    server.handle({"op": "embed", "texts": ["a", "b"], "caller": "prompt_hook"})
    server.handle({"op": "embed", "texts": ["a"], "caller": "prompt_hook"})
    server.flush_stats(force=True)
    state = tmp_path / "state"
    monkeypatch.setenv("REFLECT_STATE_DIR", str(state))
    skips = state / "notice-skips.jsonl"
    skips.parent.mkdir()
    import time as _t

    skips.write_text(json.dumps({"ts": int(_t.time()), "kind": "fallback_wake", "hash": "x", "chars": 9}) + "\n")
    out = CliRunner().invoke(daemon_group, ["stats", "--json", "--minutes", "5"])
    data = json.loads(out.output)
    assert data["calls"]["embed:prompt_hook"] == 2
    assert data["cache_hits"] == 1
    assert data["notices_skipped"] == {"fallback_wake": 1}
    text = CliRunner().invoke(daemon_group, ["stats"]).output
    assert "embed:prompt_hook: 2" in text and "notices skipped: 1" in text


def test_daemon_stats_command_without_a_daemon():
    out = CliRunner().invoke(daemon_group, ["stats", "--json"])
    assert json.loads(out.output) == {"available": False}


def test_cached_vector_does_not_pin_its_batch():
    np = pytest.importorskip("numpy")

    class _NpEmbedder:
        def encode(self, texts, normalize_embeddings=True):
            return np.ones((len(texts), 4), dtype=np.float32)

    srv = model_daemon._Server()
    srv._embedder = _NpEmbedder()
    srv.handle({"op": "embed", "texts": ["a", "b", "c"]})
    assert srv.cache.get("b").base is None


@pytest.mark.parametrize("bad", ["inf", "-inf", "nan", "1e999", "abc", ""])
def test_bad_env_values_fall_back_to_defaults(monkeypatch, bad):
    for name in (
        "REFLECT_EMBED_CACHE_SIZE", "REFLECT_EMBED_CACHE_TTL", "REFLECT_DAEMON_THREADS",
        "REFLECT_DAEMON_NICE", "REFLECT_IDLE_TIMEOUT",
    ):
        monkeypatch.setenv(name, bad)
    srv = model_daemon._Server()
    assert (srv.cache.max_entries, srv.cache.ttl_s) == (4096, 3600.0)
    assert model_daemon._daemon_threads() == 2
    assert model_daemon._env_int("REFLECT_DAEMON_NICE", 10) == 10
    assert model_daemon._env_float("REFLECT_IDLE_TIMEOUT", 1800.0) == 1800.0


def test_serve_applies_process_limits_before_the_server_loads_anything(monkeypatch):
    order = []
    monkeypatch.setattr(model_daemon, "_DAEMON_DISABLED", False)
    for name in model_daemon._THREAD_ENV:
        monkeypatch.setenv(name, "unset")
    monkeypatch.setattr(model_daemon, "_take_daemon_lock", lambda: True)
    monkeypatch.setattr(model_daemon, "_release_daemon_lock", lambda: None)
    monkeypatch.setattr(model_daemon, "_apply_process_limits", lambda: order.append("limits"))
    monkeypatch.setattr(model_daemon, "_serve_locked", lambda: order.append("serve"))
    model_daemon.serve()
    assert order == ["limits", "serve"]


def test_process_limits_export_thread_env_before_any_model_load(monkeypatch):
    monkeypatch.setenv("REFLECT_DAEMON_THREADS", "2")
    monkeypatch.delenv("OMP_NUM_THREADS", raising=False)
    monkeypatch.setattr(model_daemon.os, "nice", lambda inc: None)
    model_daemon._apply_process_limits()
    assert model_daemon.os.environ["OMP_NUM_THREADS"] == "2"
    assert model_daemon.os.environ["TOKENIZERS_PARALLELISM"] == "false"


def test_stats_are_flushed_on_demand_even_inside_the_flush_interval(server, tmp_path):
    server.handle({"op": "embed", "texts": ["a"], "caller": "drain"})
    server.flush_stats(force=True)
    server.handle({"op": "embed", "texts": ["b"], "caller": "drain"})
    server.flush_stats()  # inside the interval: nothing written
    seen = json.loads((tmp_path / "stats.json").read_text())["minutes"][0]["calls"]
    assert seen == {"embed:drain": 1}
    server.flush_stats(force=True)
    seen = json.loads((tmp_path / "stats.json").read_text())["minutes"][0]["calls"]
    assert seen == {"embed:drain": 2}


def test_stats_of_a_dead_daemon_are_marked_stale(server, tmp_path):
    server.handle({"op": "embed", "texts": ["a"], "caller": "drain"})
    snap = server.stats.snapshot()
    assert daemon_stats.summarize(snap, 5)["stale"] is False  # this very process
    snap["pid"] = 2**22 + 12345  # beyond pid_max on Linux defaults
    assert daemon_stats.summarize(snap, 5)["stale"] is True


def test_skip_count_ignores_junk_lines_and_reads_the_rotated_file(tmp_path):
    import time as _t

    now = int(_t.time())
    live = tmp_path / "notice-skips.jsonl"
    live.write_text("[1,2]\n\"text\"\nnot json\n" + json.dumps({"ts": now, "kind": "fallback_wake"}) + "\n")
    (tmp_path / "notice-skips.jsonl.1").write_text(json.dumps({"ts": now - 30, "kind": "fallback_wake"}) + "\n")
    assert daemon_stats.count_skips(tmp_path, 5) == {"fallback_wake": 2}


def test_daemon_stop_reports_whether_a_daemon_answered(monkeypatch):
    sent = []
    monkeypatch.setattr(model_daemon, "_request", lambda p, t: sent.append(p) or {"ok": True, "bye": True})
    out = CliRunner().invoke(daemon_group, ["stop"]).output
    assert sent == [{"op": "shutdown"}] and "daemon stopped" in out
    monkeypatch.setattr(model_daemon, "_request", lambda p, t: None)
    assert "no reply within 5s" in CliRunner().invoke(daemon_group, ["stop"]).output


def test_stats_flush_on_idle_exit(monkeypatch, server, tmp_path):
    """The watchdog's idle exit writes the last counters before the process ends."""
    server.handle({"op": "embed", "texts": ["a"], "caller": "drain"})
    monkeypatch.setattr(model_daemon.os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))
    monkeypatch.setattr(model_daemon, "_is_orphan", lambda *a: False)
    monkeypatch.setattr(model_daemon, "_unlink_if_owned", lambda *a: None)
    server.last_used = model_daemon.time.monotonic() - 100
    with pytest.raises(SystemExit):
        model_daemon._watchdog(server, tmp_path / "s.sock", 1, idle_limit=1.0)
    assert (tmp_path / "stats.json").exists()


@pytest.mark.parametrize("name", ["REFLECT_DAEMON_NICE", "REFLECT_DAEMON_THREADS"])
def test_huge_finite_env_values_do_not_kill_the_daemon(monkeypatch, name):
    monkeypatch.setenv(name, "1e300")
    seen = {}

    def fake_nice(inc):
        if inc > 19:
            raise OverflowError("too large")
        seen["nice"] = inc

    monkeypatch.setattr(model_daemon.os, "getpriority", lambda *_: 0)
    monkeypatch.setattr(model_daemon.os, "nice", fake_nice)
    model_daemon._apply_process_limits()
    assert seen.get("nice", 19) <= 19
    assert model_daemon._daemon_threads() <= 1024
    torch = types.ModuleType("torch")
    torch.set_num_threads = lambda n: (_ for _ in ()).throw(OverflowError("n")) if n > 1024 else None
    torch.set_num_interop_threads = lambda n: (_ for _ in ()).throw(ValueError("n")) if n > 1024 else None
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setattr(model_daemon, "_TORCH_LIMITED", False)
    model_daemon._limit_torch_threads()


def test_oversized_timeout_is_clamped(monkeypatch):
    monkeypatch.setenv("REFLECT_DAEMON_TIMEOUT", "1e300")
    assert model_daemon._env_float("REFLECT_DAEMON_TIMEOUT", 120.0) == 1e7


def test_a_failing_final_flush_never_raises(server, monkeypatch):
    monkeypatch.setattr(server.stats, "flush_if_due", lambda **k: (_ for _ in ()).throw(RuntimeError("x")))
    server.flush_stats(force=True)


def test_reused_pid_without_a_daemon_socket_is_reported_stale(server, monkeypatch, tmp_path):
    server.handle({"op": "embed", "texts": ["a"], "caller": "drain"})
    server.flush_stats(force=True)  # pid is this live process
    monkeypatch.setattr(model_daemon, "socket_path", lambda: tmp_path / "absent.sock")
    out = json.loads(CliRunner().invoke(daemon_group, ["stats", "--json", "--minutes", "5"]).output)
    assert out["stale"] is True
    (tmp_path / "absent.sock").touch()
    out = json.loads(CliRunner().invoke(daemon_group, ["stats", "--json", "--minutes", "5"]).output)
    assert out["stale"] is False


def test_skip_count_ignores_a_non_numeric_timestamp(tmp_path):
    import time as _t

    (tmp_path / "notice-skips.jsonl").write_text(
        json.dumps({"ts": "soon", "kind": "a"}) + "\n"
        + json.dumps({"ts": None, "kind": "a"}) + "\n"
        + json.dumps({"ts": int(_t.time()), "kind": "a"}) + "\n"
    )
    assert daemon_stats.count_skips(tmp_path, 5) == {"a": 1}


def test_cli_loads_when_the_resource_module_is_missing():
    """Windows has no `resource`; reflect --help must still work there."""
    import subprocess

    code = (
        "import sys; sys.modules['resource'] = None\n"
        "from reflect_kb.cli.learnings_cli import cli\n"
        "cli(['--help'], standalone_mode=False)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], check=False, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-800:]
    assert "Usage" in proc.stdout


def test_peak_rss_is_left_out_when_resource_is_missing(monkeypatch, server, tmp_path):
    monkeypatch.setitem(sys.modules, "resource", None)
    assert model_daemon._peak_rss_kb() is None
    server.handle({"op": "embed", "texts": ["a"], "caller": "drain"})
    server.flush_stats(force=True)
    assert "peak_rss_kb" not in json.loads((tmp_path / "stats.json").read_text())


def test_watchdog_flushes_pending_counters_without_a_new_request(monkeypatch, server, tmp_path):
    import threading
    import time

    server.handle({"op": "embed", "texts": ["a"], "caller": "drain"})  # flushed: first write
    server.handle({"op": "embed", "texts": ["b"], "caller": "drain"})  # inside the interval: pending
    path = tmp_path / "stats.json"
    assert json.loads(path.read_text())["minutes"][0]["calls"] == {"embed:drain": 1}
    real = server.stats._clock
    monkeypatch.setattr(server.stats, "_clock", lambda: real() + 60)  # the flush interval has passed
    monkeypatch.setattr(model_daemon, "_WATCH_INTERVAL_S", 0.01)
    monkeypatch.setattr(model_daemon, "_is_orphan", lambda *a: False)
    t = threading.Thread(target=model_daemon._watchdog, args=(server, tmp_path / "s.sock", 1, 0.0), daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if json.loads(path.read_text())["minutes"][0]["calls"] == {"embed:drain": 2}:
                break
            time.sleep(0.02)
        assert json.loads(path.read_text())["minutes"][0]["calls"] == {"embed:drain": 2}
    finally:
        server.shutdown()
        t.join(5)


def test_one_minute_window_includes_a_call_from_just_before_the_minute_boundary():
    now = 1_700_000_061.0  # 1 s into a minute
    minute = int(now // 60) * 60
    data = {"pid": 1, "minutes": [{"t": minute - 60, "calls": {"embed:drain": 1}, "cpu_s": 0.0}]}
    # the call came at now - 2 s, so it sits in the previous minute's bucket
    assert daemon_stats.summarize(data, 1, now=now)["calls_total"] == 1
    assert daemon_stats.summarize(data, 1, now=now + 120)["calls_total"] == 0  # old enough to drop


def test_many_tiny_cpu_deltas_add_up_instead_of_rounding_to_zero():
    cpu = [0.0]
    stats = daemon_stats.DaemonStats(None, clock=lambda: 1_700_000_000.0, cpu=lambda: cpu[0])
    for _ in range(1000):
        cpu[0] += 0.0004  # a cache-hit sized request
        stats.record("embed", "prompt_hook", 1, 10, 1, 0)
    out = daemon_stats.summarize(stats.snapshot(), 5, now=1_700_000_030.0)
    assert out["daemon_cpu_s"] == pytest.approx(0.4, abs=0.05)
    assert out["daemon_cpu_pct"] > 0
