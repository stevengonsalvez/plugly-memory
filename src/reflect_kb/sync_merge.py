"""Merge driver for the outbox repo (slice 3b): what git runs when two machines changed one note.

Plain git merges frontmatter as text, so two machines that edit neighbouring keys of one note
conflict. This driver merges per key. For a key both sides changed, the side whose note was
updated later wins; the other value goes to a conflict record (conflicts/<uid>.yaml). A body is
merged with git's own text merge; where both sides changed the same lines, the later note's whole
body wins and the other body goes to the record. The result never holds a conflict marker.

A merge must give the same text on every machine, so every choice is symmetric: ours and theirs
are interchangeable, and a tie on the update time falls to the larger text. Nothing in a record is
a clock reading or a host name, so two machines record a conflict identically.

git calls it as: python -m reflect_kb.sync_merge <mode> %O %A %B %P  (mode: note, sidecar, conflicts).
It writes the result into %A and exits 0; any other exit makes the caller abort the merge.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from reflect_kb import okf

DELETED = "<deleted>"
SPOOL_DIR = "reflect-sync-spool"          # under .git: conflicts and false conflicts wait here for the caller
_MISSING = object()


class _Timestamp(str):
    """A timestamp that was written plain: kept as its text and written plain again."""


class _Loader(yaml.SafeLoader):
    """Plain YAML where a plain timestamp stays text, so a merge never changes a value's type."""


class _Dumper(yaml.SafeDumper):
    pass


_TS = "tag:yaml.org,2002:timestamp"
_Loader.add_constructor(_TS, lambda loader, node: _Timestamp(loader.construct_scalar(node)))
_Dumper.add_representer(_Timestamp, lambda dumper, data: dumper.represent_scalar(_TS, str(data)))


def _load(text: str) -> Any:
    return yaml.load(text, Loader=_Loader)  # noqa: S506  (a SafeLoader subclass)


def _dump(data: Any) -> str:
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True,
                     default_flow_style=False, width=1_000_000)


def _typed(value: Any) -> Any:
    """A plain timestamp and a quoted string with the same text are different values."""
    if isinstance(value, _Timestamp):
        return ["\0timestamp", str(value)]
    if isinstance(value, dict):
        return {k: _typed(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_typed(v) for v in value]
    return value


def _canon(value: Any) -> str:
    return "\0missing" if value is _MISSING else json.dumps(_typed(value), sort_keys=True, default=str)


_MARKER_LINE = re.compile(r"^(<{7}|>{7})( |$)", re.MULTILINE)


def _markers(text: str | None) -> int:
    return len(_MARKER_LINE.findall(text or ""))


@dataclass
class NoteMerge:
    text: str
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    false_conflict: bool = False
    uid: str = ""
    markers_added: bool = False      # the merge wrote more marker lines than either side had: a bug, never committed


# ---------------------------------------------------------------------------
# Notes
# ---------------------------------------------------------------------------


def _split(text: str) -> tuple[dict[str, Any], str] | None:
    """(frontmatter, body) of a note whose frontmatter is a plain mapping; None when it is not one."""
    lines = text.split("\n")
    end = okf._closing_delimiter(lines)
    if end is None:
        return None
    try:
        fm = _load("\n".join(lines[1:end])) if lines[1:end] else {}
    except yaml.YAMLError:
        return None
    if not isinstance(fm, dict) or not all(isinstance(k, str) for k in fm):
        return None
    return fm, "\n".join(lines[end + 1:])


def _when(fm: dict[str, Any]) -> tuple[int, float, str]:
    """Sortable form of a note's updated time; a value that is not a time sorts by its text."""
    raw = str(fm.get("updated", ""))
    try:
        when = datetime.datetime.fromisoformat(raw)
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.UTC)
        return 2, when.timestamp(), raw
    except ValueError:
        return (1, 0.0, raw) if raw else (0, 0.0, "")


def _later(fm_a: dict[str, Any], text_a: str, fm_b: dict[str, Any], text_b: str) -> bool:
    """True when side a is the later edit. A tie falls to the larger text, so the answer is the same
    on every machine and for either order of the arguments."""
    ka, kb = _when(fm_a), _when(fm_b)
    return (ka, text_a) >= (kb, text_b)


def _git_merge_file(base: str, ours: str, theirs: str) -> tuple[str, bool]:
    """(merged text, conflicted) from git's own three-way text merge."""
    binary = shutil.which("git")
    if binary is None:
        return ours, True
    with tempfile.TemporaryDirectory(prefix="reflect-merge-") as tmp:
        paths = []
        for name, text in (("ours", ours), ("base", base), ("theirs", theirs)):
            path = Path(tmp) / name
            path.write_text(text, encoding="utf-8")
            paths.append(str(path))
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        done = subprocess.run([binary, "merge-file", "-p", *paths], capture_output=True, text=True,
                              check=False, env=env)
    return done.stdout, done.returncode != 0


def merge_note(base: str | None, ours: str, theirs: str, path: str) -> NoteMerge:
    """Merge the text of one note."""
    out = _merge_note(base, ours, theirs, path)
    out.markers_added = _markers(out.text) > max(_markers(ours), _markers(theirs), _markers(base))
    return out


def _merge_note(base: str | None, ours: str, theirs: str, path: str) -> NoteMerge:
    if ours == theirs:
        return NoteMerge(ours, uid=_uid_of(ours, path))
    if base is not None and ours == base:
        return NoteMerge(theirs, uid=_uid_of(theirs, path))
    if base is not None and theirs == base:
        return NoteMerge(ours, uid=_uid_of(ours, path))
    o, t = _split(ours), _split(theirs)
    b = _split(base) if base is not None else ({}, "")
    if o is None or t is None or b is None:
        # not a note we can read: keep one whole side, the same one on every machine
        win, lose = (ours, theirs) if ours >= theirs else (theirs, ours)
        uid = _uid_of(win, path)
        return NoteMerge(win, [{"kind": "note", "lost": lose}], uid=uid)
    (fm_o, body_o), (fm_t, body_t), (fm_b, body_b) = o, t, b
    ours_later = _later(fm_o, ours, fm_t, theirs)
    merged: dict[str, Any] = {}
    conflicts: list[dict[str, Any]] = []
    # base key order, then the keys no base had in sorted order: the same on every machine
    order = list(fm_b) + sorted({*fm_o, *fm_t} - set(fm_b))
    for key in order:
        vo, vt, vb = fm_o.get(key, _MISSING), fm_t.get(key, _MISSING), fm_b.get(key, _MISSING)
        if _same(vo, vt):
            # equal in meaning can still differ in text (a mapping in another order): the larger text wins,
            # as for every other tie, so both machines write the same bytes
            chosen = vo if vo is _MISSING or _dump({"k": vo}) >= _dump({"k": vt}) else vt
        elif _same(vo, vb):
            chosen = vt
        elif _same(vt, vb):
            chosen = vo
        elif key == "updated":
            chosen = vo if _when(fm_o) >= _when(fm_t) else vt          # the later of the two times, no record
        else:
            chosen, lost = (vo, vt) if ours_later else (vt, vo)
            conflicts.append({"kind": "key", "key": key, "lost": DELETED if lost is _MISSING else lost})
        if chosen is not _MISSING:
            merged[key] = chosen
    if body_o == body_t:
        body = body_o
    elif body_o == body_b:
        body = body_t
    elif body_t == body_b:
        body = body_o
    else:
        body, clash = _git_merge_file(body_b, body_o, body_t)
        if clash:
            body, lost_body = (body_o, body_t) if ours_later else (body_t, body_o)
            conflicts.append({"kind": "body", "lost": lost_body})
    text = "---\n" + _dump(merged) + "---\n" + body
    uid = str(merged.get("uid") or fm_o.get("uid") or fm_t.get("uid") or _stem(path))
    false_conflict = False
    if not conflicts and base is not None:
        false_conflict = _git_merge_file(base, ours, theirs)[1]       # plain git would have stopped here
    return NoteMerge(text, conflicts, false_conflict, uid)


def _same(value: Any, other: Any) -> bool:
    return _canon(value) == _canon(other)         # a missing key never equals a value, whatever the value says


def _stem(path: str) -> str:
    return Path(path).stem.split(".")[0] or "note"


def _uid_of(text: str, path: str) -> str:
    parts = _split(text)
    return str(parts[0].get("uid")) if parts and parts[0].get("uid") else _stem(path)


# ---------------------------------------------------------------------------
# Sidecars and conflict records
# ---------------------------------------------------------------------------


def merge_sidecar(base: str | None, ours: str, theirs: str) -> str:
    """A sidecar is derived from its note and is regenerated after a merge, so take one side: the one
    that changed, else the larger text (the same on every machine)."""
    if ours == theirs or (base is not None and theirs == base):
        return ours
    if base is not None and ours == base:
        return theirs
    return max(ours, theirs)


def render_conflicts(uid: str, entries: list[dict[str, Any]]) -> str:
    unique = {_canon(e): e for e in entries}
    return _dump({"uid": uid, "entries": [unique[k] for k in sorted(unique)]})


def merge_conflicts(base: str | None, ours: str, theirs: str) -> str:
    """The union of the entries of two conflict records (they only ever grow)."""
    entries: list[dict[str, Any]] = []
    uid = ""
    for text in (base or "", ours, theirs):
        try:
            data = _load(text) if text.strip() else None
        except yaml.YAMLError:
            data = None
        if isinstance(data, dict):
            uid = uid or str(data.get("uid", ""))
            entries += [e for e in data.get("entries", []) if isinstance(e, dict)]
    return render_conflicts(uid, entries)


# ---------------------------------------------------------------------------
# The command git runs
# ---------------------------------------------------------------------------


def _spool_dir() -> Path:
    """Where this repo keeps the driver's notes for the caller (git sets the work tree as the working folder).
    Asked of git, so it is right for a work tree whose .git is a file."""
    binary = shutil.which("git")
    if binary is None:
        raise OSError("git is not on PATH")
    done = subprocess.run([binary, "rev-parse", "--git-path", SPOOL_DIR], capture_output=True, text=True,
                          check=False, cwd=os.getcwd())
    if done.returncode != 0 or not done.stdout.strip():
        raise OSError("not inside a git work tree")
    return Path(os.getcwd()) / done.stdout.strip()


def _spool(kind: str, payload: dict[str, Any]) -> None:
    folder = _spool_dir()
    folder.mkdir(exist_ok=True)
    (folder / f"{kind}-{uuid.uuid4().hex}.json").write_text(json.dumps(payload), encoding="utf-8")


def _read(path: str) -> str | None:
    data = Path(path).read_bytes()
    return data.decode("utf-8") if data else None      # strict: replacing bytes would change a note


def main(argv: list[str]) -> int:
    try:
        return _main(argv)
    except (OSError, UnicodeDecodeError, ValueError):
        return 1                                       # git then aborts the merge: nothing is half taken


def _main(argv: list[str]) -> int:
    mode, base_p, ours_p, theirs_p, rel = argv[:5]
    base, ours, theirs = _read(base_p), _read(ours_p) or "", _read(theirs_p) or ""
    if mode == "note":
        out = merge_note(base, ours, theirs, rel)
        if out.markers_added:
            return 1
        for entry in out.conflicts:
            _spool("conflict", {"uid": out.uid, "path": rel, "entry": entry})
        if out.false_conflict:
            _spool("false", {"uid": out.uid, "path": rel})
        text = out.text
    elif mode == "sidecar":
        text = merge_sidecar(base, ours, theirs)
    elif mode == "conflicts":
        text = merge_conflicts(base, ours, theirs)
    else:
        return 2
    Path(ours_p).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
