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
    # A loop's own wake-ups: the harness writes this prefix on every repeat of a /loop prompt.
    "loop_wakeup": re.compile(r"\[\d+ prior /loop wakeups?\b"),
}

# A /loop command is skipped only when it names no task; with one, recall runs on the task text.
_LOOP_COMMAND = "<command-message>loop</command-message>"
_LOOP_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_LOOP_INTERVAL = re.compile(r"(?:every\s+)?\d+\s*(?:s|m|h|d|sec|secs|seconds?|min|mins|minutes?|hours?|days?)\b\s*", re.I)


def loop_task(prompt: str) -> Optional[str]:
    """Task text of a /loop command ("" when it names none: bare, interval only or sentinel only);
    None when the prompt is not a /loop command."""
    text = prompt.strip()
    if not text.startswith(_LOOP_COMMAND):
        return None
    found = _LOOP_ARGS.search(text)
    args = (found.group(1) if found else "").strip()
    leading = _LOOP_INTERVAL.match(args)
    args = args[leading.end():].strip() if leading else args
    return "" if NOTICE_PATTERNS["loop_sentinel"].match(args) else args


def recall_query(prompt: str) -> str:
    """What recall should search for: the task of a /loop command, otherwise the prompt itself."""
    task = loop_task(prompt)
    return prompt if task is None else task


def _configured_prefixes() -> tuple[str, ...]:
    """recall.skip_prompt_prefixes from the user config: prompts a host's own lanes send on a timer or to each other.
    Anything unreadable means no extra prefixes (recall then runs as before)."""
    try:
        import reflect_config

        value = reflect_config.load_config().get("recall", {}).get("skip_prompt_prefixes", [])
    except Exception:  # noqa: BLE001
        return ()
    if not isinstance(value, list):
        return ()
    return tuple(v for v in value if isinstance(v, str) and len(v.strip()) >= 3)


def _match(text: str) -> Optional[str]:
    for name, pattern in NOTICE_PATTERNS.items():
        if pattern.match(text):
            return name
    if any(text.startswith(prefix) for prefix in _configured_prefixes()):
        return "configured_prefix"
    return None


def notice_kind(prompt: str) -> Optional[str]:
    """Name of the notice pattern the prompt starts with, else None. A /loop command is judged by
    the prompt as written, then by its task text: a wake-up or configured prefix inside it is still a notice."""
    text = prompt.strip()
    kind = _match(text)
    if kind:
        return kind
    task = loop_task(text)
    if task is None:
        return None
    return _match(task) if task else "loop_command"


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
