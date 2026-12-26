"""The recall answer cache is invalidated by the configured KB, not by ~/.learnings."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT / "skills" / "recall" / "scripts"))

import recall  # noqa: E402


def make_kb(root: Path, mtime: float) -> Path:
    cache = root / "nano_graphrag_cache"
    cache.mkdir(parents=True)
    os.utime(cache, (mtime, mtime))
    return cache


def test_the_configured_kb_decides_when_the_index_last_changed(tmp_path, monkeypatch):
    home = tmp_path / "home"
    make_kb(home / ".learnings", 1_000.0)                                  # the default KB: old
    other = tmp_path / "other-kb"
    make_kb(other, 5_000.0)                                                # the configured KB: changed later
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(other))
    assert recall.kb_last_modified() == 5_000.0


def test_without_a_configured_kb_the_default_one_is_used(tmp_path, monkeypatch):
    home = tmp_path / "home"
    make_kb(home / ".learnings", 1_000.0)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("GLOBAL_LEARNINGS_PATH", raising=False)
    assert recall.kb_last_modified() == 1_000.0


def test_a_saved_answer_older_than_the_configured_index_is_not_served(tmp_path, monkeypatch):
    home = tmp_path / "home"
    make_kb(home / ".learnings", 1_000.0)
    other = tmp_path / "other-kb"
    make_kb(other, time.time())                                            # the index just changed
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("GLOBAL_LEARNINGS_PATH", str(other))
    saved = tmp_path / "answer.json"
    saved.write_text(json.dumps({"query": "q"}))
    old = time.time() - 600
    os.utime(saved, (old, old))                                            # saved before the change, well inside the TTL
    assert recall.read_cache(saved, ttl=3600) is None
