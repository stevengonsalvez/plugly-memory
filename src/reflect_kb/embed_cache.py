"""Bounded LRU + TTL cache of embedding vectors, keyed by text hash.

The model daemon embeds the same recall candidate chunks again on every
prompt; a hit skips the model entirely. Vectors are only valid for one model,
and a daemon serves one model, so the key is the text alone. Not thread-safe
on its own: the daemon takes one lock around it.
"""

from __future__ import annotations

import hashlib
import time
from collections import OrderedDict
from typing import Any, Optional


def text_key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


class EmbeddingCache:
    def __init__(self, max_entries: int, ttl_s: float) -> None:
        self.max_entries = max(0, int(max_entries))
        self.ttl_s = ttl_s
        self._items: "OrderedDict[str, tuple[float, Any]]" = OrderedDict()

    def __len__(self) -> int:
        return len(self._items)

    def get(self, text: str, now: Optional[float] = None) -> Any:
        """The cached vector, or None on a miss or an expired entry."""
        if not self.max_entries:
            return None
        now = time.monotonic() if now is None else now
        key = text_key(text)
        hit = self._items.get(key)
        if hit is None:
            return None
        stored_at, vec = hit
        if self.ttl_s > 0 and now - stored_at > self.ttl_s:
            del self._items[key]
            return None
        self._items.move_to_end(key)
        return vec

    def put(self, text: str, vec: Any, now: Optional[float] = None) -> None:
        if not self.max_entries:
            return
        now = time.monotonic() if now is None else now
        key = text_key(text)
        self._items[key] = (now, vec)
        self._items.move_to_end(key)
        while len(self._items) > self.max_entries:
            self._items.popitem(last=False)
