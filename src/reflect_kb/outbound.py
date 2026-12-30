"""Outbound privacy gate: what may leave this machine, and in what form.

gate(path, kb) answers for ONE file in a KB and returns a Decision whose
.text is the exact content that would be shared. It reads the KB and never
writes it, never touches the network, and never changes the local note: the
shared copy differs from the local note (paths, private spans), so a caller
must treat Decision.text as the shared form and never write it back. Slice 3
commits Decision.text only, never the local file; the KB .gitignore is a
second net, not the gate.

Default deny. Only note markdown under documents/ (top level and its non-local
subfolders) and their .entities.yaml sidecars are candidates; everything else
is a never-shared class (see classify). A candidate is held back whole for
visibility other than shared, an excluded project, a secret hit, no secret
scanner, unparseable frontmatter, an unreadable, oversized or symlinked file,
or a path that runs through a symlink. A hit never redacts and shares; it
holds the note. Only these edits reach the shared copy: <private> spans
removed, source_path made project-relative (or dropped), session_id hashed
(unsalted sha256, first 12 hex chars: linkable by anyone who holds the local
transcript names), the home prefix written as "~".

Known limits: host names, account names inside text, and ids in a note body
pass through unchanged.
"""

from __future__ import annotations

import datetime
import errno
import hashlib
import importlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import unicodedata
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import unquote

import yaml

from reflect_kb import okf
from reflect_kb.note_identity import LOCK_NAME
from reflect_kb.plugin_scripts import plugin_module

# reflect_kb.issues re-exports the sanitize function over its module name.
_sanitize = importlib.import_module("reflect_kb.issues.sanitize")

DOCUMENTS_DIR = "documents"
SIDECAR_SUFFIX = ".entities.yaml"
PRIVATE_FIELDS = ("source_path", "session_id")
GITLEAKS_TIMEOUT_S = 30
MAX_NOTE_BYTES = 2 * 1024 * 1024
SHARED_VISIBILITY = frozenset({"shared", "public"})

# Frontmatter keys that name the project a note belongs to.
_PROJECT_KEYS = ("project", "project_id")

GitleaksScan = Callable[[str], "str | None"]


class OutboundConfigError(ValueError):
    """The sync config cannot be read or is malformed; the gate refuses to run."""


class SyncSettingsRefused(OutboundConfigError):
    """A setting that differs per writer is present: commit paths refuse rather than guess whose rules apply."""

    kind = ""


class ProjectSyncSettings(SyncSettingsRefused):
    """./.reflect.toml sets a sync.* key (it belongs to the folder a write ran from)."""

    kind = "project"


class EnvSyncSettings(SyncSettingsRefused):
    """REFLECT_SYNC_EXCLUDE_PROJECTS is set (it belongs to one process)."""

    kind = "env"


# ---------------------------------------------------------------------------
# What is never shared
# ---------------------------------------------------------------------------

def _any_case(word: str) -> str:
    """A gitignore glob that matches word in any letter case (the gate folds case)."""
    return "".join(f"[{c.upper()}{c.lower()}]" if c.isalpha() else c for c in word)


# Allow-first: git sees only notes and sidecars. A later pattern wins, and git
# cannot re-include a file whose parent directory is excluded, so each
# re-ignored directory stays closed.
_GITIGNORE = (
    "/*",
    "!/.gitignore",
    "!/documents/",
    "/documents/**",
    "!/documents/**/",
    f"!/documents/**/*{_any_case('.md')}",
    f"!/documents/**/*{_any_case('.entities.yaml')}",
    f"/documents/{_any_case('memories')}/",
    "/documents/**/.*",
    f"/documents/**/{_any_case('archived')}/",
    f"/documents/**/{_any_case('review-queue')}/",
    "/documents/**/__pycache__/",
)


def kb_gitignore_lines() -> list[str]:
    """The KB repo ignore list: everything except notes and their sidecars."""
    return list(_GITIGNORE)


def kb_gitignore_text() -> str:
    return "\n".join(kb_gitignore_lines()) + "\n"


def _name_class(name: str) -> str | None:
    n = name.casefold()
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


_DIR_CLASS = {
    ".git": "git_metadata",
    ".forgotten": "forgotten",
    "archived": "archived",
    "review-queue": "review_queue",
    "__pycache__": "cache",
}
_TOP_CLASS = {
    "shards": "shards",
    ".venv": "cache",
    ".cache": "cache",
    "qmd": "index",
    ".qmd": "index",
}


def classify(rel: str) -> str:
    """'note', 'sidecar', or the never-shared class of a KB-relative path.

    Folder and file names compare case-insensitively (a case-insensitive file
    system reads Memories/ as memories/). Only the exact folder documents/
    holds candidates.
    """
    parts = PurePosixPath(rel.replace(os.sep, "/")).parts
    if not parts or ".." in parts or parts[0].startswith("/"):
        return "other"
    low = tuple(p.casefold() for p in parts)
    name = low[-1]
    for comp in low[:-1]:
        if comp in _DIR_CLASS:
            return _DIR_CLASS[comp]
    top = low[0]
    if top == DOCUMENTS_DIR and len(parts) > 1:
        if parts[0] != DOCUMENTS_DIR:
            return "other"
        inner = low[1:]
        if inner[0] == "memories" and len(inner) > 1:
            return "raw_originals"
        if any(c.startswith(".") for c in inner):
            return "hidden"
        if name.endswith(".md"):
            return "note"
        if name.endswith(SIDECAR_SUFFIX):
            return "sidecar"
        return _name_class(name) or "other"
    if top.startswith("nano_graphrag_cache"):
        return "index"
    if top in _TOP_CLASS:
        return _TOP_CLASS[top]
    return _name_class(name) or "other"


# ---------------------------------------------------------------------------
# Plugin modules (stdlib-only scripts shipped beside the hooks) and config
# ---------------------------------------------------------------------------


_plugin_module = plugin_module


@dataclass(frozen=True)
class Policy:
    """What the owner configured: projects that stay local, and the scanner opt-out."""

    exclude_projects: frozenset[str] = frozenset()
    allow_without_gitleaks: bool = False
    warnings: tuple[str, ...] = field(default=(), compare=False)

    def __post_init__(self) -> None:
        for name in self.exclude_projects:
            if problem := _bad_exclusion(name):
                raise OutboundConfigError(f"a sync.exclude_projects entry {problem}")


def _bad_exclusion(name: str) -> str | None:
    """Why a name cannot be an exclusion. The text never repeats the name: reports are counts only."""
    if re.search(r"[,;\r\n]", name):
        return "looks like two names: list each name on its own"
    try:
        if not _folders(name):
            return "is empty once normalised (a bare separator or zero-width text): it would match nothing"
    except _UndecodableValue:
        return "does not settle under percent-decoding, so it could not be matched"
    return None


def load_policy(*, user_only: bool = False) -> Policy:
    """Read the sync policy from every reflect.toml layer plus the environment.

    user_only is what every commit path uses (commit on write, retries, --commit-existing): the
    policy then comes from the user-level config files only, the same for every writer. A
    ./.reflect.toml that sets any sync.* key raises ProjectSyncSettings, and a set
    REFLECT_SYNC_EXCLUDE_PROJECTS raises EnvSyncSettings: neither is the same for every writer.

    Exclusions are the union of all layers (a layer can only add). The opt-out
    sync.allow_without_gitleaks is read from user-level layers only: a
    ./.reflect.toml belongs to whatever folder the process runs in, so it must
    not be able to switch the scanner requirement off (it is ignored, with a
    warning). A layer that cannot be read or parsed, or a value of the wrong
    type, raises OutboundConfigError.
    """
    cfg = _plugin_module("reflect_config")
    try:
        if user_only and (refusal := cfg.sync_refusal()):
            raise (ProjectSyncSettings if refusal[0] == "project" else EnvSyncSettings)(refusal[1])
        lists = cfg.layer_values("sync", "exclude_projects")
        flags = cfg.layer_values("sync", "allow_without_gitleaks")
    except cfg.ConfigError as exc:
        # the file path can hold a project name (a folder under the project layer): name the layer instead
        raise OutboundConfigError(f"sync config, {exc.label}: {exc.reason}") from exc
    if user_only:
        lists = [(level, v) for level, v in lists if level != "project"]
        flags = [(level, v) for level, v in flags if level != "project"]
    values = [(f"sync.exclude_projects ({level} layer)", v) for level, v in lists]
    env = None if user_only else cfg.getenv("REFLECT_SYNC_EXCLUDE_PROJECTS")
    if env:
        values.append(("REFLECT_SYNC_EXCLUDE_PROJECTS", cfg.split_exclude_names(env)))
    names: set[str] = set()
    for where, value in values:
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise OutboundConfigError("sync.exclude_projects must be a list of strings")
        for position, v in enumerate(value, 1):
            # an entry is named by its place, never by its value: the report must stay counts only
            if v.strip() and (problem := _bad_exclusion(v)):
                raise OutboundConfigError(f"{where} entry {position} {problem}")
        names |= {v.strip().casefold() for v in value if v.strip()}
    allow = False
    warnings: list[str] = []
    for level, flag in flags:
        if level == "project":
            warnings.append("sync.allow_without_gitleaks in ./.reflect.toml is ignored: "
                            "set it in a user-level reflect.toml")
        elif not isinstance(flag, bool):
            raise OutboundConfigError("sync.allow_without_gitleaks must be true or false")
        else:
            allow = flag
    return Policy(frozenset(names), allow, tuple(warnings))


def load_stored_policy() -> Policy:
    """The policy every commit path uses: the one stored with the outbox at init (or the last
    policy --refresh). It reads no config file, no environment variable and no working folder, so
    two writers can never decide differently. Refuses (SyncSettingsRefused) while a project-level
    sync.* key or REFLECT_SYNC_EXCLUDE_PROJECTS exists; OutboundConfigError when the file is damaged."""
    cfg = _plugin_module("reflect_config")
    if refusal := cfg.sync_refusal():
        raise (ProjectSyncSettings if refusal[0] == "project" else EnvSyncSettings)(refusal[1])
    try:
        data = _plugin_module("sync_queue").read_policy()
    except ValueError as exc:
        raise OutboundConfigError(str(exc)) from exc
    return Policy(frozenset(data["exclude_projects"]), data["allow_without_gitleaks"])


def policy_digest(policy: Policy) -> str:
    return _plugin_module("sync_queue").policy_hash(sorted(policy.exclude_projects), policy.allow_without_gitleaks)


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------

# gitleaks skips any line carrying this marker, stdin included, so a quoted marker would hide a key.
_GITLEAKS_ALLOW = re.compile(r"(?i)gitleaks\s*:\s*allow")
_PRIVATE_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY")
_URL_CREDENTIALS = re.compile(r"\b[A-Za-z][A-Za-z0-9+.\-]*://[^\s/:@]+:[^\s/@]+@")
_PASSWORD_ASSIGNMENT = re.compile(r"(?i)\b(?:password|passwd|pwd)\b\s*[:=]\s*['\"]?[^\s'\"<>(){}\[\],;]")


def gitleaks_available() -> bool:
    return shutil.which("gitleaks") is not None


_FRAME_LINES = 50                              # neutral lines in front of every scanned text


def _frame(text: str, mark: str) -> tuple[str, int]:
    """The text as it is handed to the scanner: neutral lines in front, one marker line at the end. Returns (payload, the number of
    the marker line). The scanner must report the marker line; a text for which it does not was not read."""
    head = "".join(f"reflect scan frame line {i:02d}\n" for i in range(_FRAME_LINES))
    body = text if text.endswith("\n") or not text else text + "\n"
    payload = head + body + f"reflect scan frame end\n{mark}\n"       # a neutral line between: the text can never run into the marker
    return payload, payload[: payload.index(mark)].count("\n") + 1


def _new_mark() -> str:
    """A random marker the scanner always finds. Drawn again until it has enough different characters, so it is never too plain
    for the rule that finds it."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
    while True:
        body = "".join(secrets.choice(alphabet) for _ in range(16))
        if len(set(body)) >= 11:
            return "AKIA" + body


def _verdict(lines: list[int] | None, marker_line: int) -> str | None:
    """The scanner's lines for one text: a finding anywhere else is a secret, the marker line alone is clean, and no marker line
    means the text was not read, which is an error (held), never clean."""
    if lines is None:
        return "scan_error:gitleaks"
    if any(n != marker_line for n in lines):
        return "secret:gitleaks"
    return None if marker_line in lines else "scan_error:gitleaks"


def _report_lines(path: Path) -> list[tuple[str, int]] | None:
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
        return [(str(item.get("File", "")), int(item["StartLine"])) for item in found]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def gitleaks_scan(text: str) -> str | None:
    """A hold reason from gitleaks on text (fed on stdin), or None when clean.

    A scanner failure holds the note: a scan that did not run cannot clear it, and neither can one that did not read the text.
    """
    binary = shutil.which("gitleaks")
    if binary is None:
        return "scan_error:gitleaks"  # callers check availability first, so it vanished mid-run
    # An empty cwd and no GITLEAKS_* variables: a .gitleaks.toml, .gitleaksignore or
    # GITLEAKS_CONFIG in the caller's folder must not be able to allowlist a hit.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GITLEAKS")}
    mark = _new_mark()
    payload, marker_line = _frame(text, mark)
    try:
        with tempfile.TemporaryDirectory(prefix="reflect-outbound-") as empty:
            report = Path(empty) / "report.json"
            done = subprocess.run(
                [binary, "stdin", "--no-banner", "--redact", "--exit-code", "1", "--log-level", "error",
                 "--report-format", "json", "--report-path", str(report)],
                input=payload.encode("utf-8"), capture_output=True, timeout=GITLEAKS_TIMEOUT_S,
                check=False, cwd=empty, env=env)
            found = _report_lines(report) if done.returncode == 1 else None
    except (OSError, subprocess.SubprocessError):
        return "scan_error:gitleaks"
    if done.returncode not in (0, 1):
        return "scan_error:gitleaks"
    return _verdict(None if found is None else [n for _f, n in found], marker_line)


GITLEAKS_BATCH_FILES = 400                   # texts per scanner run (one process for this many)
GITLEAKS_BATCH_BYTES = 16 * 1024 * 1024
SCAN_GROUP = 400                             # notes judged per primed scanner run: bounds the texts held at once


def gitleaks_scan_many(texts: Iterable[str]) -> dict[str, str | None]:
    """text -> the same verdict gitleaks_scan gives it, for many texts with few scanner runs: each text is a file of its own in a
    private empty folder (neutral names, no config), the scanner runs over the folder once, and each finding is read back to the
    file it names. Nothing is remembered after the call. A text for which the run does not show that it was read, a run that
    did not give a 0 or 1, or a report that cannot be read, is scanned alone, as before, so no text is ever cleared that the
    single run would not clear."""
    unique = list(dict.fromkeys(texts))
    out: dict[str, str | None] = {}
    binary = shutil.which("gitleaks")
    if binary is None:
        return {t: gitleaks_scan(t) for t in unique}
    alone = [t for t in unique if "\x00" in t or not t]
    group: list[str] = []
    size = 0
    batches: list[list[str]] = []
    for text in (t for t in unique if t not in set(alone)):
        group.append(text)
        size += len(text)
        if len(group) >= GITLEAKS_BATCH_FILES or size >= GITLEAKS_BATCH_BYTES:
            batches.append(group)
            group, size = [], 0
    if group:
        batches.append(group)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GITLEAKS")}
    for batch in batches:
        verdicts = _scan_folder(binary, env, batch)
        for text in batch:
            if verdicts is not None and verdicts.get(text, "?") != "?":
                out[text] = verdicts[text]
            else:
                alone.append(text)
    for text in alone:
        out[text] = gitleaks_scan(text)
    return out


def _scan_folder(binary: str, env: dict[str, str], batch: list[str]) -> dict[str, str | None] | None:
    """text -> verdict for the texts of this batch that the run shows it read; a text missing from the result was not read."""
    mark = _new_mark()
    lines_of: list[int] = []
    try:
        with tempfile.TemporaryDirectory(prefix="reflect-outbound-") as tmp:
            folder = Path(tmp) / "texts"
            folder.mkdir()
            for i, text in enumerate(batch):
                payload, marker_line = _frame(text, mark)
                lines_of.append(marker_line)
                (folder / f"t{i:06d}.txt").write_bytes(payload.encode("utf-8"))
            report = Path(tmp) / "report.json"
            done = subprocess.run(
                [binary, "dir", ".", "--no-banner", "--redact", "--exit-code", "1", "--log-level", "error",
                 "--report-format", "json", "--report-path", str(report)],
                capture_output=True, timeout=GITLEAKS_TIMEOUT_S * max(1, len(batch) // 20 + 1), check=False, cwd=folder, env=env)
            found = _report_lines(report) if done.returncode == 1 else None
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode not in (0, 1) or found is None:
        return None
    seen: dict[int, list[int]] = {}
    for name, line in found:
        base = Path(name).name
        if not (base.startswith("t") and base.endswith(".txt") and base[1:-4].isdigit() and int(base[1:-4]) < len(batch)):
            return None                                       # a finding that cannot be placed: scan every text alone
        seen.setdefault(int(base[1:-4]), []).append(line)
    out: dict[str, str | None] = {}
    for i, text in enumerate(batch):
        verdict = _verdict(seen.get(i), lines_of[i])
        if verdict != "scan_error:gitleaks":                  # not read: left out, so it is scanned alone
            out[text] = verdict
    return out


class BatchScan:
    """A scanner for the texts of one batch: prime() scans them all at once, and a text that was primed gets its verdict from that run;
    any other text is scanned alone. It lives as long as the batch: nothing is kept for a later one."""

    def __init__(self) -> None:
        self._verdicts: dict[str, str | None] = {}

    def prime(self, texts: Iterable[str]) -> None:
        self._verdicts = gitleaks_scan_many(texts)

    def __call__(self, text: str) -> str | None:
        return self._verdicts[text] if text in self._verdicts else gitleaks_scan(text)


def primed_scan(scan: GitleaksScan | None, run: Callable[[GitleaksScan], object]) -> GitleaksScan | None:
    """The scanner to use for a batch of gates. run(collector) must perform the same gates with the collector in place of the
    scanner (its results are thrown away); the texts the gates would scan are then scanned together. A scanner given by the
    caller (tests), or no gitleaks, leaves things as they were."""
    if scan is not None or not gitleaks_available():
        return scan
    seen: list[str] = []

    def collect(text: str) -> None:
        seen.append(text)

    run(collect)
    batch = BatchScan()
    batch.prime(seen)
    return batch


def secret_reasons(
    texts: Iterable[str], scan: GitleaksScan | None = None, *, allow_without_scanner: bool = False,
) -> list[str]:
    """Why these texts must be held back for secrets; [] when nothing matched.

    Without gitleaks only the built-in patterns run, so the gate holds with
    no_scanner unless the owner opted out (sync.allow_without_gitleaks).
    """
    runner = scan if scan is not None else (gitleaks_scan if gitleaks_available() else None)
    scrub = _plugin_module("silent_fail").scrub_secrets
    reasons: list[str] = []

    def add(reason: str) -> None:
        if reason not in reasons:
            reasons.append(reason)

    for text in texts:
        if scrub(text) != text:
            add("secret:scrub")
        for kind in sorted(_sanitize.secret_hits(text)):
            add(f"secret:{kind}")
        if _GITLEAKS_ALLOW.search(text):
            add("secret:gitleaks_allow_marker")
        if _PRIVATE_KEY_BEGIN.search(text):
            add("secret:private_key_block")
        if _URL_CREDENTIALS.search(text):
            add("secret:url_credentials")
        if _PASSWORD_ASSIGNMENT.search(text):
            add("secret:password_assignment")
        if runner is not None and (hit := runner(text)):
            add(hit)
    if runner is None and not allow_without_scanner:
        add("no_scanner")
    return reasons


# ---------------------------------------------------------------------------
# The shared form of a note
# ---------------------------------------------------------------------------

_WINDOWS_HOME = r"[A-Za-z]:[\\/]Users[\\/][^\\/\s]+"
_GENERIC_HOME = re.compile(r"(?<![\w.-])(?:" + _sanitize.HOME_PATH_RE.pattern + "|" + _WINDOWS_HOME + ")")


# A project folder under .claude/projects is the working path with every non-alphanumeric turned into "-".
# Only that place is scrubbed: elsewhere "-home-x" or "-root" is ordinary text (flags, URLs).
_CLAUDE_PROJECTS = r"(?:(?<=\.claude/projects/)|(?<=\.claude\\projects\\))"
_GENERIC_MUNGED_HOME = re.compile(_CLAUDE_PROJECTS + r"-(?:home|Users)-[A-Za-z0-9_]+")


def _munged_home_pattern(home: Path | None) -> re.Pattern[str] | None:
    if home is None or len(home.parts) < 3:
        return None
    munged = re.sub(r"[^A-Za-z0-9]", "-", str(home))
    return re.compile(_CLAUDE_PROJECTS + re.escape(munged) + r"(?![A-Za-z0-9_.])")


def _home_pattern(home: Path | None) -> re.Pattern[str] | None:
    if home is None or len(home.parts) < 2:
        return None
    forms = sorted({str(home), home.as_posix()}, key=len, reverse=True)
    return re.compile(r"(?<![\w.-])(?:" + "|".join(map(re.escape, forms)) + r")(?![\w-])")


_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]+:")
_DRIVE_RELATIVE = re.compile(r"^[A-Za-z]:(?![\\/])")


def _is_absolute(value: str) -> bool:
    return value.startswith(("/", "~")) or PureWindowsPath(value).is_absolute()


def _segments(value: str) -> list[str]:
    return [s for s in re.split(r"[\\/]+", value) if s]


def shared_path(value: str, home: Path | None, labels: frozenset[str] = frozenset()) -> str | None:
    """Project-relative form of an absolute path, by string ops only (nothing is probed).

    The project root is the first folder named like the note's project (after
    the home prefix); a path with no such folder is dropped (None).
    """
    segs = _segments(value)
    if ".." in segs or _DRIVE_RELATIVE.match(value) or _SCHEME.match(value):
        return None
    if not _is_absolute(value):
        return value
    start = 0
    if home is not None and value.startswith((str(home), home.as_posix())):
        start = len(home.parts) - (1 if home.anchor else 0)
    elif _sanitize.HOME_PATH_RE.match(value):
        start = 2
    for i in range(start, len(segs) - 1):
        if segs[i].casefold() in labels:
            return "/".join(segs[i + 1:])
    return None


def short_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


class _RewriteUnverified(ValueError):
    """The rewrite could not be applied or checked cleanly."""


class _UnsupportedIdentifier(ValueError):
    """A provenance value of a type or shape the gate cannot rewrite."""


def _ci_keys(mapping: dict[Any, Any], name: str) -> list[Any]:
    """Actual keys of mapping that equal name in any letter case."""
    return [k for k in mapping if str(k).strip().casefold() == name]


def _ci_values(mapping: dict[Any, Any], *names: str) -> list[Any]:
    return [mapping[k] for name in names for k in _ci_keys(mapping, name)]


def _fix_resource(res: Any, home: Path | None, labels: frozenset[str]) -> str | None:
    """The shared form of a resource value, or None when it must go."""
    if not isinstance(res, str):
        raise _UnsupportedIdentifier("resource")
    if res.startswith("session:"):
        return "session:" + short_hash(res[len("session:"):])
    return shared_path(res, home, labels)


def _fix_provenance(container: dict[str, Any], home: Path | None, labels: frozenset[str]) -> dict[str, Any]:
    """Rewrite source_path, session_id and resource in this mapping and in every mapping below it."""
    out = dict(container)
    for key in _ci_keys(out, "source_path"):
        path = out[key]
        if path is None:
            continue
        if not isinstance(path, str):
            raise _UnsupportedIdentifier("source_path")
        new = shared_path(path, home, labels)
        if new is None:
            out.pop(key)
        else:
            out[key] = new
    for key in _ci_keys(out, "session_id"):
        sid = out[key]
        if isinstance(sid, (int, float)) and not isinstance(sid, bool):
            sid = str(sid)
        if sid is None:
            continue
        if not isinstance(sid, str):
            raise _UnsupportedIdentifier("session_id")
        out[key] = short_hash(sid)
    for key in _ci_keys(out, "resource"):
        if out[key] is not None and (new := _fix_resource(out[key], home, labels)) is not None:
            out[key] = new
        elif out[key] is not None:
            out.pop(key)
    for key, value in out.items():
        out[key] = _fix_deep(value, home, labels)
    return out


def _fix_deep(value: Any, home: Path | None, labels: frozenset[str]) -> Any:
    if isinstance(value, dict):
        return _fix_provenance(value, home, labels)
    if isinstance(value, list):
        return [_fix_deep(v, home, labels) for v in value]
    return value


def _fix_sources(sources: Any, home: Path | None, labels: frozenset[str]) -> list[Any]:
    if sources is None:
        return []
    if not isinstance(sources, list):
        raise _UnsupportedIdentifier("sources")
    kept: list[Any] = []
    for entry in sources:
        if not isinstance(entry, dict):
            raise _UnsupportedIdentifier("sources entry")
        fixed = _fix_provenance(entry, home, labels)
        # an entry whose resource had to be dropped is dropped whole
        if not any(k in entry and entry[k] is not None and k not in fixed for k in _ci_keys(entry, "resource")):
            kept.append(fixed)
    return kept


# The one plain-string provenance accepted: the form an older auto-memory import wrote, a harness name and the file it
# came from. Anything else that is not a mapping stays held (fail closed). Its shared form has the project-relative path,
# which matches too, so the receiving machine's gate takes the copy unchanged.
_IMPORTED_PROVENANCE = re.compile(r"(claude|codex|copilot|gemini) auto-memory: ([^\s()]+) \(content_hash ([0-9a-f]{1,64})\)")


def _imported_once(value: str, home: Path | None, labels: frozenset[str]) -> str | None:
    match = _IMPORTED_PROVENANCE.fullmatch(value)
    if match is None:
        raise _UnsupportedIdentifier("provenance")
    name, path, digest = match.groups()
    if path.startswith("~/") and home is not None:
        path = home.as_posix() + path[1:]
    new = shared_path(path, home, labels)
    return None if new is None else f"{name} auto-memory: {new} (content_hash {digest})"


def _fix_imported_provenance(value: str, home: Path | None, labels: frozenset[str]) -> str | None:
    """The shared form of an imported provenance string: its path by the source_path rule; None when the path must go.
    The form must stay the same under a second pass (the receiving machine's gate), else it is dropped here."""
    new = _imported_once(value, home, labels)
    if new is None:
        return None
    try:
        again = _imported_once(new, None, labels)
    except _UnsupportedIdentifier:
        return None
    return new if again == new else None


def _rewrite_provenance(text: str, fm: dict[str, Any], home: Path | None, labels: frozenset[str]) -> str:
    """Rewrite source_path / session_id / resource anywhere in the frontmatter (best effort)."""
    imported: dict[Any, str | None] = {}
    for key in _ci_keys(fm, "provenance"):
        if isinstance(fm[key], str):
            imported[key] = _fix_imported_provenance(fm[key], home, labels)
        elif fm[key] is not None and not isinstance(fm[key], dict):
            raise _UnsupportedIdentifier("provenance")
    fixed = _fix_provenance(fm, home, labels)
    for key, new in imported.items():
        if new is None:
            fixed.pop(key)                       # like source_path: a path that cannot be made relative is dropped
        else:
            fixed[key] = new
    for key in _ci_keys(fm, "sources"):
        kept = _fix_sources(fm[key], home, labels)
        if fm[key] and not kept:  # dropped only when filtering emptied a list that had entries
            fixed.pop(key)
        elif fm[key]:
            fixed[key] = kept
    updates: dict[str, Any] = {}
    for key, old in fm.items():
        if key not in fixed:
            updates[key] = okf._DELETE
        elif fixed[key] != old:
            updates[key] = fixed[key]
    if not updates:
        return text
    try:
        return okf._with_frontmatter(text, updates, replace_only=True)
    except ValueError as exc:
        raise _RewriteUnverified(str(exc)) from exc


def _flatten(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, (list, tuple, set)):
        return [s for v in value for s in _flatten(v)]
    return [str(value).strip()]


def _project_labels(fm: dict[str, Any]) -> frozenset[str]:
    """Names the note gives its project: each value, and the last folder of a path value."""
    labels: set[str] = set()
    for value in _flatten(_ci_values(fm, *_PROJECT_KEYS)):
        if value:
            labels.add(value.casefold())
            if segs := _segments(value):
                labels.add(segs[-1].casefold())
    return frozenset(labels)


def _tokens(value: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", value.casefold()) if t]


_Alts = tuple[str, ...]


def _alts(folder: str) -> _Alts:
    """The folder, and without a trailing .git when it has one."""
    return (folder, folder[:-4]) if folder.endswith(".git") and len(folder) > 4 else (folder,)


def _same_folder(a: _Alts, b: _Alts) -> bool:
    return a[0] == b[0] or (len(a) + len(b) > 2 and not set(a).isdisjoint(b))


def _in_a_row(want: Sequence[_Alts], have: Sequence[_Alts]) -> bool:
    n = len(want)
    return any(all(_same_folder(w, have[i + j]) for j, w in enumerate(want)) for i in range(len(have) - n + 1))


class _UndecodableValue(ValueError):
    """Text that is still changing after the percent-decode cap: it cannot be judged, so it is held."""


_DECODE_PASSES = 10


def _normalised(raw: str) -> str:
    """The text a person would read: percent-decoded, NFKC, no zero-width or other format characters."""
    text = raw
    for _ in range(_DECODE_PASSES):  # an encoded %252F decodes until it is stable
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
    else:
        if unquote(text) != text:
            raise _UndecodableValue("still changing after the percent-decode cap")
    text = unicodedata.normalize("NFKC", text)
    return "".join(c for c in text if unicodedata.category(c) != "Cf").casefold()


_FOLDER_SEPARATORS = re.compile(r"[\\/,:;=?&#\r\n\x0b\x0c\x85\u2028\u2029]+")


def _folders(raw: str) -> list[str]:
    """The value split into folders (a trailing .git is handled when two folders are compared)."""
    return [f for f in (p.strip() for p in _FOLDER_SEPARATORS.split(_normalised(raw))) if f]


def _names_excluded(strings: Iterable[str], excluded: frozenset[str]) -> bool:
    """Does any scalar name an excluded project? Each is normalised, then split into folders.

    A folder equals the excluded name (a name written as a path, code/x, needs its folders in a row).
    A folder with a dash and no space also holds the name's words in a row: Claude names a project
    folder after the working path with every character that is not a letter or digit turned into
    "-" (-home-bob-x, C--Users-bob-x), so the name cannot be read back exactly. A value with spaces
    is prose: it only counts when a whole piece between separators equals the name. A name with no
    ASCII letter or digit has no words, so it matches by equality only.
    """
    wanted = [([_alts(f) for f in _folders(name)], _tokens(_normalised(name))) for name in excluded]
    for raw in strings:
        for folders in _folder_lists(raw):
            have = [_alts(f) for f in folders]
            for want, words in wanted:
                if want and _in_a_row(want, have):
                    return True
                if words and any(
                    "-" in f and not re.search(r"\s", f) and _in_a_row_words(words, _tokens(f)) for f in folders
                ):
                    return True
    return False


# What may wrap a path in prose or markup. Quotes of every style count in both directions (a Swedish "x" opens
# with the mark that closes an English one). A leading "." or "!" is part of a name (.secret), so it is never
# taken off the front; closing punctuation may follow the end.
_QUOTES = "\"'`\u201c\u201d\u201e\u201a\u2018\u2019\u00ab\u00bb\u2039\u203a"
_WRAP_OPEN = _QUOTES + "([{<*_|~"
_WRAP_CLOSE = _QUOTES + ")]}>*_|~.,;:!?"
_PIECE_SPLIT = re.compile(r"\s+|\]\(|=")
_MAX_FORMS = 48


def _unwrapped(piece: str) -> set[str]:
    """The piece, its fully unwrapped forms, and the forms between, as wrappers come off its ends one at a time.

    The fully unwrapped forms always come first, so a path buried under any number of wrappers is tested;
    the one-at-a-time forms (the original is never replaced: .secret, [x]) are cut off at _MAX_FORMS.
    """
    left = piece.lstrip(_WRAP_OPEN)
    forms = {f for f in (piece, left, piece.rstrip(_WRAP_CLOSE), left.rstrip(_WRAP_CLOSE)) if f}
    queue = deque([piece])
    while queue:
        p = queue.popleft()
        for q in ((p[1:] if p[:1] and p[0] in _WRAP_OPEN else None),
                  (p[:-1] if p[-1:] and p[-1] in _WRAP_CLOSE else None)):
            if q and q not in forms:
                if len(forms) >= _MAX_FORMS:  # checked at every insertion, so the bound is exact
                    return forms
                forms.add(q)
                queue.append(q)
    return forms


def _folder_lists(raw: str) -> list[list[str]]:
    """The value's folders, and also those of each piece of it that is a path, in every unwrapped form."""
    text = _normalised(raw)
    lists = [_folders(raw)]
    for piece in _PIECE_SPLIT.split(text):
        if "/" in piece or "\\" in piece:
            lists.extend(_folders(form) for form in _unwrapped(piece) if form != text)
    return lists


def _in_a_row_words(want: Sequence[str], have: Sequence[str]) -> bool:
    n = len(want)
    return any(list(have[i:i + n]) == list(want) for i in range(len(have) - n + 1))


def _in_excluded_project(scalars: Iterable[str], rel_parts: tuple[str, ...], excluded: frozenset[str]) -> bool:
    """Judged on the note as written (every scalar as its text, before any rewrite), plus its folder path."""
    if not excluded:
        return False
    return _names_excluded([*scalars, "/".join(rel_parts[1:-1])], excluded)


_MERGE_TAG = "tag:yaml.org,2002:merge"
_STR_TAG = "tag:yaml.org,2002:str"
_MAX_DEPTH = 32
_RESOLVER = yaml.resolver.Resolver()


class _ExplicitKeyLoader(yaml.SafeLoader):
    """Notes the scanner meeting a `?` key indicator (implicit keys never come through fetch_key)."""

    explicit_key = False

    def fetch_key(self):
        self.explicit_key = True
        super().fetch_key()


def _plain_key(block: str, ev: yaml.ScalarEvent) -> bool:
    """A key written as a plain or single or double quoted string, with no escapes."""
    if ev.style is None:
        return _RESOLVER.resolve(yaml.ScalarNode, ev.value, ev.implicit) == _STR_TAG
    if ev.style == '"':
        return "\\" not in block[ev.start_mark.index:ev.end_mark.index]
    return ev.style == "'"


def _plain_yaml_reason(block: str, scalars: list[str] | None = None) -> str | None:
    """Decide from parser events (nothing is built) whether the block is plain YAML.

    Held: anchors, aliases, merge keys (yaml_alias); explicit tags, complex or
    explicit keys, keys that are not plain strings, nesting past _MAX_DEPTH
    (yaml_unsupported). Every scalar's text, as written, is added to scalars when given.
    """
    stack: list[list[Any]] = []

    def at_key() -> bool:
        return bool(stack) and stack[-1][0] == "m" and stack[-1][1] % 2 == 0

    def bump() -> None:
        if stack:
            stack[-1][1] += 1

    loader = _ExplicitKeyLoader(block)
    try:
        while loader.check_event():
            ev = loader.get_event()
            if loader.explicit_key:
                return "yaml_unsupported"
            if isinstance(ev, yaml.AliasEvent) or getattr(ev, "anchor", None) is not None:
                return "yaml_alias"
            tag = getattr(ev, "tag", None)
            if isinstance(ev, yaml.ScalarEvent) and (
                tag == _MERGE_TAG or (ev.value == "<<" and tag is None and ev.style is None)
            ):
                return "yaml_alias"
            if tag is not None:
                return "yaml_unsupported"
            if isinstance(ev, yaml.ScalarEvent):
                if at_key() and not _plain_key(block, ev):
                    return "yaml_unsupported"
                if scalars is not None:
                    scalars.append(ev.value)
                bump()
            elif isinstance(ev, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                if at_key():
                    return "yaml_unsupported"
                stack.append(["m" if isinstance(ev, yaml.MappingStartEvent) else "s", 0])
                if len(stack) > _MAX_DEPTH:
                    return "yaml_unsupported"
            elif isinstance(ev, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                stack.pop()
                bump()
    finally:
        loader.dispose()
    return None


def _yaml_shape_reason(block: str, scalars: list[str] | None = None) -> str | None:
    """Why a YAML block cannot be judged safely, or None (plain YAML, no repeated key)."""
    try:
        if reason := _plain_yaml_reason(block, scalars):
            return reason
        root = yaml.compose(block, Loader=yaml.SafeLoader)
    except RecursionError:
        return "yaml_unsupported"
    except (yaml.YAMLError, ValueError):
        return "frontmatter_unparseable"
    stack = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, yaml.MappingNode):
            keys = [str(k.value).strip().casefold() for k, _ in node.value]
            if len(keys) != len(set(keys)):
                return "duplicate_key"
            stack.extend(v for _, v in node.value)
        elif isinstance(node, yaml.SequenceNode):
            stack.extend(node.value)
    return None


def _visibility_reasons(fm: dict[str, Any]) -> list[str]:
    """Share only when visibility is absent or a known shared value; the key matches in any case."""
    reasons: list[str] = []
    for key, value in fm.items():
        if str(key).strip().casefold() != "visibility":
            continue
        v = value.strip().casefold() if isinstance(value, str) else None
        if v in SHARED_VISIBILITY:
            continue
        reason = "visibility_local" if v == "local" else "visibility_unknown"
        if reason not in reasons:
            reasons.append(reason)
    return reasons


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


def read_capped(path: Path) -> tuple[str | None, str | None]:
    """(text, None) or (None, hold reason): the gate's own bounded read, for callers that must not
    open a file the gate would refuse (a pipe, a link, an oversized file)."""
    return _read(path)


def _read(path: Path) -> tuple[str | None, str | None]:
    """(text, None) or (None, hold reason): a regular file, never through a symlink, capped."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        return None, "symlink" if exc.errno == errno.ELOOP else "unreadable"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "unreadable"
        if st.st_nlink > 1:  # a hard link can be a raw original under another name
            return None, "hardlink"
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read(MAX_NOTE_BYTES + 1)
    except OSError:
        return None, "unreadable"
    finally:
        os.close(fd)
    if len(data) > MAX_NOTE_BYTES:
        return None, "too_large"
    try:
        return data.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "unreadable"


def _is_plain_path(path: Path, kb: Path, rel: str) -> bool:
    """True when no folder on the way from the KB root to the file is a symlink."""
    return Path(os.path.realpath(path)) == Path(os.path.realpath(kb)) / rel


def _shared_text(
    text: str, home_re: re.Pattern[str] | None, munged_re: re.Pattern[str] | None = None,
) -> tuple[str, bool, bool]:
    stripped = _plugin_module("privacy_filter").strip_private(text)
    out = home_re.sub("~", stripped) if home_re else stripped
    out = _GENERIC_HOME.sub("~", out)
    out = _GENERIC_MUNGED_HOME.sub("-~", munged_re.sub("-~", out) if munged_re else out)
    return out, stripped != text, out != stripped


def _kind_or_other(path: Path, kb: Path) -> str:
    try:
        return classify(path.relative_to(kb).as_posix())
    except ValueError:
        return "other"


def gate(
    path: Path,
    kb: Path,
    *,
    policy: Policy | None = None,
    home: Path | None = None,
    scan: GitleaksScan | None = None,
    _notes: dict[Path, Decision] | None = None,
) -> Decision:
    """May path (a file in KB kb) be shared, and as what text. Never writes.

    policy defaults to the configured one; an unreadable config raises
    OutboundConfigError, so nothing is allowed on a guess. scan stands in for
    gitleaks (tests); without it gitleaks is used when on PATH.
    """
    policy = load_policy() if policy is None else policy
    try:
        return _gate(Path(path), Path(kb), policy, home, scan, _notes)
    except (OutboundConfigError, ImportError):
        raise  # a broken install or config is not a per-file hold: the scan must not look clean
    except _UndecodableValue:
        return _held(_kind_or_other(Path(path), Path(kb)), "undecodable_value")
    except Exception:  # noqa: BLE001  (fail closed: one bad file must never stop a scan)
        return _held(_kind_or_other(Path(path), Path(kb)), "gate_error")


def _gate(
    path: Path, kb: Path, policy: Policy, home: Path | None, scan: GitleaksScan | None,
    _notes: dict[Path, Decision] | None,
) -> Decision:
    home = Path.home() if home is None else home
    try:
        rel = path.relative_to(kb).as_posix()
    except ValueError:
        return _held("other", "never_shared:outside_kb")
    kind = classify(rel)
    if kind not in ("note", "sidecar"):
        return _held(kind, f"never_shared:{kind}")
    if not _is_plain_path(path, kb, rel):
        return _held(kind, "symlink")
    raw, why = _read(path)
    if raw is None:
        return _held(kind, why or "unreadable")
    home_re = _home_pattern(home)
    allow = policy.allow_without_gitleaks
    if kind == "sidecar":
        return _gate_sidecar(path, kb, raw, home_re, policy, home, scan, _notes)

    if not okf.has_frontmatter(raw):
        return _held(kind, "no_frontmatter")
    if not okf.has_closing_fence(raw):  # a legacy glued fence can hide keys in the body
        return _held(kind, "frontmatter_unclosed")
    lines = raw.split("\n")
    scalars: list[str] = []
    if shape := _yaml_shape_reason("\n".join(lines[1:okf._closing_delimiter(lines)]), scalars):
        return _held(kind, shape)
    try:
        fm, _body = okf.parse_note(raw)
    except ValueError:
        return _held(kind, "frontmatter_unparseable")
    reasons = _visibility_reasons(fm)
    rel_parts = PurePosixPath(rel).parts
    if _in_excluded_project(scalars, rel_parts, policy.exclude_projects):
        reasons.append("excluded_project")
    if reasons:
        return _held(kind, *reasons)

    # Private spans go first, so the rewrite and every later check see the text that may be shared.
    strip = _plugin_module("privacy_filter").strip_private
    cut = strip(raw)
    stripped = cut != raw
    if stripped and _private_crosses_frontmatter(raw, strip):
        return _held(kind, "frontmatter_broken_by_strip", private_stripped=True)
    if stripped and _private_unclosed(raw):
        return _held(kind, "private_span_unclosed", private_stripped=True)
    try:
        cut_fm, _ = okf.parse_note(cut)
    except ValueError:
        return _held(kind, "frontmatter_broken_by_strip", private_stripped=stripped)
    labels = _project_labels(cut_fm)
    try:
        rewritten = _rewrite_provenance(cut, cut_fm, home, labels)
    except _UnsupportedIdentifier:
        return _held(kind, "provenance_unsupported", private_stripped=stripped)
    except _RewriteUnverified:
        return _held(kind, "rewrite_unverified", private_stripped=stripped)
    except ValueError:
        return _held(kind, "frontmatter_unparseable", private_stripped=stripped)
    text, _, home_changed = _shared_text(rewritten, home_re, _munged_home_pattern(home))
    # The final text is judged again, as if it were a local note: the transforms above can create what the
    # first checks never saw (a key that becomes `visibility`, a repeated key, an anchor, an excluded name).
    if final := _final_holds(text, rel_parts, policy, home, labels, strip):
        return _held(kind, *final, private_stripped=stripped)
    paths = rewritten != cut or home_changed
    scanned = [raw] if text == raw else [raw, text]
    if secrets := secret_reasons(scanned, scan, allow_without_scanner=allow):
        return _held(kind, *secrets, private_stripped=stripped, paths_rewritten=paths)
    return Decision(True, [], text, kind, private_stripped=stripped, paths_rewritten=paths)


_HASH12 = re.compile(r"[0-9a-f]{12}")


def _mappings(value: Any) -> Iterable[dict[Any, Any]]:
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            yield node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


def _private_fields_clean(out_fm: dict[str, Any], home: Path | None, labels: frozenset[str]) -> bool:
    """No private field holds anything but its rewritten form, at any level and in any letter case.

    The body is not checked: ids and paths in it are best effort (home paths become ~).
    """
    for m in _mappings(out_fm):
        for key, value in m.items():
            name = str(key).strip().casefold()
            if value is None:
                continue
            if name == "session_id" and not (isinstance(value, str) and _HASH12.fullmatch(value)):
                return False
            if name in ("source_path", "resource"):
                if not isinstance(value, str):
                    return False
                if value.startswith("session:"):
                    if not _HASH12.fullmatch(value[len("session:"):]):
                        return False
                elif shared_path(value, home, labels) != value:
                    return False
    return True


def _final_holds(
    text: str, rel_parts: tuple[str, ...], policy: Policy, home: Path | None, labels: frozenset[str],
    strip: Callable[[str], str],
) -> list[str]:
    """Every hard hold, run on the text that would be shared. An empty list means it may go."""
    if not okf.has_frontmatter(text) or not okf.has_closing_fence(text):
        return ["frontmatter_broken_by_strip"]
    lines = text.split("\n")
    scalars: list[str] = []
    if shape := _yaml_shape_reason("\n".join(lines[1:okf._closing_delimiter(lines)]), scalars):
        return [shape]
    try:
        out_fm, _ = okf.parse_note(text)
    except ValueError:
        return ["frontmatter_broken_by_strip"]
    reasons = _visibility_reasons(out_fm)
    if _in_excluded_project(scalars, rel_parts, policy.exclude_projects):
        reasons.append("excluded_project")
    if reasons:
        return reasons
    if not _private_fields_clean(out_fm, home, labels) or strip(text) != text:
        return ["rewrite_unverified"]
    return []


def _private_crosses_frontmatter(raw: str, strip: Callable[[str], str]) -> bool:
    """A private span that starts in the frontmatter and ends outside it (or never ends there)."""
    lines = raw.split("\n")
    end = okf._closing_delimiter(lines)
    if end is None:
        return True
    head, rest = "\n".join(lines[:end]), "\n".join(lines[end:])
    return strip(head) + "\n" + strip(rest) != strip(raw)


def _private_unclosed(text: str) -> bool:
    """A <private> that is never closed: the filter would cut everything after it, so the note is held."""
    open_re, close_re = _plugin_module("privacy_filter")._tag_res("private")
    events = sorted([(m.start(), 1) for m in open_re.finditer(text)] + [(m.start(), -1) for m in close_re.finditer(text)])
    depth = 0
    for _, step in events:
        depth = max(0, depth + step)
    return depth > 0


# The writer (entity_store) emits exactly these keys; anything else could carry a path or an id.
_SIDECAR_KEYS = {"document_id", "extracted_at", "entities", "relationships"}
_SIDECAR_ITEM_KEYS = {
    "entities": {"name", "type", "description"},
    "relationships": {"source", "target", "type", "description", "strength"},
}


_NO_BOOL = (int, float)


def _flat_values_ok(item: Any, allowed: set[str]) -> bool:
    return isinstance(item, dict) and not set(item) - allowed and all(
        v is None or isinstance(v, str) or (isinstance(v, _NO_BOOL) and not isinstance(v, bool))
        for v in item.values()
    )


def _sidecar_reason(raw: str, scalars: list[str] | None = None) -> str | None:
    """Plain YAML in the writer's exact shape: scalar fields, lists of flat mappings."""
    if shape := _yaml_shape_reason(raw, scalars):
        return shape
    try:
        data = yaml.safe_load(raw)
    except (yaml.YAMLError, ValueError, RecursionError):
        return "frontmatter_unparseable"
    if not isinstance(data, dict):
        return "frontmatter_unparseable"
    if set(data) - _SIDECAR_KEYS:
        return "sidecar_unexpected_key"
    for name in ("document_id", "extracted_at"):
        value = data.get(name)
        if value is not None and not isinstance(value, (str, datetime.date)):
            return "sidecar_unexpected_key"
    for name, allowed in _SIDECAR_ITEM_KEYS.items():
        items = data.get(name)
        if items is None:
            continue
        if not isinstance(items, list) or not all(_flat_values_ok(i, allowed) for i in items):
            return "sidecar_unexpected_key"
    return None


def _gate_sidecar(path, kb, raw, home_re, policy, home, scan, notes) -> Decision:
    note = path.with_name(path.name[: -len(SIDECAR_SUFFIX)] + ".md")
    if not note.is_file():
        return _held("sidecar", "orphan_sidecar")
    owner = notes.get(note) if notes is not None else None
    if owner is None:
        owner = gate(note, kb, policy=policy, home=home, scan=scan)
    if not owner.allowed:
        return _held("sidecar", "note_held")
    if owner.private_stripped:
        return _held("sidecar", "private_note_sidecar")  # entities may come from the stripped span
    scalars: list[str] = []
    if bad := _sidecar_reason(raw, scalars):
        return _held("sidecar", bad)
    if _private_unclosed(raw):
        return _held("sidecar", "private_span_unclosed", private_stripped=True)
    text, stripped, home_changed = _shared_text(raw, home_re, _munged_home_pattern(home))
    shared_scalars: list[str] = []
    if _sidecar_reason(text, shared_scalars) is not None or _plugin_module("privacy_filter").strip_private(text) != text:
        return _held("sidecar", "rewrite_unverified")
    if _names_excluded(scalars, policy.exclude_projects) or (
        text != raw and _names_excluded(shared_scalars, policy.exclude_projects)
    ):
        return _held("sidecar", "excluded_project")
    scanned = [raw] if text == raw else [raw, text]
    if secrets := secret_reasons(scanned, scan, allow_without_scanner=policy.allow_without_gitleaks):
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
    policy: Policy | None = None,
    home: Path | None = None,
    scan: GitleaksScan | None = None,
) -> dict[str, Any]:
    """Read-only report over every file in kb: counts only, no names."""
    kb = Path(kb)
    policy = load_policy() if policy is None else policy
    candidates: dict[str, list[Path]] = {"note": [], "sidecar": []}
    never: dict[str, int] = {}
    unreadable: list[OSError] = []  # a folder that cannot be listed hides its notes: never report a clean scan
    for root, dirs, files in os.walk(kb, followlinks=False, onerror=unreadable.append):
        dirs.sort()
        for d in dirs:
            if (Path(root) / d).is_symlink():
                never["symlink"] = never.get("symlink", 0) + 1
        for name in sorted(files):
            file = Path(root) / name
            kind = classify(file.relative_to(kb).as_posix())
            if kind in candidates:
                candidates[kind].append(file)
            else:
                never[kind] = never.get(kind, 0) + 1
    # Decision.text is dropped as soon as it is judged: only counts and owner flags are kept. Notes are judged in groups,
    # each group with one scanner run for its notes and their sidecars, so no more than one group's texts are held at once.
    owner = {p: p.with_name(p.name[: -len(SIDECAR_SUFFIX)] + ".md") for p in candidates["sidecar"]}
    sides_of: dict[Path, list[Path]] = {}
    for side, note in owner.items():
        sides_of.setdefault(note, []).append(side)
    note_set = set(candidates["note"])
    lone = [side for side, note in owner.items() if note not in note_set]
    notes: dict[Path, Decision] = {}
    sidecars: list[Decision] = []
    note_list = candidates["note"]
    groups = [(note_list[i:i + SCAN_GROUP], [side for n in note_list[i:i + SCAN_GROUP] for side in sides_of.get(n, [])])
              for i in range(0, len(note_list), SCAN_GROUP)]
    groups += [([], lone[i:i + SCAN_GROUP]) for i in range(0, len(lone), SCAN_GROUP)]   # sidecars without a note: groups of their own
    for group, sides in groups:

        def gate_group(collect: GitleaksScan, group: list[Path] = group, sides: list[Path] = sides) -> None:
            known = {p: gate(p, kb, policy=policy, home=home, scan=collect) for p in group}   # a group's sidecars belong to its notes
            for p in sides:
                gate(p, kb, policy=policy, home=home, scan=collect, _notes=known)

        group_scan = None                            # the last group's texts go before this group's are read
        group_scan = primed_scan(scan, gate_group)   # one scanner run for the group, not one per note
        notes.update({p: replace(gate(p, kb, policy=policy, home=home, scan=group_scan), text="") for p in group})
        sidecars += [replace(gate(p, kb, policy=policy, home=home, scan=group_scan, _notes=notes), text="") for p in sides]
    return {
        "notes": _tally(list(notes.values())),
        "sidecars": _tally(sidecars),
        "never_shared": dict(sorted(never.items())),
        "gitleaks": "used" if (scan is not None or gitleaks_available()) else "absent",
        "excluded_projects": len(policy.exclude_projects),
        "scan_errors": len(unreadable),
    }
