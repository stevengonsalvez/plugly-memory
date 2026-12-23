"""Outbound privacy gate: what may leave this machine, and in what form.

gate(path, kb) answers for ONE file in a KB and returns a Decision whose
.text is the exact content that would be shared. It reads the KB and never
writes it, never touches the network, and never changes the local note: the
shared copy differs from the local note (paths, private spans), so a caller
must treat Decision.text as the shared form and never write it back.

Default deny. Only note markdown under documents/ (top level and its non-local
subfolders) and their .entities.yaml sidecars are candidates; everything else
is a never-shared class (see classify). A candidate is held back whole for
visibility: local, an excluded project, a secret hit, unparseable frontmatter
or an unreadable file. A hit never redacts and shares; it holds the note.
Only these edits reach the shared copy: <private> spans removed, source_path
made project-relative (or dropped), session_id hashed, the home prefix
written as "~".
"""

from __future__ import annotations

import hashlib
import importlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from reflect_kb import okf
from reflect_kb.note_identity import LOCK_NAME

# reflect_kb.issues re-exports the sanitize function over its module name.
_sanitize = importlib.import_module("reflect_kb.issues.sanitize")

DOCUMENTS_DIR = "documents"
SIDECAR_SUFFIX = ".entities.yaml"
PRIVATE_FIELDS = ("source_path", "session_id")
GITLEAKS_TIMEOUT_S = 30

# Frontmatter keys that name the project a note belongs to.
_PROJECT_KEYS = ("project", "project_id")

# Secret kinds the issue sanitizer reports; email, ipv4, paths, uuid, hash are not secrets.
_SECRET_KINDS = frozenset({k for *_rest, k in _sanitize._SECRET_PATTERNS} | {"generic_secret"})

GitleaksScan = Callable[[str], "str | None"]


# ---------------------------------------------------------------------------
# What is never shared
# ---------------------------------------------------------------------------

# class name -> .gitignore patterns that keep it out of a KB repo.
NEVER_SHARED_IGNORE: dict[str, tuple[str, ...]] = {
    "cache": (".venv/", "__pycache__/", "*.pyc", ".cache/"),
    "index": (
        "nano_graphrag_cache/", "nano_graphrag_cache.build/", "nano_graphrag_cache.prev/",
        "nano_graphrag_cache.reindex.lock", "qmd/", ".qmd/",
    ),
    "locks": (LOCK_NAME, "*.lock"),
    "database": ("reflect.db", "*.db", "*.db-wal", "*.db-shm", "*.db-journal", "*.sqlite", "*.sqlite3"),
    "signals_history": ("*.jsonl", "*.jsonl.*", "*.history.yaml"),
    "logs": ("*.log", "*.log.*"),
    "ingest_log": (".memory-ingest-log.yaml",),
    "review_queue": ("review-queue/",),
    "archived": ("archived/",),
    "forgotten": (".forgotten/",),
    "raw_originals": ("documents/memories/",),
    "hidden": ("documents/**/.*",),
    "shards": ("shards/",),
}
# Kept first so a new KB's .gitignore still starts with what init always wrote.
_LEGACY_IGNORE = (".venv/", "__pycache__/", "*.pyc", "nano_graphrag_cache/")


def kb_gitignore_lines() -> list[str]:
    """Every pattern a KB repo must ignore so that no never-shared file is committed."""
    lines = list(_LEGACY_IGNORE)
    for patterns in NEVER_SHARED_IGNORE.values():
        lines.extend(p for p in patterns if p not in lines)
    return lines


def kb_gitignore_text() -> str:
    return "\n".join(kb_gitignore_lines()) + "\n"


def _name_class(name: str) -> str | None:
    n = name.lower()
    if n == ".memory-ingest-log.yaml":
        return "ingest_log"
    if n == LOCK_NAME or n.endswith(".lock"):
        return "locks"
    if re.search(r"\.(db|sqlite3?)(-wal|-shm|-journal)?$", n):
        return "database"
    if ".jsonl" in n or n.endswith(".history.yaml"):
        return "signals_history"
    if re.search(r"\.log(\.|$)", n):
        return "logs"
    if n.endswith(".pyc"):
        return "cache"
    return None


_TOP_CLASS = {
    "archived": "archived",
    "review-queue": "review_queue",
    ".forgotten": "forgotten",
    "shards": "shards",
    ".venv": "cache",
    "__pycache__": "cache",
    ".cache": "cache",
    "qmd": "index",
    ".qmd": "index",
    ".git": "git_metadata",
}


def classify(rel: str) -> str:
    """'note', 'sidecar', or the never-shared class of a KB-relative path."""
    parts = PurePosixPath(rel.replace(os.sep, "/")).parts
    if not parts:
        return "other"
    name = parts[-1]
    for comp in parts[:-1]:
        if comp in (".git", ".forgotten", "archived", "review-queue", "__pycache__"):
            return _TOP_CLASS[comp]
    top = parts[0]
    if top == DOCUMENTS_DIR and len(parts) > 1:
        inner = parts[1:]
        if inner[0] == "memories" and len(inner) > 1:
            return "raw_originals"
        if any(c.startswith(".") for c in inner):
            return "hidden"
        if (cls := _name_class(name)) is not None:
            return cls
        if name.endswith(".md"):
            return "note"
        if name.endswith(SIDECAR_SUFFIX):
            return "sidecar"
        return "other"
    if top.startswith("nano_graphrag_cache"):
        return "index"
    if top in _TOP_CLASS:
        return _TOP_CLASS[top]
    return _name_class(name) or "other"


# ---------------------------------------------------------------------------
# Plugin modules (stdlib-only scripts shipped beside the hooks)
# ---------------------------------------------------------------------------


def _plugin_scripts() -> Path:
    bundled = Path(__file__).parent / "_plugin"
    root = bundled if bundled.is_dir() else Path(__file__).resolve().parents[2] / "plugin"
    return root / "scripts"


def _plugin_module(name: str) -> Any:
    scripts = str(_plugin_scripts())
    if scripts not in sys.path:
        sys.path.append(scripts)
    return importlib.import_module(name)


def exclude_projects_from_config() -> list[str]:
    """sync.exclude_projects through the layered reflect.toml cascade."""
    cfg = _plugin_module("reflect_config").load_config()
    table = cfg.get("sync")
    value = table.get("exclude_projects") if isinstance(table, dict) else None
    if not isinstance(value, list):
        return []
    return [str(v).strip() for v in value if str(v).strip()]


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------


def gitleaks_available() -> bool:
    return shutil.which("gitleaks") is not None


def gitleaks_scan(text: str) -> str | None:
    """A hold reason from gitleaks on text, or None when clean or gitleaks is absent.

    A scanner failure holds the note: a scan that did not run cannot clear it.
    """
    binary = shutil.which("gitleaks")
    if binary is None:
        return None
    with tempfile.TemporaryDirectory(prefix="reflect-outbound-") as tmp:
        target = Path(tmp) / "note.md"
        target.write_text(text, encoding="utf-8")
        try:
            done = subprocess.run(
                [binary, "dir", "--no-banner", "--redact", "--exit-code", "1",
                 "--log-level", "error", str(target)],
                capture_output=True, timeout=GITLEAKS_TIMEOUT_S, check=False)
        except (OSError, subprocess.SubprocessError):
            return "scan_error:gitleaks"
    if done.returncode == 0:
        return None
    return "secret:gitleaks" if done.returncode == 1 else "scan_error:gitleaks"


def secret_reasons(text: str, scan: GitleaksScan | None = None) -> list[str]:
    """Why text must be held back for secrets; [] when nothing matched."""
    reasons: list[str] = []
    if _plugin_module("silent_fail").scrub_secrets(text) != text:
        reasons.append("secret:scrub")
    found = _sanitize.sanitize(text).redactions
    reasons += [f"secret:{kind}" for kind in sorted(found) if kind in _SECRET_KINDS]
    hit = (scan or gitleaks_scan)(text)
    if hit:
        reasons.append(hit)
    return reasons


# ---------------------------------------------------------------------------
# The shared form of a note
# ---------------------------------------------------------------------------


def _home_pattern(home: Path | None) -> re.Pattern[str] | None:
    if home is None or len(home.parts) < 2:
        return None
    forms = sorted({str(home), home.as_posix()}, key=len, reverse=True)
    return re.compile(r"(?<![\w.-])(?:" + "|".join(map(re.escape, forms)) + r")(?![\w-])")


def _is_absolute(value: str) -> bool:
    return value.startswith(("/", "~")) or PureWindowsPath(value).is_absolute()


def _project_root(path: Path, home: Path | None) -> Path | None:
    """Nearest ancestor holding a .git entry; never home itself or a home dot-dir."""
    for parent in path.parents:
        if parent == parent.parent or (home is not None and parent == home):
            return None
        if (parent / ".git").exists():
            if home is not None and home in parent.parents and parent.relative_to(home).parts[0].startswith("."):
                return None
            return parent
    return None


def shared_path(value: str, home: Path | None) -> str | None:
    """Project-relative form of an absolute path; None when it is outside any project."""
    if not _is_absolute(value):
        return value
    path = Path(os.path.expanduser(value))
    root = _project_root(path, home)
    if root is None:
        return None
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return None


def short_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _fix_provenance(container: dict[str, Any], home: Path | None) -> dict[str, Any]:
    out = dict(container)
    if isinstance(out.get("source_path"), str):
        new = shared_path(out["source_path"], home)
        if new is None:
            out.pop("source_path")
        else:
            out["source_path"] = new
    if isinstance(out.get("session_id"), str):
        out["session_id"] = short_hash(out["session_id"])
    return out


def _fix_sources(sources: list[Any], home: Path | None) -> list[Any]:
    kept: list[Any] = []
    for entry in sources:
        res = entry.get("resource") if isinstance(entry, dict) else None
        if isinstance(res, str) and res.startswith("session:"):
            entry = {**entry, "resource": "session:" + short_hash(res[len("session:"):])}
        elif isinstance(res, str) and _is_absolute(res):
            new = shared_path(res, home)
            if new is None:
                continue
            entry = {**entry, "resource": new}
        kept.append(entry)
    return kept


def _rewrite_provenance(text: str, fm: dict[str, Any], home: Path | None) -> str:
    """Rewrite source_path / session_id (top level, provenance, sources[]) in the frontmatter."""
    updates: dict[str, Any] = {}
    present = {k: fm[k] for k in PRIVATE_FIELDS if k in fm}
    fixed = _fix_provenance(present, home)
    for key, old in present.items():
        if fixed.get(key) != old:
            updates[key] = fixed.get(key, okf._DELETE)
    prov = fm.get("provenance")
    if isinstance(prov, dict) and _fix_provenance(prov, home) != prov:
        updates["provenance"] = _fix_provenance(prov, home)
    sources = fm.get("sources")
    if isinstance(sources, list) and _fix_sources(sources, home) != sources:
        updates["sources"] = _fix_sources(sources, home) or okf._DELETE
    return okf._with_frontmatter(text, updates) if updates else text


def _normalize(name: Any) -> str:
    return str(name or "").strip().lower()


def _in_excluded_project(fm: dict[str, Any], rel_parts: tuple[str, ...], excluded: set[str]) -> bool:
    if not excluded:
        return False
    names = {_normalize(fm.get(k)) for k in _PROJECT_KEYS}
    if len(rel_parts) > 2:  # documents/<subfolder>/.../<file>
        names.add(_normalize(rel_parts[1]))
    return bool(names & excluded)


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


@dataclass
class Decision:
    allowed: bool
    reasons: list[str] = field(default_factory=list)
    text: str = ""
    kind: str = "note"
    # What differs between the local file and the shared text.
    private_stripped: bool = False
    paths_rewritten: bool = False


def _held(kind: str, *reasons: str, **flags: bool) -> Decision:
    return Decision(False, list(reasons), "", kind, **flags)


def _read(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _shared_text(text: str, home_re: re.Pattern[str] | None) -> tuple[str, bool, bool]:
    stripped = _plugin_module("privacy_filter").strip_private(text)
    out = home_re.sub("~", stripped) if home_re else stripped
    return out, stripped != text, out != stripped


def gate(
    path: Path,
    kb: Path,
    *,
    exclude_projects: Iterable[str] = (),
    home: Path | None = None,
    scan: GitleaksScan | None = None,
    _notes: dict[Path, Decision] | None = None,
) -> Decision:
    """May path (a file in KB kb) be shared, and as what text. Never writes."""
    path, kb = Path(path), Path(kb)
    home = Path.home() if home is None else home
    try:
        rel = path.relative_to(kb).as_posix()
    except ValueError:
        return _held("other", "never_shared:outside_kb")
    kind = classify(rel)
    if kind not in ("note", "sidecar"):
        return _held(kind, f"never_shared:{kind}")
    if path.is_symlink():
        return _held(kind, "symlink")
    raw = _read(path)
    if raw is None:
        return _held(kind, "unreadable")
    home_re = _home_pattern(home)
    if kind == "sidecar":
        return _gate_sidecar(path, kb, raw, home_re, exclude_projects, home, scan, _notes)

    if not okf.has_frontmatter(raw):
        return _held(kind, "no_frontmatter")
    try:
        fm, _body = okf.parse_note(raw)
    except ValueError:
        return _held(kind, "frontmatter_unparseable")
    reasons: list[str] = []
    if _normalize(fm.get("visibility")) == "local":
        reasons.append("visibility_local")
    excluded = {_normalize(p) for p in exclude_projects if _normalize(p)}
    if _in_excluded_project(fm, PurePosixPath(rel).parts, excluded):
        reasons.append("excluded_project")
    if reasons:
        return _held(kind, *reasons)

    try:
        rewritten = _rewrite_provenance(raw, fm, home)
    except ValueError:
        return _held(kind, "frontmatter_unparseable")
    text, stripped, home_changed = _shared_text(rewritten, home_re)
    try:
        if not okf.has_frontmatter(text):
            raise ValueError("frontmatter lost")
        okf.parse_note(text)
    except ValueError:
        return _held(kind, "frontmatter_broken_by_strip", private_stripped=stripped)
    paths = rewritten != raw or home_changed
    if secrets := secret_reasons(text, scan):
        return _held(kind, *secrets, private_stripped=stripped, paths_rewritten=paths)
    return Decision(True, [], text, kind, private_stripped=stripped, paths_rewritten=paths)


def _gate_sidecar(path, kb, raw, home_re, exclude_projects, home, scan, notes) -> Decision:
    note = path.with_name(path.name[: -len(SIDECAR_SUFFIX)] + ".md")
    if not note.is_file():
        return _held("sidecar", "orphan_sidecar")
    owner = notes.get(note) if notes is not None else None
    if owner is None:
        owner = gate(note, kb, exclude_projects=exclude_projects, home=home, scan=scan)
    if not owner.allowed:
        return _held("sidecar", "note_held")
    text, stripped, home_changed = _shared_text(raw, home_re)
    if secrets := secret_reasons(text, scan):
        return _held("sidecar", *secrets)
    return Decision(True, [], text, "sidecar", private_stripped=stripped, paths_rewritten=home_changed)


# ---------------------------------------------------------------------------
# Whole-KB report (what 'sync check' prints)
# ---------------------------------------------------------------------------


def _tally(decisions: list[Decision]) -> dict[str, Any]:
    by_reason: dict[str, int] = {}
    for d in decisions:
        if not d.allowed:
            for reason in d.reasons:
                by_reason[reason] = by_reason.get(reason, 0) + 1
    shared = [d for d in decisions if d.allowed]
    return {
        "total": len(decisions),
        "share": len(shared),
        "held": len(decisions) - len(shared),
        "held_by_reason": dict(sorted(by_reason.items())),
        "private_spans_stripped": sum(d.private_stripped for d in shared),
        "paths_rewritten": sum(d.paths_rewritten for d in shared),
    }


def scan_kb(
    kb: Path,
    *,
    exclude_projects: Iterable[str] = (),
    home: Path | None = None,
    scan: GitleaksScan | None = None,
) -> dict[str, Any]:
    """Read-only report over every file in kb: counts only, no names."""
    kb = Path(kb)
    excluded = list(exclude_projects)
    candidates: dict[str, list[Path]] = {"note": [], "sidecar": []}
    never: dict[str, int] = {}
    for root, dirs, files in os.walk(kb, followlinks=False):
        dirs.sort()
        for name in sorted(files):
            file = Path(root) / name
            kind = classify(file.relative_to(kb).as_posix())
            if kind in candidates:
                candidates[kind].append(file)
            else:
                never[kind] = never.get(kind, 0) + 1
    notes = {p: gate(p, kb, exclude_projects=excluded, home=home, scan=scan) for p in candidates["note"]}
    sidecars = [
        gate(p, kb, exclude_projects=excluded, home=home, scan=scan, _notes=notes)
        for p in candidates["sidecar"]
    ]
    return {
        "notes": _tally(list(notes.values())),
        "sidecars": _tally(sidecars),
        "never_shared": dict(sorted(never.items())),
        "gitleaks": "used" if gitleaks_available() else "absent",
        "excluded_projects": len({_normalize(p) for p in excluded if _normalize(p)}),
    }
