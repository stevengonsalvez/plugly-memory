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

from reflect_kb.identity import getenv


def embedding_device(*, encode_threaded: bool = True) -> str | None:
    """Device for ``SentenceTransformer(device=...)``; ``None`` = library default.

    ``REFLECT_EMBED_DEVICE`` overrides (``cpu``, ``cuda``, ``mps`` ...). ``mps``
    is downgraded to ``cpu`` when ``encode`` runs off the main thread, because
    the model is *built* on the main thread but nano-graphrag *encodes* via
    ``asyncio.to_thread``; checking the building thread would not help. Pass
    ``encode_threaded=False`` only for a caller that encodes inline on main.
    """
    device = (getenv("REFLECT_EMBED_DEVICE") or "").strip().lower()
    if not device and sys.platform == "darwin":
        device = "cpu"
    if device.startswith("mps") and encode_threaded:
        return "cpu"
    return device or None
