"""Persistent model daemon: load torch + the embed/rerank models once,
serve them over a unix socket.

Every ``reflect search/embed/rerank`` used to cold-boot torch and load
all-mpnet-base-v2 (+ the cross-encoder) per process — ~3.5 GB RSS and
10-30 s each, multiplied by session-start recall fan-out across parallel
claude sessions → OOM. This module fixes that:

- **Server** (:func:`serve`): binds a unix socket, lazily loads the models
  on first use, answers ``embed``/``rerank``/``ping``/``shutdown`` as
  newline-delimited JSON, exits after an idle timeout.
- **Client** (:func:`daemon_embed` / :func:`daemon_rerank`): sends the op
  directly, auto-spawning the daemon when the socket is dead. Any failure
  returns ``None`` so callers fall back to the in-process path — the daemon
  is a pure optimization, never a blocker.

Liveness is judged by the daemon lock, never by response latency: the
server is serial, so a request issued during a cold model load waits its
turn (a busy daemon must NOT be mistaken for a dead one and replaced).
A live daemon holds an exclusive flock on ``.daemonlock`` for its whole
life, so a second serve() exits at once. Only the lock holder ever binds,
unlinks or replaces the socket file. A client that finds the lock held
waits (a failed connect() from a busy daemon, e.g. full backlog, is not
death) and re-enters startup the moment the lock clears. Spawning runs
under a spawn flock that is held until the child acknowledges, over a
pipe, that it owns the daemon lock, so parallel first-use clients produce
exactly one daemon; a child that never acknowledges is killed and reaped.

The runtime files carry a protocol version (``-v2``): daemons and clients
from before the lock existed use the unversioned names, so they never
share a socket with this code and cannot bind over it. A host running
mixed versions can have one old and one new daemon; each idles out.

The daemon exits when its socket path stops resolving to the inode it
bound (orphan) or after the idle timeout, both decided by a watchdog
thread so a stuck handler can't keep it alive. Request admission and the
idle decision share one mutex, so a request is either admitted before the
decision (and then protects the daemon, for at most 10x the idle limit)
or refused after it (the client sees a dropped connection and retries).

If flock is unavailable (ENOLCK on NFS/FUSE TMPDIR, an unwritable TMPDIR)
there is no safe singleton: the daemon refuses to start and clients run
the models in-process.

State is per KEY, not per host: (uid, embed model, CE model, TMPDIR). The
models are KB-independent, so one daemon serves every KB sharing that key;
a different user, model pair or TMPDIR gets its own daemon, socket and
locks. Requests are handled serially: warm ops are ms-scale and torch
prefers one thread.
# ponytail: serial daemon; add a thread pool only if warm latency ever matters.

This module is also the single source of truth for the model names —
graph_engine and cross_encoder import them from here so the daemon key,
the client guard, and both in-process loaders can never disagree.

Env knobs:
- ``REFLECT_EMBED_MODEL``   — embedding model (default all-mpnet-base-v2).
- ``REFLECT_CE_MODEL``      — cross-encoder model (default ms-marco-MiniLM-L-6-v2).
- ``REFLECT_NO_DAEMON=1``   — skip the daemon entirely (always in-proc).
- ``REFLECT_IDLE_TIMEOUT``  — daemon idle seconds before exit (default 1800, 0 = never).
- ``REFLECT_DAEMON_TIMEOUT``— client per-request seconds (default 120; covers a
  cold model load happening inside the daemon).
"""

from __future__ import annotations

import hashlib
import json
import os
import select
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional, Sequence

from reflect_kb.identity import getenv

# Model names are read from the env ONCE, here. The embedding model is
# shared by indexing (nano-graphrag) and `reflect embed` (recall's MMR
# diversity step) — similarity must live in ONE space, so a swap (e.g.
# BAAI/bge-large-en-v1.5) requires a fresh reindex. The CE default
# (~90MB) is auto-downloaded on first use.
EMBEDDING_MODEL_NAME = getenv("REFLECT_EMBED_MODEL", "all-mpnet-base-v2")
DEFAULT_CE_MODEL = getenv(
    "REFLECT_CE_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2"
)

_SPAWN_WAIT_S = 15.0  # daemon binds before loading models, so ready is fast
_CONNECT_TIMEOUT_S = 2.0  # connect() to a bound socket is instant unless its backlog is full
_WATCH_INTERVAL_S = 1.0  # daemon watchdog: orphan + idle check period
_SPAWN_HANDOFF_S = 5.0  # a spawned child gets this long to acknowledge it owns the daemon lock
_MAX_SPAWNS = 2  # one _ensure_daemon() call starts at most this many daemons
_BUSY_CAP_FACTOR = 10  # a request holds off idle exit for at most this many idle limits
_PROTO = "v2"  # bump when the wire protocol or runtime-file layout changes
_RETRY_AFTER_S = 60.0  # client retries the daemon this long after a failed spawn/wait

# True inside the daemon process (the server reuses in-proc scoring code
# that is daemon-aware — without this it would dial its own busy socket
# and deadlock).
_DAEMON_DISABLED = False
# Client-side backoff after a failed spawn/wait: a box where the daemon
# can't run pays the spawn wait once per _RETRY_AFTER_S, not once per call.
_CLIENT_RETRY_AT = 0.0


def _env_float(name: str, default: float) -> float:
    try:
        return float(getenv(name, default))
    except ValueError:
        return default


def _key() -> str:
    """Runtime-file key: same scope for the socket, spawn lock, and
    single-flight lock so they always travel together."""
    tmpdir = os.environ.get("TMPDIR", "/tmp")
    return hashlib.sha1(
        f"{os.getuid()}|{EMBEDDING_MODEL_NAME}|{DEFAULT_CE_MODEL}|{tmpdir}".encode()
    ).hexdigest()[:16]


def _runtime_path(suffix: str, versioned: bool = True) -> Path:
    """A runtime file in TMPDIR, falling back to /tmp when TMPDIR would push
    a socket path past AF_UNIX's ~104-char sun_path limit (macOS). TMPDIR is
    part of the key, so the fallback stays collision-free per TMPDIR.

    Socket and daemon/spawn locks are versioned so pre-lock daemons and
    clients (unversioned names) can never share them. The single-flight
    load lock stays unversioned: it caps RAM across every version."""
    name = f"reflect-md-{_key()}{'-' + _PROTO if versioned else ''}{suffix}"
    candidate = Path(os.environ.get("TMPDIR", "/tmp")) / name
    if len(str(candidate)) > 100:
        candidate = Path("/tmp") / name
    return candidate


def socket_path() -> Path:
    return _runtime_path(".sock")


# ---------------------------------------------------------------------------
# Single-flight lock — caps concurrent IN-PROCESS model loads. Loading torch
# + the models costs ~3.5 GB RSS; parallel cold boots OOM the box. CLI
# fallback processes hold the lock for their lifetime (so at most one
# fallback's models are resident at a time); the daemon acquires with a
# bounded wait and releases right after loading (it IS the shared instance —
# starving it behind a long-lived fallback job would hang every client).
# ---------------------------------------------------------------------------

_SINGLEFLIGHT_FD = None


def acquire_singleflight(timeout: Optional[float] = None) -> bool:
    """Take the model-load single-flight lock.

    Blocks indefinitely by default; with ``timeout`` polls non-blocking and
    gives up after the deadline (returns False → caller proceeds uncapped).
    Idempotent; best-effort — if flock is unavailable it degrades to running
    uncapped rather than failing the command."""
    global _SINGLEFLIGHT_FD
    if _SINGLEFLIGHT_FD is not None:
        return True
    try:
        import fcntl

        fd = open(_runtime_path(".lock", versioned=False), "w")
        if timeout is None:
            fcntl.flock(fd, fcntl.LOCK_EX)  # blocks; released on process exit
        else:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        fd.close()
                        return False
                    time.sleep(0.2)
        _SINGLEFLIGHT_FD = fd
        return True
    except Exception:
        return True  # no lock available → run uncapped, don't break the command


def release_singleflight() -> None:
    """Release the lock early (on load failure, or after the daemon's
    one-time load). CLI fallback processes otherwise hold until exit."""
    global _SINGLEFLIGHT_FD
    if _SINGLEFLIGHT_FD is None:
        return
    try:
        import fcntl

        fcntl.flock(_SINGLEFLIGHT_FD, fcntl.LOCK_UN)
        _SINGLEFLIGHT_FD.close()
    except Exception:
        pass
    _SINGLEFLIGHT_FD = None


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


def _client_enabled() -> bool:
    return (
        os.name == "posix"
        and not _DAEMON_DISABLED
        and time.monotonic() >= _CLIENT_RETRY_AT
        and getenv("REFLECT_NO_DAEMON") != "1"
    )


def _request(payload: dict, timeout: float) -> Optional[dict]:
    """One JSON line out, one JSON line back. None on any failure."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(_CONNECT_TIMEOUT_S)
            sock.connect(str(socket_path()))
            sock.settimeout(timeout)  # op may wait behind a cold model load
            f = sock.makefile("rwb")
            f.write(json.dumps(payload).encode() + b"\n")
            f.flush()
            line = f.readline()
        if not line:
            return None
        resp = json.loads(line)
        return resp if isinstance(resp, dict) and resp.get("ok") else None
    except Exception:
        return None


def _connectable() -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(_CONNECT_TIMEOUT_S)
            sock.connect(str(socket_path()))
        return True
    except Exception:
        return False


def _daemon_running() -> bool:
    """True while a daemon holds the per-key daemon lock (busy is not dead)."""
    import fcntl

    with open(_runtime_path(".daemonlock"), "a") as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False  # closing fd releases our probe lock


def _await_ack(read_fd: int, proc) -> bool:
    """Wait for the spawned child to report it owns the daemon lock. A child
    that exits without reporting lost the lock to another daemon (or died);
    one that stays silent past the handoff window is killed and reaped."""
    ready, _, _ = select.select([read_fd], [], [], _SPAWN_HANDOFF_S)
    if ready and os.read(read_fd, 1) == b"1":
        return True
    if ready:  # EOF: the child is exiting
        try:
            proc.wait(timeout=_SPAWN_HANDOFF_S)
            return proc.returncode == 0  # clean exit = another daemon owns the lock
        except subprocess.TimeoutExpired:
            pass
    proc.kill()
    proc.wait()
    return False


def _spawn_daemon() -> bool:
    """Start one daemon under the spawn lock. True when a daemon owns (or is
    taking) the daemon lock afterwards; False when the child failed.

    The spawn lock stays held until the child acknowledges lock ownership
    over a pipe: released earlier, the next client sees no daemon yet and
    spawns another. Probing ``.daemonlock`` for this is unsound, because any
    other client's momentary probe holds it too."""
    import fcntl

    with open(_runtime_path(".spawnlock"), "w") as lock_fd:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        if _connectable() or _daemon_running():
            return True  # another client got there first
        read_fd, write_fd = os.pipe()
        try:
            try:
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        # Import the canonical module: `-m` would create a
                        # second module object whose lock global shadows
                        # this one's.
                        "-c",
                        "import sys; from reflect_kb.model_daemon import serve; "
                        "serve(ack_fd=int(sys.argv[1]))",
                        str(write_fd),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    pass_fds=(write_fd,),
                    start_new_session=True,  # detach: survives this CLI's exit
                )
            finally:
                os.close(write_fd)  # the child keeps its copy: EOF = child gone
            return _await_ack(read_fd, proc)
        finally:
            os.close(read_fd)


def _ensure_daemon() -> bool:
    """A connectable daemon, spawning one only if none is running.

    A daemon is alive while it holds ``.daemonlock``, whatever connect()
    says: a busy one (cold model load, full backlog) fails or times out
    connect() too. The client therefore never unlinks the socket. While the
    lock is held it waits and re-checks; the moment the lock clears (the
    daemon exited, e.g. mid-shutdown) it re-enters serialized startup
    instead of waiting out the deadline on a daemon that is gone."""
    global _CLIENT_RETRY_AT
    if not _client_enabled():
        return False
    deadline = time.monotonic() + _SPAWN_WAIT_S
    spawns = 0
    try:
        while True:
            if _connectable():
                return True
            if time.monotonic() >= deadline:
                break
            if _daemon_running():
                time.sleep(0.15)
                continue
            if spawns == _MAX_SPAWNS or not _spawn_daemon():
                break
            spawns += 1
    except Exception:
        # No usable flock (unsupported FS, unwritable TMPDIR): there is no
        # safe singleton, so no daemon. Run in-process.
        pass
    # Spawn failed or the daemon stayed busy past the wait (sandbox,
    # unwritable TMPDIR, long cold load ...) - fall back in-proc and don't
    # re-pay the wait on every call this process makes.
    _CLIENT_RETRY_AT = time.monotonic() + _RETRY_AFTER_S
    return False


def _daemon_call(payload: dict) -> Optional[dict]:
    if not _client_enabled():
        return None
    timeout = _env_float("REFLECT_DAEMON_TIMEOUT", 120.0)
    resp = _request(payload, timeout)
    if resp is None and _ensure_daemon():
        resp = _request(payload, timeout)
    return resp


def daemon_embed(texts: Sequence[str]) -> Optional[list]:
    """Unit-normalized vectors via the daemon, or None → caller loads in-proc.
    Texts are sent verbatim — truncation policy belongs to the caller."""
    resp = _daemon_call({"op": "embed", "texts": list(texts)})
    return resp["vectors"] if resp else None


def daemon_rerank(query: str, texts: Sequence[str]) -> Optional[list]:
    """Cross-encoder logits via the daemon, or None → caller loads in-proc."""
    resp = _daemon_call({"op": "rerank", "query": query, "texts": list(texts)})
    return resp["scores"] if resp else None


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


class _Server:
    """Serial unix-socket server. Models load lazily on first use under a
    bounded single-flight wait, released right after — a daemon boot can't
    stack on top of an in-proc fallback load, and a long-lived fallback
    holder can only delay (never hang) the daemon."""

    # ponytail: 60s bounded wait, then load uncapped — a transient 2x RAM
    # peak beats every client on the box hanging behind one long job.
    _LOCK_WAIT_S = 60.0

    def __init__(self) -> None:
        self._embedder = None
        self._reranker = None
        # One mutex guards admission and the exit decision, so a request is
        # either admitted before the daemon decides to exit (and keeps it
        # alive) or refused after (the client retries). Without it the
        # watchdog could read busy=False, a request start, and os._exit
        # still kill it.
        self.mu = threading.Lock()
        self.last_used = time.monotonic()  # last accept or request end
        self.busy = False  # a request is being handled: idle exit held off
        self.closing = False  # exit decided: admit nothing more
        self.stop = threading.Event()  # tells the watchdog to return

    def touch(self) -> None:
        """A client connected: activity, whether or not it sends a request."""
        with self.mu:
            self.last_used = time.monotonic()

    def begin(self) -> bool:
        """Admit a request. False once the daemon has decided to exit."""
        with self.mu:
            if self.closing:
                return False
            self.busy = True
            self.last_used = time.monotonic()
            return True

    def end(self) -> None:
        with self.mu:
            self.busy = False
            self.last_used = time.monotonic()

    def decide_exit(self, idle_limit: float, orphan: bool, now: Optional[float] = None) -> bool:
        """True (and admission closes for good) when the daemon should exit.
        A request in flight holds off idle exit, but only for
        _BUSY_CAP_FACTOR idle limits: a wedged handler must not pin an
        unused daemon forever."""
        now = time.monotonic() if now is None else now
        with self.mu:
            if self.closing:
                return False
            limit = idle_limit * (_BUSY_CAP_FACTOR if self.busy else 1)
            idle = idle_limit > 0 and now - self.last_used > limit
            if not (orphan or idle):
                return False
            self.closing = True
            return True

    def shutdown(self) -> None:
        """Stop admitting and release the watchdog (serve() is returning)."""
        with self.mu:
            self.closing = True
        self.stop.set()

    def _load_embedder(self):
        if self._embedder is None:
            acquire_singleflight(timeout=self._LOCK_WAIT_S)
            try:
                from sentence_transformers import SentenceTransformer

                self._embedder = SentenceTransformer(EMBEDDING_MODEL_NAME)
            finally:
                release_singleflight()
        return self._embedder

    def _load_reranker(self):
        if self._reranker is None:
            acquire_singleflight(timeout=self._LOCK_WAIT_S)
            try:
                from reflect_kb.recall.cross_encoder import CrossEncoderReranker

                reranker = CrossEncoderReranker()
                reranker._load()  # nested acquire is an idempotent no-op
                self._reranker = reranker
            finally:
                release_singleflight()
        return self._reranker

    def handle(self, req: dict) -> dict:
        op = req.get("op")
        if op == "ping":
            return {"ok": True}
        if op == "shutdown":
            return {"ok": True, "bye": True}
        if op == "embed":
            texts = [str(t) for t in (req.get("texts") or [])]
            model = self._load_embedder()
            vectors = model.encode(texts, normalize_embeddings=True)
            return {"ok": True, "vectors": vectors.tolist()}
        if op == "rerank":
            texts = [str(t) for t in (req.get("texts") or [])]
            scores = self._load_reranker().score(str(req.get("query", "")), texts)
            return {"ok": True, "scores": scores}
        return {"ok": False, "error": f"unknown op: {op}"}


_DAEMON_LOCK_FD = None  # held for the daemon's lifetime; kernel frees it on death


def _take_daemon_lock() -> bool:
    """Exclusive non-blocking flock on ``.daemonlock``. A few quick retries
    absorb a client's momentary liveness probe of the same lock. False when
    another daemon owns it, or when flock fails: without the lock there is
    no singleton, so the daemon does not run (clients fall back in-proc)."""
    global _DAEMON_LOCK_FD
    import fcntl

    try:
        fd = open(_runtime_path(".daemonlock"), "a")
    except OSError:
        return False
    for _ in range(5):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _DAEMON_LOCK_FD = fd
            return True
        except BlockingIOError:
            time.sleep(0.1)
        except OSError:  # ENOLCK on NFS/FUSE TMPDIR ...: unsupported
            break
    fd.close()
    return False


def _release_daemon_lock() -> None:
    global _DAEMON_LOCK_FD
    fd, _DAEMON_LOCK_FD = _DAEMON_LOCK_FD, None
    if fd is not None:
        fd.close()  # closing drops the flock


def _unlink_if_owned(sp: Path, own_ino: int) -> None:
    # Called only by the lock holder. The inode check still guards a path
    # someone replaced by hand: their file must survive.
    try:
        if os.stat(sp).st_ino == own_ino:
            sp.unlink()
    except OSError:
        pass


def _watchdog(state: _Server, sp: Path, own_ino: int, idle_limit: float) -> None:
    """Exit the process when orphaned (socket path no longer our inode) or
    idle. Runs off the serving thread so a handler stuck in a model load or
    a stalled client can't keep an unreachable daemon alive.

    Orphan exit deliberately does not wait for an in-flight request: the
    path no longer reaches this daemon, so no new client will, and the
    in-flight client sees a dropped connection and falls back in-proc."""
    while not state.stop.wait(_WATCH_INTERVAL_S):
        try:
            orphan = os.stat(sp).st_ino != own_ino
        except OSError:
            orphan = True
        if state.decide_exit(idle_limit, orphan):
            _unlink_if_owned(sp, own_ino)
            os._exit(0)


def _ack(ack_fd: Optional[int], owned: bool) -> None:
    """Tell the spawning client whether this process owns the daemon lock:
    one byte if so, plain EOF if not."""
    if ack_fd is None:
        return
    try:
        if owned:
            os.write(ack_fd, b"1")
    except OSError:
        pass
    finally:
        try:
            os.close(ack_fd)
        except OSError:
            pass


def serve(ack_fd: Optional[int] = None) -> None:
    """Run the daemon until shutdown. ``ack_fd``: pipe from the spawning
    client; written once this process owns the daemon lock."""
    global _DAEMON_DISABLED
    # The daemon reuses in-proc code paths (CrossEncoderReranker.score) that
    # themselves try the daemon first — disable the client in this process
    # or it would deadlock requesting itself while serving serially.
    _DAEMON_DISABLED = True
    owned = _take_daemon_lock()
    _ack(ack_fd, owned)
    if not owned:
        return  # a live daemon already serves this key: theirs wins
    try:
        _serve_locked()
    finally:
        _release_daemon_lock()  # every return path, not just process death


def _serve_locked() -> None:
    sp = socket_path()
    server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        # We hold the lock, so any file at the path is a dead daemon's.
        try:
            sp.unlink()
        except FileNotFoundError:
            pass
        old_umask = os.umask(0o177)  # socket file 0600 — per-user only
        try:
            server_sock.bind(str(sp))
        finally:
            os.umask(old_umask)
        own_ino = os.stat(sp).st_ino  # for the ownership checks
        server_sock.listen(socket.SOMAXCONN)
    except OSError:
        server_sock.close()
        return

    state = _Server()
    watchdog = threading.Thread(
        name="reflect-md-watchdog",
        target=_watchdog,
        args=(state, sp, own_ino, _env_float("REFLECT_IDLE_TIMEOUT", 1800.0)),
        daemon=True,
    )
    watchdog.start()
    try:
        while True:
            conn, _ = server_sock.accept()
            state.touch()
            bye = False
            try:
                # Closing f too: an open makefile keeps conn's fd alive, and a
                # refused client would wait for EOF that never comes.
                with conn, conn.makefile("rwb") as f:
                    conn.settimeout(60.0)
                    line = f.readline()
                    if not line:
                        continue  # a liveness probe
                    if not state.begin():
                        continue  # idle exit already decided: drop, client retries
                    try:
                        try:
                            resp = state.handle(json.loads(line))
                        except Exception as e:  # bad request must never kill the daemon
                            resp = {"ok": False, "error": str(e)}
                        bye = bool(resp.get("bye"))
                        f.write(json.dumps(resp).encode() + b"\n")
                        f.flush()
                    finally:
                        state.end()
            except Exception:
                continue  # client vanished mid-request; keep serving
            if bye:
                return
    finally:
        # Stop the watchdog BEFORE unlinking: left running it would see the
        # missing socket as an orphan and exit the caller's process. If it
        # is already mid-exit, this join just waits for the process to end.
        state.shutdown()
        watchdog.join()
        _unlink_if_owned(sp, own_ino)
        server_sock.close()


if __name__ == "__main__":
    from reflect_kb.model_daemon import serve as _serve  # canonical module

    _serve()
