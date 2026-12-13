"""Gate tests for the persistent model daemon (Phase 2 of the RAM fix).

Hard gates from the goal spec:
1. Warm-path latency: daemon embed round-trip <500ms once warm.
2. RAM cap: 4 parallel model calls ≈ one daemon's RSS, not 4× cold boots.
3. Fallback parity: socket path and in-proc path return identical vectors
   and scores; killing the daemon never breaks a call.

The model-backed tests need the [graph] extra (sentence-transformers) and
are skipped on the slim build. Lightweight protocol tests always run.
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from reflect_kb import model_daemon

HAS_ST = importlib.util.find_spec("sentence_transformers") is not None
needs_models = pytest.mark.skipif(
    not HAS_ST, reason="sentence-transformers not installed (slim build)"
)


@pytest.fixture(autouse=True)
def _reset_client_backoff(monkeypatch):
    """A failed spawn/wait backs the client off; don't leak that across tests."""
    monkeypatch.setattr(model_daemon, "_CLIENT_RETRY_AT", 0.0)


@pytest.fixture()
def isolated_daemon_env(tmp_path, monkeypatch):
    """Point sockets/locks at a private TMPDIR so tests never touch a real
    daemon; shut down any daemon spawned in it afterwards."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.delenv("REFLECT_NO_DAEMON", raising=False)
    monkeypatch.setenv("REFLECT_IDLE_TIMEOUT", "120")
    yield tmp_path
    model_daemon._request({"op": "shutdown"}, timeout=5.0)


def _rss_kb(pid: int) -> int:
    out = subprocess.run(
        ["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True
    )
    try:
        return int(out.stdout.strip())
    except ValueError:
        return 0


def _daemon_pid(tmp_path: Path) -> int | None:
    """Pid of the daemon bound to this test's socket (via lsof)."""
    sp = model_daemon.socket_path()
    out = subprocess.run(
        ["lsof", "-t", "-U", "-a", str(sp)], capture_output=True, text=True
    )
    pids = [int(p) for p in out.stdout.split() if p.strip().isdigit()]
    return pids[0] if pids else None


# ---------------------------------------------------------------------------
# Protocol-level tests (no models, always run)
# ---------------------------------------------------------------------------


def test_no_daemon_env_disables_client(monkeypatch):
    monkeypatch.setenv("REFLECT_NO_DAEMON", "1")
    assert model_daemon.daemon_embed(["x"]) is None
    assert model_daemon.daemon_rerank("q", ["x"]) is None


def test_client_returns_none_when_no_daemon(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    # No socket file at all — the low-level request cleanly fails.
    assert model_daemon._request({"op": "ping"}, timeout=1.0) is None


def test_stale_socket_recovered(tmp_path, monkeypatch):
    """A socket file with no listener behind it (crashed daemon) is unlinked
    and replaced by a freshly spawned daemon."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.delenv("REFLECT_NO_DAEMON", raising=False)
    monkeypatch.setenv("REFLECT_IDLE_TIMEOUT", "120")
    sp = model_daemon.socket_path()
    # Bind then close without unlinking — leaves a connection-refusing file.
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(sp))
    s.close()
    assert model_daemon._request({"op": "ping"}, timeout=1.0) is None
    try:
        assert model_daemon._ensure_daemon(), "stale socket not recovered"
        assert model_daemon._request({"op": "ping"}, timeout=5.0)
    finally:
        model_daemon._request({"op": "shutdown"}, timeout=5.0)


def test_exit_unlink_respects_ownership(tmp_path, monkeypatch):
    """A daemon must not unlink a socket path it no longer owns — deleting a
    successor's socket would orphan it."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.delenv("REFLECT_NO_DAEMON", raising=False)
    monkeypatch.setenv("REFLECT_IDLE_TIMEOUT", "2")
    assert model_daemon._ensure_daemon()
    sp = model_daemon.socket_path()
    # Simulate a takeover: replace the daemon's socket file at the same path.
    sp.unlink()
    replacement = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    replacement.bind(str(sp))
    try:
        deadline = time.monotonic() + 20  # daemon idles out at ~2-4s
        while time.monotonic() < deadline and sp.exists():
            if not model_daemon._connectable():
                break  # replacement deleted → daemon unlinked wrongly
            time.sleep(0.5)
        assert sp.exists(), "exiting daemon unlinked a socket it didn't own"
    finally:
        replacement.close()
        try:
            sp.unlink()
        except OSError:
            pass


def test_busy_daemon_not_replaced(tmp_path, monkeypatch):
    """A connected-but-unresponsive daemon (e.g. mid cold model load, serial
    loop busy) is BUSY, not dead: the client must time out and fall back —
    never unlink the live socket or spawn a duplicate daemon."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.delenv("REFLECT_NO_DAEMON", raising=False)
    monkeypatch.setenv("REFLECT_DAEMON_TIMEOUT", "1")
    sp = model_daemon.socket_path()
    busy = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    busy.bind(str(sp))
    busy.listen(4)  # accepts connections into the backlog, never replies
    ino_before = os.stat(sp).st_ino
    try:
        assert model_daemon.daemon_embed(["x"]) is None  # times out → fallback
        assert sp.exists(), "client unlinked a live (busy) daemon's socket"
        assert os.stat(sp).st_ino == ino_before, (
            "busy daemon's socket was replaced by a duplicate spawn"
        )
    finally:
        busy.close()
        try:
            sp.unlink()
        except OSError:
            pass


def _spawn_serve(tmp_path, idle: str) -> subprocess.Popen:
    env = {**os.environ, "TMPDIR": str(tmp_path), "REFLECT_IDLE_TIMEOUT": idle}
    env.pop("REFLECT_NO_DAEMON", None)
    return subprocess.Popen(
        [sys.executable, "-c", "from reflect_kb.model_daemon import serve; serve()"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _wait_ping(timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if model_daemon._request({"op": "ping"}, timeout=2.0):
            return
        time.sleep(0.1)
    raise AssertionError("daemon never answered ping")


@pytest.fixture()
def serve_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.delenv("REFLECT_NO_DAEMON", raising=False)
    procs: list[subprocess.Popen] = []
    yield tmp_path, procs
    for p in procs:
        if p.poll() is None:
            p.terminate()
            p.wait(timeout=10)


def test_second_daemon_exits_first_keeps_serving(serve_env):
    """The per-key daemon lock makes serve() a singleton: a second start
    exits at once and leaves the first one's socket and service intact."""
    tmp_path, procs = serve_env
    first = _spawn_serve(tmp_path, "120")
    procs.append(first)
    _wait_ping()
    ino = os.stat(model_daemon.socket_path()).st_ino

    second = _spawn_serve(tmp_path, "120")
    procs.append(second)
    assert second.wait(timeout=10) == 0

    assert first.poll() is None
    assert os.stat(model_daemon.socket_path()).st_ino == ino
    assert model_daemon._request({"op": "ping"}, timeout=2.0)


def test_client_does_not_replace_busy_daemon(serve_env, monkeypatch):
    """A daemon that holds the lock but can't accept (backlog full: connect()
    times out) is busy, not dead: the client waits then falls back, without
    unlinking its socket or spawning a second daemon."""
    import fcntl

    monkeypatch.setattr(model_daemon, "_DAEMON_DISABLED", False)
    monkeypatch.setattr(model_daemon, "_SPAWN_WAIT_S", 1.0)
    monkeypatch.setattr(model_daemon, "_CONNECT_TIMEOUT_S", 0.3)
    spawned: list = []
    monkeypatch.setattr(
        model_daemon.subprocess, "Popen", lambda *a, **k: spawned.append(a)
    )

    lock = open(model_daemon._runtime_path(".daemonlock"), "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    sp = model_daemon.socket_path()
    busy = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    busy.bind(str(sp))
    busy.listen(1)  # never accepts
    fillers = []
    try:
        for _ in range(1024):  # fill the backlog until connect() stops succeeding
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.setblocking(False)
            fillers.append(c)
            try:
                c.connect(str(sp))
            except (BlockingIOError, ConnectionRefusedError):  # Linux / BSD
                break
        else:
            raise AssertionError("backlog never filled in 1024 connects")
        assert not model_daemon._connectable(), "precondition: daemon looks dead"
        ino = os.stat(sp).st_ino

        assert model_daemon._ensure_daemon() is False  # waited, then fell back
        assert spawned == [], "client spawned a second daemon over a busy one"
        assert os.stat(sp).st_ino == ino, "client replaced the busy daemon's socket"
    finally:
        for c in fillers:
            c.close()
        busy.close()
        lock.close()


def test_parallel_cold_clients_spawn_one_daemon(serve_env, monkeypatch):
    """N clients racing a cold start spawn exactly one daemon: the spawn lock
    stays held until the child owns the daemon lock, so a late client sees a
    running daemon instead of spawning its own."""
    import threading

    monkeypatch.setattr(model_daemon, "_DAEMON_DISABLED", False)
    monkeypatch.setenv("REFLECT_IDLE_TIMEOUT", "120")
    real_popen = subprocess.Popen
    spawned: list = []

    def spy(*a, **k):
        spawned.append(a)
        return real_popen(*a, **k)

    monkeypatch.setattr(model_daemon.subprocess, "Popen", spy)

    n = 16
    barrier = threading.Barrier(n)
    results: list = []

    def client():
        barrier.wait()
        results.append(model_daemon._ensure_daemon())

    threads = [threading.Thread(target=client) for _ in range(n)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert len(results) == n and all(results), results
        assert len(spawned) == 1, f"{len(spawned)} daemons spawned for {n} clients"
    finally:
        model_daemon._request({"op": "shutdown"}, timeout=5.0)


def test_idle_exit_waits_for_in_flight_request(serve_env):
    """A request that outlasts the idle limit still gets its reply: the
    watchdog skips idle exit while a handler is running."""
    tmp_path, procs = serve_env
    src = (
        "import time\n"
        "from reflect_kb import model_daemon as m\n"
        "m._Server.handle = lambda self, req: (time.sleep(4), {'ok': True})[1]\n"
        "m.serve()\n"
    )
    env = {**os.environ, "TMPDIR": str(tmp_path), "REFLECT_IDLE_TIMEOUT": "1"}
    env.pop("REFLECT_NO_DAEMON", None)
    d = subprocess.Popen([sys.executable, "-c", src], env=env)
    procs.append(d)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not model_daemon._connectable():
        time.sleep(0.1)
    assert model_daemon._request({"op": "embed", "texts": []}, timeout=20.0), (
        "daemon idled out mid-request"
    )


def test_orphaned_daemon_exits(serve_env):
    """A daemon whose socket path was unlinked (unreachable) exits on its
    own, even with idle-exit disabled."""
    tmp_path, procs = serve_env
    d = _spawn_serve(tmp_path, "0")
    procs.append(d)
    _wait_ping()
    model_daemon.socket_path().unlink()
    assert d.wait(timeout=15) == 0


@pytest.mark.parametrize("stalled_client", [False, True])
def test_idle_exit_fires_without_traffic(serve_env, stalled_client):
    """Idle exit needs no accept() activity: it fires with no traffic, and
    even while the serving thread is stuck on a client that sent nothing."""
    tmp_path, procs = serve_env
    d = _spawn_serve(tmp_path, "2")
    procs.append(d)
    _wait_ping()
    stall = None
    if stalled_client:
        stall = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stall.connect(str(model_daemon.socket_path()))  # no request line sent
    try:
        assert d.wait(timeout=20) == 0
    finally:
        if stall:
            stall.close()
    assert not model_daemon.socket_path().exists()


def test_singleflight_serializes(tmp_path):
    """Two processes taking the lock run one-after-another, not overlapped."""
    helper = (
        "import os, sys, time\n"
        f"os.environ['TMPDIR'] = {str(tmp_path)!r}\n"
        "from reflect_kb.model_daemon import acquire_singleflight\n"
        "acquire_singleflight()\n"
        "print(f'ACQ {time.time():.3f}', flush=True)\n"
        "time.sleep(float(sys.argv[1]))\n"
    )
    p1 = subprocess.Popen(
        [sys.executable, "-c", helper, "1.2"], stdout=subprocess.PIPE, text=True
    )
    # Deterministic: wait until p1 REPORTS holding the lock (no fixed sleep —
    # interpreter startup time on a loaded box must not skew the test).
    acq1 = float(p1.stdout.readline().split()[1])
    p2 = subprocess.Popen(
        [sys.executable, "-c", helper, "0.0"], stdout=subprocess.PIPE, text=True
    )
    p1.wait(timeout=30)
    out2 = p2.communicate(timeout=30)[0]
    acq2 = float([l for l in out2.splitlines() if l.startswith("ACQ")][0].split()[1])
    held_until = acq1 + 1.2  # p1 sleeps 1.2s after acquiring
    assert acq2 >= held_until - 0.1, (
        f"p2 acquired at {acq2:.3f}, while p1 held until {held_until:.3f}"
    )


# ---------------------------------------------------------------------------
# Model-backed gate tests ([graph] extra required)
# ---------------------------------------------------------------------------


@needs_models
def test_gate_warm_latency_and_parity(isolated_daemon_env):
    texts = ["the cat sat on the mat", "torch cold boots are expensive"]

    # First call may spawn the daemon and cold-load the model.
    warm = model_daemon.daemon_embed(texts)
    assert warm is not None, "daemon did not come up"
    assert len(warm) == 2 and len(warm[0]) > 0

    # GATE 1: warm round-trip <500ms.
    start = time.monotonic()
    again = model_daemon.daemon_embed(texts)
    elapsed = time.monotonic() - start
    assert again is not None
    assert elapsed < 0.5, f"warm daemon embed took {elapsed:.3f}s (gate: <0.5s)"

    # GATE 3a (parity): daemon vectors == in-proc vectors.
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(model_daemon.EMBEDDING_MODEL_NAME)
    local = model.encode(
        [t[:2000] for t in texts], normalize_embeddings=True
    )
    for dv, lv in zip(again, local):
        assert len(dv) == len(lv)
        for a, b in zip(dv, lv):
            assert abs(a - b) < 1e-5

    # GATE 3b: kill the daemon → client cleanly reports None (callers fall
    # back in-proc); a fresh call auto-respawns.
    assert model_daemon._request({"op": "shutdown"}, timeout=5.0)
    time.sleep(0.3)
    assert model_daemon._request({"op": "ping"}, timeout=1.0) is None
    respawned = model_daemon.daemon_embed(["respawn probe"])
    assert respawned is not None, "auto-respawn after daemon death failed"


@needs_models
def test_gate_rerank_parity(isolated_daemon_env):
    query = "how to cap RAM usage"
    texts = ["use a persistent daemon", "cats are fluffy", "flock the loaders"]

    scores = model_daemon.daemon_rerank(query, texts)
    assert scores is not None and len(scores) == 3

    # In-proc scores with the daemon disabled must match.
    os.environ["REFLECT_NO_DAEMON"] = "1"
    try:
        from reflect_kb.recall.cross_encoder import CrossEncoderReranker

        local = CrossEncoderReranker().score(query, texts)
    finally:
        os.environ.pop("REFLECT_NO_DAEMON", None)
    for a, b in zip(scores, local):
        assert abs(a - b) < 1e-4


@needs_models
def test_gate_ram_cap_parallel(isolated_daemon_env):
    """GATE 2: 4 parallel embed clients share ONE model daemon — total RSS of
    (4 clients + daemon) stays far under 4 cold boots (~14 GB)."""
    model_daemon.daemon_embed(["warmup"])  # daemon up + model loaded

    client_src = (
        "from reflect_kb.model_daemon import daemon_embed\n"
        "import os, sys\n"
        "v = daemon_embed(['parallel client %s payload' % sys.argv[1]])\n"
        "assert v is not None and len(v[0]) > 0\n"
        "print(os.getpid(), flush=True)\n"
        "import time; time.sleep(3)\n"  # stay alive for the RSS sample
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", client_src, str(i)],
            stdout=subprocess.PIPE,
            text=True,
        )
        for i in range(4)
    ]
    pids = [int(p.stdout.readline().strip()) for p in procs]

    daemon_pid = _daemon_pid(isolated_daemon_env)
    sampled = pids + ([daemon_pid] if daemon_pid else [])
    total_kb = sum(_rss_kb(pid) for pid in sampled)
    for p in procs:
        p.wait(timeout=30)

    total_gb = total_kb / 1024 / 1024
    assert daemon_pid is not None, "daemon pid not found via lsof"
    assert total_gb < 4.5, (
        f"total RSS {total_gb:.2f} GB across 4 clients + daemon "
        f"(gate: <4.5 GB; 4 cold boots would be ~14 GB)"
    )
    # And the clients themselves must be lightweight (no torch loaded).
    for pid in pids:
        client_gb = _rss_kb(pid) / 1024 / 1024
        assert client_gb < 0.5, f"client {pid} RSS {client_gb:.2f} GB — loaded torch?"


@needs_models
def test_idle_timeout_exits(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("REFLECT_IDLE_TIMEOUT", "2")
    monkeypatch.delenv("REFLECT_NO_DAEMON", raising=False)
    assert model_daemon._ensure_daemon()
    sp = model_daemon.socket_path()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and sp.exists():
        time.sleep(0.5)
    assert not sp.exists(), "daemon did not idle out and unlink its socket"
    assert model_daemon._request({"op": "ping"}, timeout=1.0) is None
