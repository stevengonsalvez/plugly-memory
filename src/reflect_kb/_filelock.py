"""Advisory exclusive file lock: fcntl on POSIX, msvcrt on Windows.

The lock must wrap the WHOLE read-modify-write, so callers hold it with
``locked(handle)`` (or ``lock``/``unlock``) around load, change and save. Neither
module exists on every platform, so both are optional at import time.
"""
from __future__ import annotations

import errno
import time
from contextlib import contextmanager

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None

# What msvcrt.locking raises while another process holds the byte range.
_CONTENTION = {errno.EACCES, errno.EDEADLK, getattr(errno, "EDEADLOCK", errno.EDEADLK)}


def lock(handle, *, blocking: bool = True) -> None:
    """Take an exclusive lock; a non-blocking attempt raises BlockingIOError when held."""
    if fcntl is not None:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return
    if msvcrt is not None:
        handle.seek(0)                       # msvcrt locks bytes from the current position
        mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
        while True:
            try:
                msvcrt.locking(handle.fileno(), mode, 1)
                return
            except OSError as exc:
                if exc.errno not in _CONTENTION:
                    raise                    # a bad handle or invalid range is a bug, not a held lock
                if not blocking:
                    raise BlockingIOError from None
                time.sleep(0.05)             # LK_LOCK gives up after ~10s; keep waiting like flock


def unlock(handle) -> None:
    if fcntl is not None:
        fcntl.flock(handle, fcntl.LOCK_UN)
    elif msvcrt is not None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


@contextmanager
def locked(handle, *, blocking: bool = True):
    lock(handle, blocking=blocking)
    try:
        yield
    finally:
        unlock(handle)
