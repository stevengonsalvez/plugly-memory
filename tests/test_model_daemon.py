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
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import procgroup
import pytest

from reflect_kb import model_daemon

HAS_ST = importlib.util.find_spec("sentence_transformers") is not None
needs_models = pytest.mark.skipif(
    not HAS_ST, reason="sentence-transformers not installed (slim build)"
)


@pytest.fixture()
def tmp_path(tmp_path_factory):
    """A SHORT private dir (shadows the per-test one): the runtime dir adds
    ~30 bytes and sun_path is capped near 100, so a long pytest path would
    push every socket into the shared /tmp fallback."""
    return tmp_path_factory.mktemp("d")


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
    return procgroup.spawn(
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
        procgroup.reap(p)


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


def test_orphaned_daemon_exits(serve_env):
    """A daemon whose socket path was unlinked (unreachable) exits on its
    own, even with idle-exit disabled."""
    tmp_path, procs = serve_env
    d = _spawn_serve(tmp_path, "0")
    procs.append(d)
    _wait_ping()
    model_daemon.socket_path().unlink()
    assert d.wait(timeout=15) == 0


def test_idle_exit_fires_while_serving_thread_is_stalled(serve_env):
    """Idle exit needs no accept()/handler progress: it fires even while the
    serving thread is stuck on a client that connected and sent nothing."""
    tmp_path, procs = serve_env
    d = _spawn_serve(tmp_path, "2")
    procs.append(d)
    _wait_ping()
    stall = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stall.connect(str(model_daemon.socket_path()))  # no request line sent
    try:
        assert d.wait(timeout=20) == 0
    finally:
        stall.close()
    assert not model_daemon.socket_path().exists()


# ---------------------------------------------------------------------------
# Forced-interleaving tests. Each pins one race with events/gates instead of
# hoping the scheduler lands in the window; each fails on 8bc9a6f.
# ---------------------------------------------------------------------------


def _try_flock(path: Path, hold: bool = False):
    """Non-blocking exclusive flock. Returns the open file when ``hold``
    (caller closes it), True/False otherwise."""
    import fcntl

    fd = open(path, "a")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fd.close()
        return False
    if hold:
        return fd
    fd.close()
    return True


def _poll(cond, timeout: float) -> bool:
    """Wait for a condition that is expected to BECOME true (bounded)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _spawn_script(tmp_path, src: str, idle: str = "120", **extra_env) -> subprocess.Popen:
    env = {**os.environ, "TMPDIR": str(tmp_path), "REFLECT_IDLE_TIMEOUT": idle, **extra_env}
    env.pop("REFLECT_NO_DAEMON", None)
    return procgroup.spawn(
        [sys.executable, "-c", src],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        text=True,
    )


class _FakeSpawner:
    """Stands in for subprocess.Popen: a 'child' thread that starts only when
    the test opens ``gate``, then takes the real daemon lock, binds the real
    socket and acknowledges over the pass_fds pipe, as serve() does."""

    def __init__(self):
        self.popens: list = []
        self.procs: list = []
        self.popened = threading.Event()
        self.gate = threading.Event()
        self._held: list = []

    def __call__(self, args, **kw):
        self.popens.append(args)
        fds = kw.get("pass_fds") or ()
        ack = os.dup(fds[0]) if fds else None  # parent closes its own copy
        proc = _FakeProc()
        self.procs.append(proc)
        threading.Thread(target=self._child, args=(proc, ack), daemon=True).start()
        self.popened.set()
        return proc

    def _child(self, proc, ack):
        self.gate.wait()
        # The real lock call, with its retries: another client's momentary
        # probe of .daemonlock must not make this child lose the lock.
        if not proc.killed and model_daemon._take_daemon_lock():
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(model_daemon.socket_path()))
            srv.listen(4)
            self._held.append(srv)
            if ack is not None:
                os.write(ack, b"1")
        if ack is not None:
            os.close(ack)  # no byte + EOF = "I do not own the lock"

    def close(self):
        self.gate.set()
        for h in self._held:
            h.close()
        if model_daemon._DAEMON_LOCK_FD is not None:  # the fake child's lock
            model_daemon._DAEMON_LOCK_FD.close()
            model_daemon._DAEMON_LOCK_FD = None


class _FakeProc:
    returncode = 0

    def __init__(self):
        self.killed = False

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0


@pytest.fixture()
def spawner(serve_env, monkeypatch):
    monkeypatch.setattr(model_daemon, "_DAEMON_DISABLED", False)
    fake = _FakeSpawner()
    monkeypatch.setattr(model_daemon.subprocess, "Popen", fake)
    yield fake
    fake.close()


def test_probe_cannot_release_spawn_lock_before_child_owns_daemon_lock(spawner):
    """Another client's liveness probe briefly holds .daemonlock while our
    spawned child has not started yet. The spawn lock must stay held until
    the child acknowledges: at 8bc9a6f the probe fooled the spawner into
    releasing it, and the next client spawned a second daemon."""
    results: list = []
    clients = [
        threading.Thread(target=lambda: results.append(model_daemon._ensure_daemon()))
        for _ in range(2)
    ]
    clients[0].start()
    assert spawner.popened.wait(5), "client never spawned"

    probe = _try_flock(model_daemon._runtime_path(".daemonlock"), hold=True)
    assert probe, "probe could not take the daemon lock"
    try:
        # Give the spawner every chance to (wrongly) hand off while the probe
        # lock is held: success means the spawn lock was released early.
        released_early = _poll(
            lambda: _try_flock(model_daemon._runtime_path(".spawnlock")), 1.0
        )
    finally:
        probe.close()
    assert not released_early, "spawn lock released before the child owned the daemon lock"

    clients[1].start()  # a late client, with no daemon visible yet
    spawner.gate.set()  # now the child starts, takes the lock, acks
    for t in clients:
        t.join(timeout=30)
    assert results == [True, True], results
    assert len(spawner.popens) == 1, f"{len(spawner.popens)} daemons spawned"


def test_silent_child_is_reaped_and_spawn_lock_released(spawner, monkeypatch):
    """A child that never acknowledges is killed, the spawn lock is freed and
    the client falls back in-proc (and backs off)."""
    monkeypatch.setattr(model_daemon, "_SPAWN_HANDOFF_S", 0.3)
    monkeypatch.setattr(model_daemon, "_SPAWN_WAIT_S", 1.0)
    assert model_daemon._ensure_daemon() is False
    assert len(spawner.procs) == 1 and spawner.procs[0].killed, "child not reaped"
    assert _try_flock(model_daemon._runtime_path(".spawnlock")), "spawn lock leaked"
    assert model_daemon._CLIENT_RETRY_AT > time.monotonic()


def test_connect_wait_reenters_startup_when_daemon_lock_clears(spawner, monkeypatch):
    """The lock owner exits while a client waits: the client must start a
    replacement then, not wait out the deadline on a daemon that is gone."""
    monkeypatch.setattr(model_daemon, "_SPAWN_WAIT_S", 2.0)
    spawner.gate.set()  # a spawned child starts at once
    dying = _try_flock(model_daemon._runtime_path(".daemonlock"), hold=True)
    assert dying
    seen_held = threading.Event()
    real = model_daemon._daemon_running
    client_thread: list = []

    def spy():
        r = real()
        if r and threading.current_thread() is client_thread[0]:
            seen_held.set()
        return r

    monkeypatch.setattr(model_daemon, "_daemon_running", spy)
    results: list = []
    t = threading.Thread(target=lambda: results.append(model_daemon._ensure_daemon()))
    client_thread.append(t)
    t.start()
    try:
        assert seen_held.wait(5), "client never saw the held lock"
    finally:
        dying.close()  # the daemon exits
    assert spawner.popened.wait(4), "client kept waiting on a daemon that exited"
    t.join(timeout=30)
    assert results == [True]


def test_idle_exit_refuses_requests_after_the_decision(serve_env):
    """Idle/admission interleaving, forced: the watchdog has decided to exit
    but the process is still alive and accepting (held at the unlink step).
    A request arriving now must be refused, never started. At 8bc9a6f the
    decision was not atomic with admission, so the handler started and the
    process then died under it."""
    tmp_path, procs = serve_env
    g = {n: str(tmp_path / n) for n in ("decided", "go", "handling", "release")}
    src = f"""
import os, time
from reflect_kb import model_daemon as m
m._WATCH_INTERVAL_S = 0.05
G = {g!r}
def wait_for(name):
    while not os.path.exists(G[name]):
        time.sleep(0.01)
real_unlink = m._unlink_if_owned
def gated_unlink(sp, ino):
    open(G["decided"], "w").close()
    wait_for("go")
    real_unlink(sp, ino)
m._unlink_if_owned = gated_unlink
def handle(self, req):
    open(G["handling"], "w").close()
    wait_for("release")
    return {{"ok": True}}
m._Server.handle = handle
m.serve()
"""
    d = _spawn_script(tmp_path, src, idle="1")
    procs.append(d)
    result: list = []
    client = None
    try:
        assert _poll(lambda: os.path.exists(g["decided"]), 20), "idle exit never decided"
        client = threading.Thread(
            target=lambda: result.append(model_daemon._request({"op": "ping"}, timeout=15))
        )
        client.start()
        _poll(lambda: os.path.exists(g["handling"]) or bool(result), 10)
        assert not os.path.exists(g["handling"]), "request admitted after idle exit was decided"
        assert result == [None], "refused request should drop the connection"
    finally:
        for n in ("go", "release"):
            open(g[n], "w").close()
        if client:
            client.join(timeout=15)
    assert d.wait(timeout=15) == 0


def test_watchdog_never_exits_while_a_request_is_admitted():
    st = model_daemon._Server()
    t0 = st.last_used
    assert st.begin()
    assert not st.decide_exit(10, False, now=t0 + 10_000), "watchdog killed an admitted request"
    st.end()
    assert st.decide_exit(10, False, now=st.last_used + 11)
    assert not st.begin(), "admission stays closed once the exit is decided"


def _serve_return_script(mode: str) -> str:
    return f"""
import fcntl, threading, time
from reflect_kb import model_daemon as m
m._WATCH_INTERVAL_S = 0.05
if {mode!r} == "bindfail":
    m.socket_path().mkdir()  # bind cannot succeed
m.serve()
print("returned", flush=True)
time.sleep(1.0)  # an unstopped watchdog would exit the process in here
fd = open(m._runtime_path(".daemonlock"), "a")
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    free = True
except BlockingIOError:
    free = False
print("alive", free, [t.name for t in threading.enumerate() if "watchdog" in t.name], flush=True)
"""


@pytest.mark.parametrize("mode", ["shutdown", "bindfail"])
def test_serve_return_stops_watchdog_and_releases_lock(serve_env, mode):
    """serve() returning in a surviving process (shutdown op, bind failure)
    must leave no watchdog behind to exit the caller, and must free the
    daemon lock."""
    tmp_path, procs = serve_env
    d = _spawn_script(tmp_path, _serve_return_script(mode))
    procs.append(d)
    if mode == "shutdown":
        _wait_ping()
        assert model_daemon._request({"op": "shutdown"}, timeout=5.0)
    out, _ = d.communicate(timeout=30)
    assert out.split() == ["returned", "alive", "True", "[]"], out
    assert d.returncode == 0


def test_flock_failure_means_no_daemon(serve_env, monkeypatch):
    """No lockless fallback. A daemon whose flock fails refuses to start; a
    client whose flock fails runs in-proc and spawns nothing."""
    tmp_path, procs = serve_env
    src = """
import errno, fcntl
def no_flock(*a, **k):
    raise OSError(errno.ENOLCK, "no locks")
fcntl.flock = no_flock
from reflect_kb import model_daemon as m
m.serve()
"""
    d = _spawn_script(tmp_path, src)
    procs.append(d)
    assert d.wait(timeout=10) == 0, "daemon kept serving without the singleton lock"
    assert not model_daemon.socket_path().exists()

    import errno
    import fcntl

    def no_flock(*a, **k):
        raise OSError(errno.ENOLCK, "no locks")

    spawned: list = []
    monkeypatch.setattr(fcntl, "flock", no_flock)
    monkeypatch.setattr(model_daemon, "_DAEMON_DISABLED", False)
    monkeypatch.setattr(model_daemon.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    assert model_daemon._ensure_daemon() is False
    assert spawned == []


def test_legacy_socket_path_is_fenced_off(serve_env):
    """Pre-lock daemons and clients use the unversioned socket name. This
    code must neither talk to such a daemon nor touch its socket."""
    tmp_path, procs = serve_env
    legacy = tmp_path / f"reflect-md-{model_daemon._key()}.sock"
    assert legacy != model_daemon.socket_path()
    old_daemon = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old_daemon.bind(str(legacy))
    old_daemon.listen(4)

    def answer():
        while True:
            try:
                c, _ = old_daemon.accept()
            except OSError:
                return
            with c:
                c.makefile("rwb").readline()
                c.sendall(b'{"ok": true}\n')

    threading.Thread(target=answer, daemon=True).start()
    ino = os.stat(legacy).st_ino
    try:
        assert model_daemon._request({"op": "ping"}, timeout=2.0) is None, (
            "client talked to a legacy daemon's socket"
        )
        d = _spawn_serve(tmp_path, "120")
        procs.append(d)
        _wait_ping()
        assert model_daemon._request({"op": "shutdown"}, timeout=5.0)
        assert d.wait(timeout=10) == 0
        assert os.stat(legacy).st_ino == ino, "new daemon replaced a legacy socket"
    finally:
        old_daemon.close()


# ---------------------------------------------------------------------------
# Round 3: runtime dir, peer uid, deadline reply, orphan evidence, path bytes,
# spawn-lock deadline.
# ---------------------------------------------------------------------------


def _listener(path) -> socket.socket:
    """A fake daemon: answers every request with {"ok": true}."""
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.listen(8)

    def answer():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            try:
                with c:
                    c.makefile("rwb").readline()
                    c.sendall(b'{"ok": true}\n')
            except OSError:  # a liveness probe hung up without a request
                pass

    threading.Thread(target=answer, daemon=True).start()
    return srv


def test_runtime_dir_is_private_and_owned(serve_env):
    tmp_path, _ = serve_env
    sp = model_daemon.socket_path()
    d = sp.parent
    assert d == tmp_path / f"reflect-md-{os.getuid()}"
    st = os.lstat(d)
    assert st.st_uid == os.getuid() and (st.st_mode & 0o777) == 0o700
    assert model_daemon._runtime_path(".daemonlock").parent == d


@pytest.mark.parametrize("kind", ["loose_mode", "mode_0500", "symlink"])
def test_unsafe_runtime_dir_disables_the_daemon(serve_env, monkeypatch, kind):
    """A runtime dir that is not our own 0700 directory (planted, loosened or
    a symlink) means no socket, no locks and no daemon: callers run in-proc.
    At 39fa155 the files lived in shared TMPDIR with no such check."""
    tmp_path, _ = serve_env
    d = tmp_path / f"reflect-md-{os.getuid()}"
    if kind in ("loose_mode", "mode_0500"):  # anything but exactly 0700
        d.mkdir()
        d.chmod(0o755 if kind == "loose_mode" else 0o500)
    else:
        target = tmp_path / "elsewhere"
        target.mkdir(mode=0o700)
        d.symlink_to(target)
    with pytest.raises(OSError):
        model_daemon.socket_path()
    assert model_daemon._request({"op": "ping"}, timeout=1.0) is None
    spawned: list = []
    monkeypatch.setattr(model_daemon, "_DAEMON_DISABLED", False)
    monkeypatch.setattr(model_daemon.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    assert model_daemon._ensure_daemon() is False
    assert spawned == []


def test_listener_with_foreign_peer_uid_is_not_trusted(serve_env, monkeypatch):
    """Whatever answers on the socket path is only trusted if its uid is
    ours. Forced by reporting a foreign uid for a listener that would
    otherwise answer."""
    srv = _listener(model_daemon.socket_path())
    try:
        assert model_daemon._request({"op": "ping"}, timeout=2.0)  # baseline: it answers
        assert model_daemon._connectable()
        monkeypatch.setattr(model_daemon, "_peer_uid", lambda sock: os.getuid() + 1, raising=False)
        assert model_daemon._request({"op": "ping"}, timeout=2.0) is None
        assert not model_daemon._connectable()
    finally:
        srv.close()


def test_unreadable_peer_uid_is_rejected(serve_env, monkeypatch):
    """Fails closed: if the credential query fails, nothing is sent."""
    srv = _listener(model_daemon.socket_path())
    try:
        monkeypatch.setattr(model_daemon, "_peer_uid", lambda sock: None, raising=False)
        assert model_daemon._request({"op": "ping"}, timeout=2.0) is None
        assert not model_daemon._connectable()
    finally:
        srv.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="SO_PEERCRED")
def test_peer_uid_decodes_unsigned_uids():
    class Sock:
        def getsockopt(self, *a):
            return struct.pack("iII", 1234, 3_000_000_000, 5)  # uid above INT32_MAX

    assert model_daemon._peer_uid(Sock()) == 3_000_000_000


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="SO_PEERCRED")
def test_peer_uid_reports_our_uid():
    a, b = socket.socketpair()
    with a, b:
        assert model_daemon._peer_uid(a) == os.getuid()


def test_socket_path_limit_counts_bytes(serve_env, monkeypatch):
    """sun_path is a byte limit: a TMPDIR short in characters but long in
    UTF-8 must fall back to /tmp instead of overflowing it."""
    monkeypatch.setenv("TMPDIR", "/tmp/" + "é" * 35)  # ~40 chars, ~75 bytes
    sp = model_daemon.socket_path()
    assert len(os.fsencode(sp)) <= 100, f"{len(os.fsencode(sp))} bytes: {sp}"
    assert str(sp).startswith("/tmp/reflect-md-")


def test_spawn_lock_wait_respects_the_startup_deadline(serve_env, monkeypatch):
    """Another client sits on the spawn lock: this one must give up at its
    startup deadline and run in-proc, not block on flock until the holder
    lets go."""
    monkeypatch.setattr(model_daemon, "_DAEMON_DISABLED", False)
    monkeypatch.setattr(model_daemon, "_SPAWN_WAIT_S", 0.5)
    spawned: list = []
    monkeypatch.setattr(model_daemon.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    held = _try_flock(model_daemon._runtime_path(".spawnlock"), hold=True)
    assert held
    done = threading.Event()
    result: list = []

    def client():
        result.append(model_daemon._ensure_daemon())
        done.set()

    t = threading.Thread(target=client)
    t.start()
    try:
        finished = done.wait(5)
    finally:
        held.close()
        t.join(timeout=15)
    assert finished, "client blocked past its startup deadline on the spawn lock"
    assert result == [False] and spawned == []


def _raw_request(payload: dict, timeout: float):
    """Like _request but returns the reply even when it is not ok."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(model_daemon.socket_path()))
        f = sock.makefile("rwb")
        f.write(json.dumps(payload).encode() + b"\n")
        f.flush()
        line = f.readline()
    return json.loads(line) if line else None


@pytest.mark.parametrize("client", ["waits", "hangs_up"])
def test_runaway_request_gets_a_deadline_and_the_daemon_stops(serve_env, client):
    """A request past the client's own timeout is answered with a deadline
    error (or, if the client hung up, the write fails) and either way the
    daemon stops while the handler is STILL wedged. At 220f2cd a failed reply
    write skipped the stop, leaving admission open beside the abandoned
    handler."""
    tmp_path, procs = serve_env
    release = tmp_path / "release"
    src = f"""
import os, time
from reflect_kb import model_daemon as m
def handle(self, req):
    while not os.path.exists({str(release)!r}):
        time.sleep(0.01)
    return {{"ok": True}}
m._Server.handle = handle
m.serve()
"""
    d = _spawn_script(tmp_path, src, REFLECT_DAEMON_TIMEOUT="2")
    procs.append(d)
    try:
        assert _poll(model_daemon._connectable, 15), "daemon never came up"
        if client == "waits":
            reply = _raw_request({"op": "embed", "texts": []}, timeout=20)
            assert reply == {"ok": False, "error": "deadline exceeded"}, reply
        else:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.connect(str(model_daemon.socket_path()))
                sock.sendall(b'{"op": "embed", "texts": []}\n')
            # socket closed: the deadline reply has nowhere to go
        assert d.wait(timeout=20) == 0, "daemon kept running with a wedged handler"
    finally:
        release.touch()


def test_orphaned_daemon_drains_its_admitted_request(serve_env):
    """The socket path is lost while a request is in flight. The daemon must
    close admission and let that request reach its reply, not os._exit under
    it. Forced with gates: the exit verdict is recorded while the handler is
    still blocked, then the handler is released."""
    tmp_path, procs = serve_env
    g = {n: str(tmp_path / n) for n in ("verdict", "handling", "release")}
    src = f"""
import os, time
from reflect_kb import model_daemon as m
m._WATCH_INTERVAL_S = 0.05
G = {g!r}
real = m._Server.decide_exit
def decide(self, *a, **k):
    v = real(self, *a, **k)
    if v:
        with open(G["verdict"], "w") as f:
            f.write(str(v))
    return v
m._Server.decide_exit = decide
def handle(self, req):
    open(G["handling"], "w").close()
    while not os.path.exists(G["release"]):
        time.sleep(0.01)
    return {{"ok": True}}
m._Server.handle = handle
m.serve()
"""
    d = _spawn_script(tmp_path, src, idle="0")
    procs.append(d)
    result: list = []
    client = None
    try:
        assert _poll(model_daemon._connectable, 15), "daemon never came up"
        client = threading.Thread(
            target=lambda: result.append(model_daemon._request({"op": "embed", "texts": []}, 30))
        )
        client.start()
        assert _poll(lambda: os.path.exists(g["handling"]), 10), "request never admitted"
        model_daemon.socket_path().unlink()  # orphan the daemon mid-request
        assert _poll(lambda: os.path.exists(g["verdict"]), 10), "orphan never detected"
        assert open(g["verdict"]).read() == "drain"
    finally:
        open(g["release"], "w").close()
        if client:
            client.join(timeout=20)
    assert result and result[0] and result[0]["ok"], "admitted request lost its reply"
    assert d.wait(timeout=15) == 0


def test_orphan_exit_needs_evidence_not_a_stat_error(serve_env):
    """A stat() error that is not 'path gone' (EACCES, EIO ...) must not kill
    a reachable daemon. Forced: stat on the socket path fails with EACCES;
    the daemon must outlive several watchdog ticks and keep answering."""
    tmp_path, procs = serve_env
    flag, ticks = tmp_path / "flag", tmp_path / "ticks"
    src = f"""
import os
from reflect_kb import model_daemon as m
m._WATCH_INTERVAL_S = 0.05
sp = str(m.socket_path())
real = os.stat
def stat(p, *a, **k):
    if str(p) == sp:
        try:
            real({str(flag)!r})
        except OSError:
            pass
        else:
            with open({str(ticks)!r}, "ab") as f:
                f.write(b"x")
            raise PermissionError(13, "denied")
    return real(p, *a, **k)
os.stat = stat
m.serve()
"""
    d = _spawn_script(tmp_path, src, idle="0")
    procs.append(d)
    _wait_ping()
    flag.touch()
    # Positive wait: the watchdog hit the error on 3 separate ticks.
    assert _poll(lambda: ticks.exists() and ticks.stat().st_size >= 3, 5), (
        "the watchdog never hit the injected stat error"
    )
    assert d.poll() is None, "daemon exited on a stat() error"
    assert model_daemon._request({"op": "ping"}, timeout=5.0)



def test_replaceable_tmpdir_is_not_used(serve_env, monkeypatch):
    """A TMPDIR other users can rename things in (world-writable, not sticky)
    could have our checked runtime dir swapped for a symlink: it is skipped
    for /tmp. A sticky one (like /tmp itself) is fine."""
    tmp_path, _ = serve_env
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    monkeypatch.setenv("TMPDIR", str(shared))
    assert not str(model_daemon.socket_path()).startswith(str(shared))
    shared.chmod(0o1777)
    assert str(model_daemon.socket_path()).startswith(str(shared))


def test_symlinked_tmpdir_ancestor_is_used_resolved(serve_env, monkeypatch):
    """TMPDIR reached through a symlink: the runtime dir and every file under
    it are built from the resolved path that was validated, so re-pointing
    the symlink afterwards cannot redirect them."""
    tmp_path, _ = serve_env
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    monkeypatch.setenv("TMPDIR", str(link))
    expected = Path(os.path.realpath(real)) / f"reflect-md-{os.getuid()}"
    for suffix in (".sock", ".daemonlock", ".spawnlock"):
        assert model_daemon._runtime_path(suffix).parent == expected, suffix
    sp = model_daemon.socket_path()
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    link.unlink()
    link.symlink_to(other)  # swapped after the path was chosen
    assert sp.parent == expected and not (other / expected.name).exists()


def test_lock_files_are_not_followed_through_symlinks(spawner, monkeypatch):
    """A lock path swapped for a symlink must not be opened (and truncated)."""
    monkeypatch.setattr(model_daemon, "_SPAWN_HANDOFF_S", 0.2)
    tmp_path = Path(os.environ["TMPDIR"])
    victim = tmp_path / "victim"
    victim.write_text("precious")
    model_daemon._runtime_path(".spawnlock").symlink_to(victim)
    with pytest.raises(OSError):
        model_daemon._spawn_daemon(time.monotonic() + 2)
    assert victim.read_text() == "precious"
    model_daemon._runtime_path(".daemonlock").symlink_to(victim)
    with pytest.raises(OSError):
        model_daemon._daemon_running()
    assert victim.read_text() == "precious"


def test_all_runtime_files_share_one_directory(serve_env, monkeypatch):
    """The directory is chosen once. A TMPDIR that fits the socket path but
    not the longer lock names must not split the files across directories."""
    tmp_path, _ = serve_env
    fixed = len(f"/reflect-md-{os.getuid()}/reflect-md-") + 16 + len("-v2.sock")
    pad = 100 - len(os.fsencode(tmp_path)) - 1 - fixed  # socket path: exactly 100 bytes
    assert pad > 0
    base = tmp_path / ("y" * pad)
    base.mkdir()
    monkeypatch.setenv("TMPDIR", str(base))
    sp = model_daemon.socket_path()
    assert len(os.fsencode(sp)) == 100 and str(sp).startswith(str(base))
    assert model_daemon._runtime_path(".daemonlock").parent == sp.parent
    assert model_daemon._runtime_path(".spawnlock").parent == sp.parent


def test_single_flight_lock_keeps_its_legacy_path(monkeypatch):
    """Mixed-version hosts must agree on the model-load lock: long TMPDIRs
    fall back to /tmp (by characters) exactly as before the runtime dir."""
    long_tmp = "/tmp/" + "x" * 100
    monkeypatch.setenv("TMPDIR", long_tmp)
    lock = model_daemon._runtime_path(".lock", versioned=False)
    assert lock == Path(f"/tmp/reflect-md-{model_daemon._key()}.lock")
    monkeypatch.setenv("TMPDIR", "/tmp/short")
    assert model_daemon._runtime_path(".lock", versioned=False).parent == Path("/tmp/short")


def test_spawn_lock_is_not_taken_after_the_deadline(spawner, monkeypatch):
    """Budget already spent: no lock attempt, no child."""
    monkeypatch.setattr(model_daemon, "_SPAWN_HANDOFF_S", 0.2)
    assert model_daemon._spawn_daemon(time.monotonic() - 1) is False
    assert spawner.popens == []


def test_child_ack_wait_is_bounded_by_the_startup_budget(spawner):
    """A silent child gets what is left of the startup budget, not the full
    handoff window past it."""
    start = time.monotonic()
    assert model_daemon._spawn_daemon(start + 0.4) is False
    assert time.monotonic() - start < 2.0, "waited past the startup budget for the child"
    assert spawner.procs[0].killed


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
    p1 = procgroup.spawn(
        [sys.executable, "-c", helper, "1.2"], stdout=subprocess.PIPE, text=True
    )
    # Deterministic: wait until p1 REPORTS holding the lock (no fixed sleep —
    # interpreter startup time on a loaded box must not skew the test).
    acq1 = float(p1.stdout.readline().split()[1])
    p2 = procgroup.spawn(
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
        procgroup.spawn(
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


# ---------------------------------------------------------------------------
# mps abort + crash visibility (no real models)
# ---------------------------------------------------------------------------


@pytest.fixture()
def fake_st(monkeypatch, tmp_path):
    """Stand-in sentence_transformers that records the device each loader
    passes. No torch, no downloads."""
    import types

    seen: dict = {}

    class _Model:
        def __init__(self, name, **kw):
            seen.setdefault("calls", []).append((type(self).__name__, kw.get("device")))

    class SentenceTransformer(_Model):
        pass

    class CrossEncoder(_Model):
        pass

    mod = types.ModuleType("sentence_transformers")
    mod.SentenceTransformer = SentenceTransformer
    mod.CrossEncoder = CrossEncoder
    monkeypatch.setitem(sys.modules, "sentence_transformers", mod)
    monkeypatch.setenv("REFLECT_STATE_DIR", str(tmp_path / "state"))
    return seen


@pytest.mark.parametrize("how", ["env-mps", "darwin"])
def test_daemon_loaders_never_pick_mps(fake_st, monkeypatch, how):
    """The daemon encodes on a worker thread, where Metal aborts the process
    (rc 134, NSInvalidArgumentException in _mps_linear). Both loaders must
    pass the cpu device the helper reports for threaded-mps."""
    from reflect_kb import device

    if how == "env-mps":
        monkeypatch.setenv("REFLECT_EMBED_DEVICE", "mps")
    else:
        monkeypatch.delenv("REFLECT_EMBED_DEVICE", raising=False)
        monkeypatch.setattr(device.sys, "platform", "darwin")
    srv = model_daemon._Server()
    srv._load_embedder()
    srv._load_reranker()
    assert fake_st["calls"] == [
        ("SentenceTransformer", "cpu"),
        ("CrossEncoder", "cpu"),
    ]


@pytest.mark.parametrize(
    ("env", "want"), [(None, None), ("cuda", "cuda")], ids=["library-default", "env-cuda"]
)
def test_linux_loaders_keep_cuda_choice(fake_st, monkeypatch, env, want):
    """Off macOS nothing is forced to cpu: the loaders hand the library its own
    pick (None: CUDA when present) or the user's explicit device."""
    from reflect_kb import device

    monkeypatch.setattr(device.sys, "platform", "linux")
    if env:
        monkeypatch.setenv("REFLECT_EMBED_DEVICE", env)
    else:
        monkeypatch.delenv("REFLECT_EMBED_DEVICE", raising=False)
    srv = model_daemon._Server()
    srv._load_embedder()
    srv._load_reranker()
    assert fake_st["calls"] == [("SentenceTransformer", want), ("CrossEncoder", want)]


class _LogWritingSpawner(_FakeSpawner):
    """Fake Popen whose 'child' writes to whatever stderr it was handed."""

    def __call__(self, args, **kw):
        err = kw["stderr"]
        assert err != subprocess.DEVNULL, "daemon stderr is discarded"
        os.write(err, b"Abort trap: 6 boom\n")
        return super().__call__(args, **kw)


def test_daemon_stderr_lands_in_private_bounded_log(serve_env, monkeypatch):
    log = model_daemon._runtime_path(".log")
    log.write_bytes(b"x" * (model_daemon._LOG_MAX_BYTES + 1))  # stale, oversized
    fake = _LogWritingSpawner()
    monkeypatch.setattr(model_daemon.subprocess, "Popen", fake)
    monkeypatch.setattr(model_daemon, "_SPAWN_HANDOFF_S", 0.3)
    try:
        model_daemon._spawn_daemon(time.monotonic() + 1.0)
    finally:
        fake.close()
    assert log.read_bytes() == b"Abort trap: 6 boom\n"  # truncated, then written
    assert stat.S_IMODE(log.stat().st_mode) == 0o600


# ---- daemon log: safe open, bytes capped while running ----------------------


def test_log_with_a_second_hard_link_is_refused(serve_env):
    log = model_daemon._runtime_path(".log")
    other = log.parent / "elsewhere"
    other.write_bytes(b"y" * (model_daemon._LOG_MAX_BYTES + 5))
    other.chmod(0o644)
    os.link(other, log)
    assert model_daemon._open_daemon_log() == subprocess.DEVNULL
    assert other.stat().st_size == model_daemon._LOG_MAX_BYTES + 5  # not truncated
    assert stat.S_IMODE(other.stat().st_mode) == 0o644  # not chmodded


def test_log_that_is_a_fifo_is_refused_without_blocking(serve_env):
    log = model_daemon._runtime_path(".log")
    os.mkfifo(log)
    start = time.monotonic()
    assert model_daemon._open_daemon_log() == subprocess.DEVNULL
    assert time.monotonic() - start < 2.0


def test_log_that_is_a_symlink_is_refused(serve_env):
    log = model_daemon._runtime_path(".log")
    target = log.parent / "target"
    target.write_bytes(b"keep")
    log.symlink_to(target)
    assert model_daemon._open_daemon_log() == subprocess.DEVNULL
    assert target.read_bytes() == b"keep"


def test_stderr_writer_stops_at_the_cap_and_keeps_draining(tmp_path):
    """One writer pushing far past 64 KiB leaves the log at exactly the cap and
    is never blocked by the pipe filling up."""
    log = tmp_path / "daemon.log"
    src = (
        "import os, sys\n"
        "from reflect_kb import model_daemon\n"
        "t = model_daemon._cap_stderr()\n"
        "assert t is not None\n"
        "sys.stderr.write('a' * 300000)\n"  # one writer, >4x the cap
        "sys.stderr.flush()\n"
        "os.write(2, b'b' * 100000)\n"
        "os.close(2)\n"
        "t.join(timeout=20)\n"
        "assert not t.is_alive()\n"
    )
    with open(log, "ab") as f:
        done = procgroup.run(
            [sys.executable, "-c", src], stderr=f, timeout=60, check=False,
            capture_output=False,
        )
    assert done.returncode == 0
    assert log.stat().st_size == model_daemon._LOG_MAX_BYTES == 65536
    assert set(log.read_bytes()) == {ord("a")}  # the first bytes, not the last
