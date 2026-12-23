"""Per-minute counters for the model daemon, and the reader for `reflect daemon stats`.

The daemon records every embed/rerank call by op and caller tag, text counts,
cache hits and process CPU seconds into minute buckets, and flushes them to a
small JSON file in its private runtime dir. Only counts and hashes live here,
never request text. Notice skips happen in the recall hook, before the daemon
is reached, so the hook appends them to a separate file that `count_skips` reads.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Optional

_KEEP_MINUTES = 180
_FLUSH_EVERY_S = 10.0
_CALLER_RE = re.compile(r"^[a-z0-9_:.-]{1,24}$")


def clean_caller(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    return text if _CALLER_RE.match(text) else "other"


class DaemonStats:
    def __init__(self, path: Optional[Path], clock=time.time, cpu=time.process_time) -> None:
        self.path = path
        self._clock = clock
        self._cpu = cpu
        self._started = clock()
        self._last_cpu = cpu()
        self._last_flush = 0.0
        self._dirty = False
        self._mu = threading.Lock()  # the watchdog flushes while a request records
        self._minutes: dict[int, dict[str, Any]] = {}

    def _bucket(self, now: float) -> dict[str, Any]:
        minute = int(now // 60) * 60
        b = self._minutes.get(minute)
        if b is None:
            b = {"t": minute, "calls": {}, "texts": 0, "chars": 0, "hits": 0, "misses": 0, "cpu_s": 0.0}
            self._minutes[minute] = b
            for old in sorted(self._minutes)[:-_KEEP_MINUTES]:
                del self._minutes[old]
        return b

    def record(self, op: str, caller: str, texts: int, chars: int, hits: int, misses: int) -> None:
        now = self._clock()
        with self._mu:
            b = self._bucket(now)
            key = f"{op}:{caller}"
            b["calls"][key] = b["calls"].get(key, 0) + 1
            b["texts"] += texts
            b["chars"] += chars
            b["hits"] += hits
            b["misses"] += misses
            cpu = self._cpu()
            b["cpu_s"] += cpu - self._last_cpu  # rounded only when shown: tiny deltas must add up
            self._last_cpu = cpu
            self._dirty = True

    def snapshot(self, extra: Optional[dict] = None) -> dict[str, Any]:
        with self._mu:
            minutes = [dict(self._minutes[m], calls=dict(self._minutes[m]["calls"])) for m in sorted(self._minutes)]
        return {
            "pid": os.getpid(),
            "started": int(self._started),
            "updated": int(self._clock()),
            "minutes": minutes,
            **(extra or {}),
        }

    def flush_if_due(
        self, now: Optional[float] = None, extra: Optional[dict] = None, force: bool = False
    ) -> None:
        now = self._clock() if now is None else now
        if self.path is None or (not force and (not self._dirty or now - self._last_flush < _FLUSH_EVERY_S)):
            return
        self._last_flush = now
        self._dirty = False
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(self.snapshot(extra), f)
            os.replace(tmp, self.path)
        except OSError:
            pass


def load_stats(path: Path) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:  # EPERM: exists, not ours to signal
        return True
    return True


def summarize(data: dict[str, Any], minutes: int, now: Optional[float] = None) -> dict[str, Any]:
    """Totals over the last `minutes` minutes of a stats snapshot."""
    now = time.time() if now is None else now
    window = max(1, minutes)
    cutoff = int((now - window * 60) // 60) * 60  # whole buckets: the one holding the cutoff counts
    calls: dict[str, int] = {}
    tot = {"texts": 0, "chars": 0, "hits": 0, "misses": 0, "cpu_s": 0.0}
    for b in data.get("minutes", []):
        if b.get("t", 0) < cutoff:
            continue
        for k, n in b.get("calls", {}).items():
            calls[k] = calls.get(k, 0) + n
        for k in tot:
            tot[k] += b.get(k, 0)
    n_calls = sum(calls.values())
    lookups = tot["hits"] + tot["misses"]
    return {
        "window_minutes": window,
        "calls": dict(sorted(calls.items())),
        "calls_total": n_calls,
        "calls_per_min": round(n_calls / window, 2),
        "texts": tot["texts"],
        "cache_hits": tot["hits"],
        "cache_misses": tot["misses"],
        "cache_hit_rate": round(tot["hits"] / lookups, 3) if lookups else None,
        "daemon_cpu_s": round(tot["cpu_s"], 1),
        "daemon_cpu_pct": round(100 * tot["cpu_s"] / (window * 60), 1),
        "pid": data.get("pid"),
        "stale": not pid_alive(data.get("pid")),
        "rss_kb": data.get("peak_rss_kb"),
        "cache_entries": data.get("cache_entries"),
    }


def skip_log_path(state_dir: Path) -> Path:
    """Written by the recall hook (plugin/scripts/notice_filter.py record_skip); keep the name in sync."""
    return state_dir / "notice-skips.jsonl"


def count_skips(state_dir: Path, minutes: int, now: Optional[float] = None) -> dict[str, int]:
    now = time.time() if now is None else now
    cutoff = now - max(1, minutes) * 60
    out: dict[str, int] = {}
    live = skip_log_path(state_dir)
    for path in (live.with_name(live.name + ".1"), live):  # the rotated file holds the older lines
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for raw in lines:
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            ts = rec.get("ts") if isinstance(rec, dict) else None
            if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts >= cutoff:
                kind = str(rec.get("kind", "?"))
                out[kind] = out.get(kind, 0) + 1
    return out
