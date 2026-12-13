"""Compute-device policy for the embedding model.

Apple Silicon auto-selects MPS, and Metal aborts the whole process
(``libc++abi: terminating due to uncaught exception of type NSException``,
rc 134) when a model runs on a non-main thread -- which is exactly where
nano-graphrag and the model daemon call ``encode``. Embedding 768-d vectors
for a note KB is cheap on CPU, so macOS defaults to CPU; every other platform
keeps sentence-transformers' own choice (CUDA when present, else CPU).
"""

from __future__ import annotations

import sys
import threading

from reflect_kb.identity import getenv


def embedding_device() -> str | None:
    """Device for ``SentenceTransformer(device=...)``; ``None`` = library default.

    ``REFLECT_EMBED_DEVICE`` overrides (``cpu``, ``cuda``, ``mps`` ...), but
    ``mps`` is downgraded to ``cpu`` off the main thread, where it would crash.
    """
    device = (getenv("REFLECT_EMBED_DEVICE") or "").strip().lower()
    if not device and sys.platform == "darwin":
        device = "cpu"
    if device.startswith("mps") and threading.current_thread() is not threading.main_thread():
        return "cpu"
    return device or None
