"""Recognise prompts that are only an automated wake, loop or orchestration notice.

Lanes receive these every few minutes with the same shape; recalling against
them embeds near-identical text again and again for nothing. The list is
deliberately short and anchored at the start of the prompt: a real prompt
that merely mentions a wake or a loop must never match.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Optional

_SKIP_LOG_MAX_BYTES = 256 * 1024

# name -> pattern, matched at the very start of the stripped prompt.
NOTICE_PATTERNS = {
    "fallback_wake": re.compile(r"Fallback wake:"),
    "orchestration_message": re.compile(r"You have \d+ (?:unread |new )?orchestration messages?\b"),
    # Only when it is the whole prompt: a loop prompt that carries a task must still recall.
    "loop_sentinel": re.compile(r"<<autonomous-loop[\w-]*>>\Z"),
    "task_notification": re.compile(r"<task-notification>"),
}


def notice_kind(prompt: str) -> Optional[str]:
    """Name of the notice pattern the prompt starts with, else None."""
    text = prompt.strip()
    for name, pattern in NOTICE_PATTERNS.items():
        if pattern.match(text):
            return name
    return None


def record_skip(state_dir: Path, kind: str, prompt: str) -> None:
    """Append one line (kind, text hash, length) to the state dir; never the text."""
    path = state_dir / "notice-skips.jsonl"
    line = {
        "ts": int(time.time()),
        "kind": kind,
        "hash": hashlib.sha256(prompt.encode("utf-8", "replace")).hexdigest()[:12],
        "chars": len(prompt),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > _SKIP_LOG_MAX_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")
    except OSError:
        pass
