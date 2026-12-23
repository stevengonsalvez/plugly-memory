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

All runtime files live in a per-user 0700 directory (``reflect-md-<uid>``
under TMPDIR, or /tmp when the socket path would be too long, or TMPDIR
could be renamed over by another user). The directory must be exactly
0700 and ours, and no ancestor may be replaceable by another user
(group/other-writable without the sticky bit); lock files open with
O_NOFOLLOW and are checked on the opened fd. Anything else disables the
daemon. A client only trusts a listener whose peer uid it could read and
found to be its own: a failed lookup rejects, and platforms with no
lookup (anything but Linux and macOS) run in-process. Liveness is judged by the daemon lock, never by
response latency: the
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
mixed versions can have one old and one new daemon per key; the old one
leaves on its own older logic, which may not be soon.

The daemon exits when its socket path stops resolving to the inode it
bound (orphan; only on confirmed path loss or an inode mismatch, never on
a stat() error) or after the idle timeout, both decided by a watchdog
thread so a stuck handler can't keep it alive. Request admission and the
exit decision share one mutex, so a request is either admitted before the
decision or refused after it (the client sees a dropped connection and
retries). The watchdog never kills an admitted request: an orphaned
daemon with one in flight closes admission and drains (serve() returns
once the request has its reply). A request that outlives the client's own
timeout (REFLECT_DAEMON_TIMEOUT) gets a "deadline exceeded" reply and the
daemon stops, whether or not the reply could be written; the client falls
back in-process.

If flock is unavailable (ENOLCK on NFS/FUSE TMPDIR, an unwritable TMPDIR)
there is no safe singleton: the daemon refuses to start and clients run
the models in-process.

State is per KEY, not per host: (uid, embed model, CE model, TMPDIR). The
models are KB-independent, so one daemon serves every KB sharing that key;
a different user, model pair or TMPDIR gets its own daemon, socket and
locks. Requests are handled serially: warm ops are ms-scale and torch
prefers few threads (REFLECT_DAEMON_THREADS, default 2).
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
- ``REFLECT_DAEMON_THREADS``  — torch intra/inter-op and OMP/MKL threads (default 2, 0 = library default).
- ``REFLECT_DAEMON_NICE``     — nice level applied at daemon start (default 10, 0 = unchanged).
- ``REFLECT_EMBED_CACHE_SIZE`` — embedding cache entries, one per text (default 4096, 0 = off).
- ``REFLECT_EMBED_CACHE_TTL``  — embedding cache seconds (default 3600, 0 = no expiry).
- ``REFLECT_CALLER``          — short tag a caller sets so the daemon counts its calls
  (`prompt_hook`, `session_start`, `drain` ...); read with `reflect daemon stats`.
  The drain exports `drain`, so sessions it starts inherit it: that is drain work.
  A daemon started before an upgrade keeps its old code: run `reflect daemon stop` once.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import select
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional, Sequence

from reflect_kb.daemon_stats import DaemonStats, clean_caller
from reflect_kb.device import embedding_device
from reflect_kb.embed_cache import EmbeddingCache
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
_MAX_SOCK_PATH = 100  # bytes; AF_UNIX sun_path is 104 (macOS) / 108 (Linux) incl. NUL
_PROTO = "v2"  # bump when the wire protocol or runtime-file layout changes
_RETRY_AFTER_S = 60.0  # client retries the daemon this long after a failed spawn/wait

# True inside the daemon process (the server reuses in-proc scoring code
# that is daemon-aware — without this it would dial its own busy socket
# and deadlock).
_DAEMON_DISABLED = False
# Client-side backoff after a failed spawn/wait: a box where the daemon
# can't run pays the spawn wait once per _RETRY_AFTER_S, not once per call.
_CLIENT_RETRY_AT = 0.0


def _env_float(name: str, default: float, lo: float = 0.0, hi: float = 1e7) -> float:
    """A finite float from the env clamped to [lo, hi], else the default (inf, nan and
    junk never reach the daemon, and 1e300 cannot overflow a timeout or a syscall)."""
    try:
        value = float(getenv(name, default))
    except (ValueError, OverflowError):
        return default
    return min(max(value, lo), hi) if math.isfinite(value) else default


def _env_int(name: str, default: int, lo: int = 0, hi: int = 1_000_000) -> int:
    return int(_env_float(name, default, lo, hi))


def _key() -> str:
    """Runtime-file key: same scope for the socket, spawn lock, and
    single-flight lock so they always travel together."""
    tmpdir = os.environ.get("TMPDIR", "/tmp")
    return hashlib.sha1(
        f"{os.getuid()}|{EMBEDDING_MODEL_NAME}|{DEFAULT_CE_MODEL}|{tmpdir}".encode()
    ).hexdigest()[:16]


def _private_dir(d: Path) -> None:
    """Create ``d`` owner-only, or verify an existing one is ours. OSError if
    it is a symlink, not a directory, owned by someone else or not exactly
    0700. Checked on an fd opened with O_NOFOLLOW."""
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise PermissionError(f"unsafe model daemon runtime dir: {d}")


def _replace_proof(path: Path) -> bool:
    """True when no other user can rename or replace ``path`` or any ancestor:
    each is owned by us or root and is not group/other-writable, or is
    sticky. Otherwise a check on the runtime dir could be raced (swap in a
    symlink after the check, before a later open)."""
    real = Path(os.path.realpath(path))
    for q in (real, *real.parents):
        try:
            st = os.lstat(q)
        except OSError:
            return False
        if st.st_uid not in (0, os.getuid()):
            return False
        if st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX:
            return False
    return True


def _runtime_dir() -> Path:
    """The per-user 0700 runtime directory, chosen ONCE for every file (by the
    socket's path, the one with a length limit): TMPDIR, else /tmp when the
    socket path would pass AF_UNIX's sun_path limit (macOS ~104 BYTES, not
    characters) or TMPDIR could be replaced under us. TMPDIR is part of the
    key, so the fallback stays collision-free. Raises OSError when no safe
    location exists: callers then run in-process."""
    sock_name = f"reflect-md-{_key()}-{_PROTO}.sock"
    for spelled in (Path(os.environ.get("TMPDIR", "/tmp")), Path("/tmp")):
        # Build every path from the realpath that was validated, never the
        # spelling: a symlink swapped into a writable ancestor after the
        # check cannot then redirect the directory or anything under it.
        base = Path(os.path.realpath(spelled))
        d = base / f"reflect-md-{os.getuid()}"
        if len(os.fsencode(d / sock_name)) <= _MAX_SOCK_PATH and _replace_proof(base):
            _private_dir(d)
            return d
    raise OSError("no safe runtime directory for the model daemon")


def _runtime_path(suffix: str, versioned: bool = True) -> Path:
    """A runtime file. Socket and daemon/spawn locks (versioned) live in the
    private runtime dir; the names keep pre-lock daemons and clients
    (unversioned names) off this code's socket.

    The single-flight load lock caps RAM across EVERY version, so it keeps
    the legacy name and legacy path choice exactly (TMPDIR, else /tmp past
    100 characters): a mixed-version host must agree on one lock."""
    if versioned:
        return _runtime_dir() / f"reflect-md-{_key()}-{_PROTO}{suffix}"
    candidate = Path(os.environ.get("TMPDIR", "/tmp")) / f"reflect-md-{_key()}{suffix}"
    if len(str(candidate)) > 100:
        candidate = Path("/tmp") / f"reflect-md-{_key()}{suffix}"
    return candidate


def _open_lock(path: Path):
    """Open (creating, never truncating) a lock file without following a
    symlink, and verify the opened fd is a regular file that is ours."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise PermissionError(f"unsafe lock file: {path}")
        return os.fdopen(fd, "r+")
    except BaseException:
        os.close(fd)
        raise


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

        fd = _open_lock(_runtime_path(".lock", versioned=False))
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
        sys.platform.startswith(("linux", "darwin"))  # peer uid must be readable
        and not _DAEMON_DISABLED
        and time.monotonic() >= _CLIENT_RETRY_AT
        and getenv("REFLECT_NO_DAEMON") != "1"
    )


def _peer_uid(sock: socket.socket) -> Optional[int]:
    """uid of the process at the other end of a connected unix socket, or
    None when it cannot be read (unsupported platform, failed query)."""
    try:
        if sys.platform.startswith("linux"):
            # struct ucred { pid_t pid (signed); uid_t uid; gid_t gid } (unsigned)
            _, uid, _ = struct.unpack(
                "iII", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
            )
            return uid
        if sys.platform == "darwin":
            # struct xucred { u_int cr_version; uid_t cr_uid; ... }; LOCAL_PEERCRED
            # is option 1 at level SOL_LOCAL (0). Unverified off-Linux.
            return struct.unpack("2I", sock.getsockopt(0, 1, 76)[:8])[1]
    except (OSError, AttributeError, struct.error):
        pass
    return None


def _trusted_peer(sock: socket.socket) -> bool:
    """Fails closed: an unreadable peer uid is not trusted."""
    uid = _peer_uid(sock)
    return uid is not None and uid == os.getuid()


def _request(payload: dict, timeout: float) -> Optional[dict]:
    """One JSON line out, one JSON line back. None on any failure."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(_CONNECT_TIMEOUT_S)
            sock.connect(str(socket_path()))
            if not _trusted_peer(sock):
                return None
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


def _connectable(deadline: Optional[float] = None) -> bool:
    """True when a trusted listener accepts. ``deadline`` (monotonic) caps the
    connect wait so a probe cannot overrun the caller's startup budget."""
    timeout = _CONNECT_TIMEOUT_S
    if deadline is not None:
        timeout = min(timeout, max(deadline - time.monotonic(), 0.01))
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(socket_path()))
            return _trusted_peer(sock)
    except Exception:
        return False


def _daemon_running() -> bool:
    """True while a daemon holds the per-key daemon lock (busy is not dead)."""
    import fcntl

    with _open_lock(_runtime_path(".daemonlock")) as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False  # closing fd releases our probe lock


def _await_ack(read_fd: int, proc, timeout: float) -> bool:
    """Wait for the spawned child to report it owns the daemon lock. A child
    that exits without reporting lost the lock to another daemon (or died);
    one that stays silent past the handoff window is killed and reaped."""
    ready, _, _ = select.select([read_fd], [], [], max(timeout, 0.0))
    if ready and os.read(read_fd, 1) == b"1":
        return True
    if ready:  # EOF: the child is exiting
        try:
            proc.wait(timeout=max(timeout, 0.1))
            return proc.returncode == 0  # clean exit = another daemon owns the lock
        except subprocess.TimeoutExpired:
            pass
    proc.kill()
    proc.wait()
    return False


# The daemon's stderr is kept (not DEVNULL) so a crash is diagnosable. The cap
# is applied at spawn only: a log past this size is truncated when the next
# daemon starts. One daemon run can therefore write more than this, but it is
# one daemon per host, idle-exiting, so the file cannot grow without bound.
_LOG_MAX_BYTES = 64 * 1024


def _open_daemon_log() -> int:
    """fd of the daemon's private (0600) stderr log in the runtime dir, or
    DEVNULL when it cannot be opened safely. A log past ``_LOG_MAX_BYTES`` is
    truncated here, at spawn; the bound is not enforced while the daemon runs.

    Opened relative to the verified private directory, without following a
    symlink and without blocking on a FIFO, and only used when it is a
    regular, single-link file of ours: a hard link would let fchmod/truncate
    reach some other file."""
    try:
        path = _runtime_path(".log")
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return subprocess.DEVNULL
    try:
        fd = os.open(
            path.name,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=dir_fd,
        )
    except OSError:
        return subprocess.DEVNULL
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink > 1:
            raise OSError("unsafe daemon log")
        os.set_blocking(fd, True)
        os.fchmod(fd, 0o600)  # a pre-existing file keeps its old mode otherwise
        if st.st_size > _LOG_MAX_BYTES:
            os.ftruncate(fd, 0)
        return fd
    except OSError:
        os.close(fd)
        return subprocess.DEVNULL


def _spawn_daemon(deadline: float) -> bool:
    """Start one daemon under the spawn lock. True when a daemon owns (or is
    taking) the daemon lock afterwards; False when the child failed.

    The spawn lock stays held until the child acknowledges lock ownership
    over a pipe: released earlier, the next client sees no daemon yet and
    spawns another. Probing ``.daemonlock`` for this is unsound, because any
    other client's momentary probe holds it too. Waiting for the spawn lock
    is bounded by the caller's startup ``deadline``: False when it passes."""
    import fcntl

    with _open_lock(_runtime_path(".spawnlock")) as lock_fd:
        while True:
            if time.monotonic() >= deadline:  # checked BEFORE every attempt
                return False
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.05)
        if time.monotonic() >= deadline:
            return False  # got the lock after the budget ran out
        if _connectable(deadline) or _daemon_running():
            return True  # another client got there first
        read_fd, write_fd = os.pipe()
        log_fd = _open_daemon_log()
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
                    stderr=log_fd,
                    pass_fds=(write_fd,),
                    start_new_session=True,  # detach: survives this CLI's exit
                )
            finally:
                os.close(write_fd)  # the child keeps its copy: EOF = child gone
                if log_fd != subprocess.DEVNULL:
                    os.close(log_fd)
            # The child gets the handoff window or what is left of the budget.
            return _await_ack(read_fd, proc, min(_SPAWN_HANDOFF_S, deadline - time.monotonic()))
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
            if _connectable(deadline):
                return True
            if time.monotonic() >= deadline:
                break
            if _daemon_running():
                time.sleep(0.15)
                continue
            if spawns == _MAX_SPAWNS or not _spawn_daemon(deadline):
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
    timeout = _env_float("REFLECT_DAEMON_TIMEOUT", 120.0)  # 0 = no limit on the server side
    resp = _request(payload, timeout)
    if resp is None and _ensure_daemon():
        resp = _request(payload, timeout)
    return resp


def _caller_tag() -> str:
    return clean_caller(getenv("REFLECT_CALLER", "other"))


def daemon_embed(texts: Sequence[str]) -> Optional[list]:
    """Unit-normalized vectors via the daemon, or None → caller loads in-proc.
    Texts are sent verbatim — truncation policy belongs to the caller."""
    resp = _daemon_call({"op": "embed", "texts": list(texts), "caller": _caller_tag()})
    return resp["vectors"] if resp else None


def daemon_rerank(query: str, texts: Sequence[str]) -> Optional[list]:
    """Cross-encoder logits via the daemon, or None → caller loads in-proc."""
    resp = _daemon_call(
        {"op": "rerank", "query": query, "texts": list(texts), "caller": _caller_tag()}
    )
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
        self.cache = EmbeddingCache(
            _env_int("REFLECT_EMBED_CACHE_SIZE", 4096),
            _env_float("REFLECT_EMBED_CACHE_TTL", 3600.0),
        )
        self.stats = DaemonStats(_stats_path())
        # One mutex guards admission and the exit decision, so a request is
        # either admitted before the daemon decides to exit (and keeps it
        # alive) or refused after (the client retries). Without it the
        # watchdog could read busy=False, a request start, and os._exit
        # still kill it.
        self.mu = threading.Lock()
        self.last_used = time.monotonic()  # last accept or request end
        self.busy = False  # a request is being handled: no idle exit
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

    def decide_exit(
        self, idle_limit: float, orphan: bool, now: Optional[float] = None
    ) -> Optional[str]:
        """Decide whether the daemon leaves; admission closes for good once it
        does. None: stay. "exit": nothing in flight, the process may end now.
        "drain": orphaned with a request admitted, which must be allowed to
        reach its reply (or its deadline) first. Idle exit never happens while
        a request is in flight, so only an orphan can drain."""
        now = time.monotonic() if now is None else now
        with self.mu:
            if self.closing:
                return None
            idle = idle_limit > 0 and not self.busy and now - self.last_used > idle_limit
            if not (orphan or idle):
                return None
            self.closing = True
            return "drain" if self.busy else "exit"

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

                # encode runs on the request worker thread: mps would abort.
                self._embedder = SentenceTransformer(
                    EMBEDDING_MODEL_NAME,
                    device=embedding_device(encode_threaded=True),
                )
                _limit_torch_threads()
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
                _limit_torch_threads()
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
        caller = clean_caller(req.get("caller"))
        if op == "embed":
            texts = [str(t) for t in (req.get("texts") or [])]
            vectors, hits = self._embed_cached(texts)
            self._record("embed", caller, texts, hits)
            return {"ok": True, "vectors": vectors}
        if op == "rerank":
            texts = [str(t) for t in (req.get("texts") or [])]
            scores = self._load_reranker().score(str(req.get("query", "")), texts)
            self._record("rerank", caller, texts, 0)
            return {"ok": True, "scores": scores}
        return {"ok": False, "error": f"unknown op: {op}"}

    def _embed_cached(self, texts: list) -> tuple:
        """(vectors, hit count): only texts the cache lacks reach the model, each once."""
        with self.mu:
            found = [self.cache.get(t) for t in texts]
        missing = list(dict.fromkeys(t for t, v in zip(texts, found) if v is None))
        fresh: dict = {}
        if missing:
            encoded = self._load_embedder().encode(missing, normalize_embeddings=True)
            fresh = dict(zip(missing, encoded))
            with self.mu:
                for t, v in fresh.items():
                    self.cache.put(t, v.copy())  # a row view would pin its whole batch
        vectors = [(v if v is not None else fresh[t]).tolist() for t, v in zip(texts, found)]
        return vectors, len(texts) - len(missing)

    def _record(self, op: str, caller: str, texts: list, hits: int) -> None:
        self.stats.record(
            op, caller, len(texts), sum(len(t) for t in texts), hits, len(texts) - hits if op == "embed" else 0
        )
        self.flush_stats()

    def flush_stats(self, force: bool = False) -> None:
        """Best effort: a counter flush must never break a request or skip exit cleanup."""
        try:
            extra: dict = {"cache_entries": len(self.cache)}
            rss = _peak_rss_kb()
            if rss is not None:
                extra["peak_rss_kb"] = rss
            self.stats.flush_if_due(extra=extra, force=force)
        except Exception:
            pass


_DAEMON_LOCK_FD = None  # held for the daemon's lifetime; kernel frees it on death

_THREAD_ENV = (
    "TOKENIZERS_PARALLELISM",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMEXPR_NUM_THREADS",
)


def _stats_path() -> Optional[Path]:
    try:
        return _runtime_path(".stats.json")
    except OSError:
        return None


def stats_path() -> Optional[Path]:
    """Where a running daemon of this key writes its counters (None: no safe dir)."""
    return _stats_path()


def _peak_rss_kb() -> Optional[int]:
    try:
        import resource  # Unix only: Windows has none, so the peak is left out there
    except ImportError:
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak // 1024 if sys.platform == "darwin" else peak  # bytes on macOS, kB on Linux


def _daemon_threads() -> int:
    return _env_int("REFLECT_DAEMON_THREADS", 2, 0, 1024)


def _apply_process_limits() -> None:
    """Cap math-library threads (before torch is imported) and lower priority,
    so a busy host's other work is not starved by embedding."""
    threads = _daemon_threads()
    if threads:
        for name in _THREAD_ENV:
            os.environ[name] = "false" if name == "TOKENIZERS_PARALLELISM" else str(threads)
    target = _env_int("REFLECT_DAEMON_NICE", 10, 0, 19)
    if target > 0 and hasattr(os, "nice"):
        try:
            os.nice(max(0, target - os.getpriority(os.PRIO_PROCESS, 0)))
        except (OSError, OverflowError, ValueError):
            pass


_TORCH_LIMITED = False


def _limit_torch_threads() -> None:
    """Intra/inter-op thread caps, once, after torch is imported by a model load."""
    global _TORCH_LIMITED
    threads = _daemon_threads()
    if _TORCH_LIMITED or not threads:
        return
    try:
        import torch
    except ImportError:
        return
    _TORCH_LIMITED = True
    for setter in (torch.set_num_threads, torch.set_num_interop_threads):
        try:
            setter(threads)
        except (RuntimeError, OSError, OverflowError, ValueError):  # e.g. parallel work already started
            pass


def _take_daemon_lock() -> bool:
    """Exclusive non-blocking flock on ``.daemonlock``. A few quick retries
    absorb a client's momentary liveness probe of the same lock. False when
    another daemon owns it, or when flock fails: without the lock there is
    no singleton, so the daemon does not run (clients fall back in-proc)."""
    global _DAEMON_LOCK_FD
    import fcntl

    try:
        fd = _open_lock(_runtime_path(".daemonlock"))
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


def _is_orphan(sp: Path, own_ino: int) -> bool:
    """True only on confirmed loss: the path is gone or names another inode.
    Any other stat() error (EACCES, EIO, EINTR ...) is not evidence and must
    not kill a reachable daemon."""
    try:
        return os.stat(sp).st_ino != own_ino
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False


def _handle_with_deadline(state: _Server, req: dict, deadline: Optional[float]) -> Optional[dict]:
    """state.handle(req), or None when it outlives ``deadline`` seconds. The
    handler then runs on in an abandoned daemon thread: it cannot be
    interrupted, but the client can be answered."""
    if deadline is None:
        return state.handle(req)
    box: dict = {}

    def run() -> None:
        try:
            box["resp"] = state.handle(req)
        except Exception as e:  # bad request must never kill the daemon
            box["resp"] = {"ok": False, "error": str(e)}

    worker = threading.Thread(name="reflect-md-handler", target=run, daemon=True)
    worker.start()
    worker.join(deadline)
    return box.get("resp")


def _watchdog(state: _Server, sp: Path, own_ino: int, idle_limit: float) -> None:
    """Exit the process when orphaned (socket path no longer our inode) or
    idle. Runs off the serving thread so a handler stuck in a model load or
    a stalled client can't keep an unreachable daemon alive.

    An orphan (path confirmed lost, see _is_orphan) is unreachable for new
    clients, but a request already admitted keeps its connection: it drains
    to its reply instead of dying under os._exit."""
    while not state.stop.wait(_WATCH_INTERVAL_S):
        state.flush_stats()  # a burst that stops must still reach `reflect daemon stats`
        verdict = state.decide_exit(idle_limit, _is_orphan(sp, own_ino))
        if verdict == "exit":
            state.flush_stats(force=True)
            _unlink_if_owned(sp, own_ino)
            os._exit(0)
        if verdict == "drain":
            return  # admission is closed; serve() returns once the request is answered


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
    _apply_process_limits()
    try:
        _serve_locked()
    finally:
        _release_daemon_lock()  # every return path, not just process death


def _serve_locked() -> None:
    server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sp = socket_path()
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
    idle_limit = _env_float("REFLECT_IDLE_TIMEOUT", 1800.0)
    # One deadline for a request: the client's own timeout. Past it the client
    # has given up, so running on only keeps a second handler off the models.
    deadline = _env_float("REFLECT_DAEMON_TIMEOUT", 120.0)
    deadline = deadline if deadline > 0 else None
    watchdog = threading.Thread(
        name="reflect-md-watchdog",
        target=_watchdog,
        args=(state, sp, own_ino, idle_limit),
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
                    # An empty line is a liveness probe; begin() refuses once
                    # the daemon has decided to leave (client retries).
                    if line and state.begin():
                        try:
                            try:
                                resp = _handle_with_deadline(state, json.loads(line), deadline)
                            except Exception as e:  # bad request must never kill the daemon
                                resp = {"ok": False, "error": str(e)}
                            if resp is None:
                                # Runaway handler: stop BEFORE any reply I/O, so
                                # a hung-up client cannot leave admission open
                                # beside the abandoned handler.
                                resp = {"ok": False, "error": "deadline exceeded"}
                                bye = True
                                state.shutdown()
                            bye = bye or bool(resp.get("bye"))
                            f.write(json.dumps(resp).encode() + b"\n")
                            f.flush()
                        finally:
                            state.end()
            except Exception:
                pass  # client vanished mid-request; keep serving
            if bye or state.closing:  # shutdown op, deadline, or an orphan drained
                return
    finally:
        # Stop the watchdog BEFORE unlinking: left running it would see the
        # missing socket as an orphan and exit the caller's process. If it
        # is already mid-exit, this join just waits for the process to end.
        state.shutdown()
        watchdog.join()
        state.flush_stats(force=True)
        _unlink_if_owned(sp, own_ino)
        server_sock.close()


if __name__ == "__main__":
    from reflect_kb.model_daemon import serve as _serve  # canonical module

    _serve()
