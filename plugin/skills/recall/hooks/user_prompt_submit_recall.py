#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""
UserPromptSubmit Recall Hook (Phase 3 of reflect retrieval).

Fires on every UserPromptSubmit. Uses the user's actual prompt as the
GraphRAG query — much sharper than SessionStart's cwd/branch heuristic —
and injects new (not-already-injected) top-N learnings as
``additionalContext``.

Companion to ``session_start_recall.py``:

  * SessionStart fires BEFORE the user has typed anything; query has to
    be inferred from cwd, branch, recent commits. Coarse but immediate.
  * UserPromptSubmit has the actual prompt to query against; sharp hits.
    Per-session dedupe (``~/.reflect/session-injected/<sid>.json``)
    prevents re-injecting the same learning on every prompt.

This hook ALSO handles the second half of the PostToolUse mini-learning
capture: if the PostToolUse hook armed a watcher
(``~/.reflect/armed/<sid>.json``) and the current prompt looks like a
correction, write a low-confidence learning directly to disk WITHOUT
calling /reflect, then clear the armed state.

SG8 adds a parallel watcher for PERMISSION prompts: if the Notification
hook armed ``~/.reflect/permission-armed/<sid>.json`` and the current
prompt reads like a permission decision (``yes always`` / ``no never`` /
``only for X`` / plain approve-deny), write a ``source:
permission-pattern`` learning. Durable replies ('always'/'never'/'only
for X') are HIGH confidence — they state project policy.

Usage in hooks config (Claude plugin.json or Codex hooks.json):
{
  "hooks": {
    "UserPromptSubmit": [{
      "matcher": "",
      "hooks": [{
        "type": "command",
        "command": "uv run <HOME_TOOL_DIR>/skills/recall/hooks/user_prompt_submit_recall.py"
      }]
    }]
  }
}

Exit behavior: always exits 0 with possibly-empty hookSpecificOutput.
On any uncaught exception, falls through to empty inject + breadcrumb.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import NoReturn


# Shared silent-fail mechanics.
_HOOK_NAME = "user_prompt_submit_recall"
_PLUGIN_ROOT = Path(__file__).resolve().parents[3]  # skills/recall/hooks/<this> → plugins/reflect/
_SHARED_SCRIPTS = _PLUGIN_ROOT / "scripts"
if not _SHARED_SCRIPTS.is_dir():
    _SHARED_SCRIPTS = Path(__file__).resolve().parents[2] / "plugly-memory" / "scripts"
sys.path.insert(0, str(_SHARED_SCRIPTS))
try:
    from identity_env import getenv
except ImportError:  # Broken legacy installs keep silent-fail behavior.
    getenv = os.environ.get

try:
    from silent_fail import write_last_event, forensics_log, scrub_secrets  # noqa: E402
except ImportError:
    def write_last_event(**kwargs):  # type: ignore[no-redef]
        pass
    def forensics_log(*args, **kwargs):  # type: ignore[no-redef]
        pass
    def scrub_secrets(text):  # type: ignore[no-redef]
        return text

# Cross-harness stdin readers (snake_case claude/codex, camelCase copilot).
# Same import-or-inline-fallback convention as silent_fail; the import
# no-ops in the deployed copilot layout (recall hooks land under
# ~/.copilot/skills/recall/hooks/ where scripts/ doesn't resolve), so the
# inline copy below carries the camelCase tolerance there.
try:
    from hook_input import get_session_id  # noqa: E402
except ImportError:
    def get_session_id(data, default=""):  # type: ignore[no-redef]
        for k in ("session_id", "sessionId"):
            if k in data:
                return data[k]
        return default

# Wake/loop/orchestration notices: skipped before recall embeds them again.
try:
    import notice_filter
except ImportError:
    notice_filter = None  # type: ignore[assignment]

# OKF v0.2 note profile (stdlib-only). Same import-or-fallback convention: in
# layouts where scripts/ does not resolve, notes still carry OKF's one
# required key (`type`) via the inline renderer in _note_frontmatter.
try:
    import okf_profile
except ImportError:
    okf_profile = None  # type: ignore[assignment]


def _create_whole(path: Path, text: str) -> None:
    """Create a new note that appears whole or not at all and never replaces a file (FileExistsError):
    write and sync a temp file beside it, then publish it with a hard link. Without hard links this
    fails (OSError) rather than publish a note that could be left half written."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        if hasattr(os, "fchmod"):      # mkstemp is private; a new note follows the umask like any file
            mask = os.umask(0)
            os.umask(mask)
            os.fchmod(fd, 0o666 & ~mask)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, path)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def _new_uid() -> str:
    """ULID for a new note (okf_profile.new_uid; same encoding when scripts/ is absent)."""
    if okf_profile is not None:
        return okf_profile.new_uid()
    n = (int(time.time() * 1000) << 80) | int.from_bytes(os.urandom(10), "big")
    return "".join("0123456789ABCDEFGHJKMNPQRSTVWXYZ"[(n >> (5 * i)) & 31] for i in range(25, -1, -1))


# --- Tunables ------------------------------------------------------------

# Per-prompt recall is tighter than SessionStart baseline. SessionStart
# injects 3 broad learnings; we inject up to 3 prompt-sharp ones but
# dedupe against the session-injected set.
USER_PROMPT_LIMIT = 3
USER_PROMPT_CONFIDENCE = "ANY"
USER_PROMPT_MAX_CHARS = 1500

# Minimum prompt length to bother querying — anything shorter is too
# noisy to give useful hits and would inject random learnings on every
# "hi" / "ok" / "next".
MIN_PROMPT_CHARS = 12


# --- Paths (resolved per-call to honor REFLECT_STATE_DIR at runtime) -----

def state_dir() -> Path:
    return Path(getenv("REFLECT_STATE_DIR", str(Path.home() / ".reflect")))


def session_injected_path(session_id: str) -> Path:
    return state_dir() / "session-injected" / f"{session_id}.json"


def armed_path(session_id: str) -> Path:
    return state_dir() / "armed" / f"{session_id}.json"


def permission_armed_path(session_id: str) -> Path:
    return state_dir() / "permission-armed" / f"{session_id}.json"


def learnings_dir() -> Path:
    """Where mini-learnings get written. Honors REFLECT_LEARNINGS_DIR
    override; defaults to ~/.learnings/documents/."""
    custom = getenv("REFLECT_LEARNINGS_DIR")
    if custom:
        return Path(custom).expanduser()
    return Path.home() / ".learnings" / "documents"


# --- Mini-learning correction detection ---------------------------------

# Patterns that suggest the user is correcting a failed approach. Tuned
# to be conservative — false positives produce noise learnings, so we
# require an explicit corrective verb. ``\S+`` (not ``\w+``) so flag-like
# tokens such as ``--insecure`` are matched naturally.
_CORRECTION_PATTERNS = [
    re.compile(r"(?i)\b(?:try|use|do)\s+\S+(?:\s+\S+)*?\s+(?:instead|rather)\b"),
    re.compile(r"(?i)\b(?:no|don't|do not),?\s+(?:use|try|do)\b"),
    re.compile(r"(?i)\b(?:should have|shouldn't have|must use|need to use)\b"),
    re.compile(r"(?i)\binstead\s+of\s+\S+,?\s+(?:use|try|do)\b"),
]


def looks_like_correction(prompt: str) -> bool:
    return any(p.search(prompt) for p in _CORRECTION_PATTERNS)


# --- Permission-reply detection (port SG8) -------------------------------

# Replies to a permission prompt, in priority order. Durable-policy
# replies ('yes always' / 'no never' / 'only for X') are HIGH confidence —
# they state project policy, not a one-off choice. Plain approve/deny is
# still worth capturing (the pattern of one-off decisions accumulates into
# policy) but only at MEDIUM confidence.
_PERMISSION_ALWAYS = re.compile(
    r"(?i)\b(?:yes,?\s+always|always\s+(?:allow|approve|yes|ok(?:ay)?)|"
    r"allow\s+(?:this\s+)?always|always\s+for\s+this)\b"
)
_PERMISSION_NEVER = re.compile(
    r"(?i)\b(?:no,?\s+never|never\s+(?:allow|approve|do|run|again)|"
    r"don'?t\s+ever|do\s+not\s+ever|deny\s+always|always\s+deny)\b"
)
_PERMISSION_SCOPED = re.compile(
    r"(?i)\bonly\s+(?:for|when|if|in|on)\s+\S+"
)
_PERMISSION_APPROVE = re.compile(
    r"(?i)^\s*(?:yes|y|yep|yeah|ok(?:ay)?|sure|approve[d]?|allow(?:ed)?|"
    r"go\s+ahead|proceed|do\s+it)\b"
)
_PERMISSION_DENY = re.compile(
    r"(?i)^\s*(?:no|n|nope|deny|denied|reject(?:ed)?|don'?t|do\s+not|"
    r"stop|cancel|abort)\b"
)


def classify_permission_reply(prompt: str) -> tuple[str, str] | None:
    """Classify a prompt as a permission-prompt reply.

    Returns ``(decision, confidence)`` or ``None`` if the prompt doesn't
    look like a permission decision. Durable replies ('always' / 'never' /
    'only for X') are HIGH confidence; one-off approve/deny is MEDIUM.
    Ordering matters: 'no, never ...' must classify as deny-always, not
    plain deny.
    """
    if _PERMISSION_NEVER.search(prompt):
        return "deny-always", "high"
    if _PERMISSION_ALWAYS.search(prompt):
        return "allow-always", "high"
    if _PERMISSION_SCOPED.search(prompt):
        return "allow-scoped", "high"
    if _PERMISSION_APPROVE.search(prompt):
        return "allow-once", "medium"
    if _PERMISSION_DENY.search(prompt):
        return "deny-once", "medium"
    return None


# --- Dedupe state --------------------------------------------------------

def load_session_injected(session_id: str) -> set[str]:
    """Per-session set of learning IDs already injected. Returns empty
    set on missing/corrupt file (best-effort, never raises)."""
    if not session_id:
        return set()
    p = session_injected_path(session_id)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        ids = data.get("injected", [])
        return set(ids) if isinstance(ids, list) else set()
    except (FileNotFoundError, OSError, json.JSONDecodeError, ValueError):
        return set()


def save_session_injected(session_id: str, injected: set[str]) -> None:
    """Atomic write of the dedupe set. Best-effort; never raises."""
    if not session_id:
        return
    try:
        p = session_injected_path(session_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {"injected": sorted(injected), "ts": time.time()}
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(p)
    except Exception:
        pass


# --- recall.py invocation (mirrors session_start_recall.py) -------------

# Cold sentence-transformers / cross-encoder load does HF network round-trips
# (~16s) that blow the recall subprocess timeout. The models are cached
# locally, so pin offline for the model load this hook triggers (setdefault
# lets a caller override). Propagates to the recall.py + reflect subprocesses.
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
# Cold model load is ~11-16s; the old 10s starved every uncached recall.
try:
    _RECALL_TIMEOUT = int(getenv("REFLECT_RECALL_TIMEOUT", "30"))
except ValueError:
    _RECALL_TIMEOUT = 30
UV_BIN = shutil.which("uv")

# Why the last query_recall could not run at all ("" when it ran, even with no
# hits). A timeout is not listed: a cold model load is slow, not broken.
RECALL_DOWN = ""


# First words of the stderr line recall.py prints when it could not search at all.
RECALL_UNAVAILABLE_PREFIX = "recall unavailable:"


def recall_down_notice(session_id: str) -> str:
    """One line saying recall is not working, the first time in a session; "" after that."""
    if not RECALL_DOWN:
        return ""
    marker = state_dir() / "recall-unavailable" / (session_id or "no-session")
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except OSError:  # already said this session, or nowhere to note it: do not repeat
        return ""
    return (
        f"plugly-memory: recall is not working ({RECALL_DOWN}), so no saved notes reach this chat. "
        "Tell the user once; `reflect search test` in a terminal shows why."
    )


def find_recall_script() -> Path | None:
    here = Path(__file__).resolve().parent
    candidates = [
        here.parent / "scripts" / "recall.py",
        here / "recall.py",
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


def _processes_under() -> dict[int, list[int]]:
    """{parent: children} of every process; {} where `ps` cannot be run."""
    try:
        table = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True,
                               timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    under: dict[int, list[int]] = {}
    for row in table.split("\n"):
        if len(row.split()) == 2:
            child, parent = map(int, row.split())
            under.setdefault(parent, []).append(child)
    return under


def _signal(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _windows_job(proc: subprocess.Popen) -> tuple | None:
    """A job object holding `proc` and all it starts from now on (called right after
    the launch, before it can have started anything); None if Windows refuses one."""
    try:
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        job = kernel.CreateJobObjectW(None, None)
        if job and kernel.AssignProcessToJobObject(job, int(proc._handle)):
            return kernel, job
    except OSError:
        pass
    return None


def _end_tree(proc: subprocess.Popen, job: tuple | None = None) -> None:
    """Kill `proc` and every process under it. They stay in the hook's process group,
    so that whoever cancels the hook still ends them; hence no group kill here."""
    if os.name == "nt":  # the job ends all at once, also what is starting right now
        if not (job and job[0].TerminateJobObject(job[1], 1)):
            proc.kill()
        return
    # Freeze before listing: a frozen process starts nothing, so none is missed.
    tree: set[int] = set()
    found = {proc.pid}
    while found:
        for pid in found:
            _signal(pid, signal.SIGSTOP)
        tree |= found
        under = _processes_under()
        found = {child for pid in tree for child in under.get(pid, [])} - tree
    for pid in tree:
        _signal(pid, signal.SIGKILL)


def _run_to_limit(cmd: list[str], limit: float) -> subprocess.CompletedProcess:
    """Run `cmd` for at most `limit` seconds; at the limit end all it started, then raise."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    job = _windows_job(proc) if os.name == "nt" else None
    try:
        out, err = proc.communicate(timeout=limit)
    except BaseException:
        _end_tree(proc, job)
        try:
            proc.communicate(timeout=5)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def query_recall(query: str, session_id: str = "") -> tuple[str, list[str]]:
    """Run the recall script with the prompt as query.

    Returns ``(markdown_output, learning_ids)``. On any failure, returns
    ``("", [])`` — silent.

    SG6: ``session_id`` is forwarded so a 0-result recall on a GENUINE user
    ask lands in ~/.reflect/knowledge-gaps.jsonl keyed by session — the
    cross-session repeat count is what promotes a gap into the
    reflect:status curation backlog.

    The recall script emits markdown with learning IDs in ``[lrn-...]``
    style brackets; we extract those for the dedupe set. If we ever
    can't parse the IDs we still inject the markdown — better to
    re-inject a learning than skip recall entirely.
    """
    global RECALL_DOWN
    RECALL_DOWN = ""
    recall = find_recall_script()
    if not recall or not UV_BIN:
        # No uv: this hook was started by `uv run`, so this is only reachable from a test.
        RECALL_DOWN = "" if UV_BIN is None else "the recall script was not found"
        return "", []
    cmd = [
        UV_BIN, "run", "--quiet", str(recall),
        query,
        "--limit", str(USER_PROMPT_LIMIT * 3),  # over-fetch; dedupe filters
        "--confidence", USER_PROMPT_CONFIDENCE,
        "--format", "markdown",
        "--max-chars", str(USER_PROMPT_MAX_CHARS * 2),
        "--tags", "",
    ]
    if session_id:
        cmd += ["--session-id", session_id]
    try:
        r = _run_to_limit(cmd, _RECALL_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        return "", []
    if r.returncode != 0:
        RECALL_DOWN = f"recall exited with status {r.returncode}"
        return "", []
    output = (r.stdout or "").strip()
    for line in (r.stderr or "").splitlines():
        if line.startswith(RECALL_UNAVAILABLE_PREFIX):  # recall.py: ran, could not search
            RECALL_DOWN = line[len(RECALL_UNAVAILABLE_PREFIX):].strip()
    ids = re.findall(r"\[lrn-[a-z0-9\-]+\]", output)
    return output, ids


def filter_to_new(
    markdown: str,
    already_injected: set[str],
    max_chars: int = USER_PROMPT_MAX_CHARS,
) -> tuple[str, list[str]]:
    """Strip out blocks corresponding to already-injected learning IDs.

    The recall script emits markdown as a flat list of bullets (one per
    learning) under a ``## ...`` header. We split on top-level ``"- "`` lines
    and keep the header plus the first ``USER_PROMPT_LIMIT`` learning blocks
    whose ``[lrn-...]`` ID is NOT in ``already_injected``, as long as the whole
    output fits ``max_chars``. The budget is enforced at block boundaries: a
    trailing block that does not fit is dropped whole (it stays eligible on the
    next prompt), never cut mid-text. Only a single block that alone exceeds
    the budget is hard-cut. Returns ``(filtered_markdown, new_ids)`` where
    ``new_ids`` are exactly the learnings visible in the output; empty when no
    new learning survives.
    """
    if not markdown:
        return "", []
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in markdown.split("\n"):
        # New bullet starts a new block (top-level "- " line).
        if line.startswith("- ") and current:
            blocks.append(current)
            current = [line]
        else:
            current.append(line)
    if current:
        blocks.append(current)

    # The recall markdown opens with a ``## Prior learnings ...`` header
    # block. It is framing, not a learning: keep it, but never count it
    # against USER_PROMPT_LIMIT (it used to, so only LIMIT-1 learnings
    # reached the model).
    header = ""
    if blocks and not blocks[0][0].startswith("- "):
        header = "\n".join(blocks.pop(0))

    kept_blocks: list[str] = []
    kept_ids: list[str] = []
    for block in blocks:
        block_text = "\n".join(block)
        ids_in_block = re.findall(r"\[(lrn-[a-z0-9\-]+)\]", block_text)
        # A bullet with no learning id is not a learning (in practice recall's
        # "N more truncated" marker): it cannot be deduped or tracked, so it
        # neither counts toward USER_PROMPT_LIMIT nor is injected.
        if not ids_in_block:
            continue
        if any(i in already_injected for i in ids_in_block):
            continue  # already injected this session: skip
        candidate = "\n".join([header, *kept_blocks, block_text] if header else [*kept_blocks, block_text])
        if len(candidate) > max_chars:
            if kept_blocks:
                break  # drop this and later blocks whole; they stay eligible
            # A single block alone over budget: hard-cut it (otherwise it
            # would be re-offered and re-cut on every prompt).
            kept_blocks.append(block_text)
            kept_ids.extend(ids_in_block)
            break
        kept_blocks.append(block_text)
        kept_ids.extend(ids_in_block)
        if len(kept_blocks) >= USER_PROMPT_LIMIT:
            break
    if not kept_blocks:
        return "", []  # nothing new: a lone header is noise, inject nothing
    out = "\n".join([header, *kept_blocks] if header else kept_blocks)
    if len(out) > max_chars:
        out = out[: max_chars - 2].rstrip() + " …"
    # Record only ids still visible after any hard cut.
    return out, [i for i in kept_ids if f"[{i}]" in out]


# --- Mini-learning capture (Phase 2 of PostToolUse arming) ---------------

def _note_frontmatter(fields: dict, body: str) -> str:
    """OKF-conformant frontmatter block for a hook-captured learning."""
    if okf_profile is not None:
        actor = okf_profile.actor("reflect-mini", okf_profile.manifest_version(_PLUGIN_ROOT))
        # User text: single line, capped, no `---` run that could read as a fence.
        fields = {**fields, "description": okf_profile.one_line(fields.get("description", ""))}
        return okf_profile.render_frontmatter(okf_profile.to_okf(fields, body, actor=actor))
    lines = ["type: learning"] + [f"{k}: {_fallback_scalar(v)}" for k, v in fields.items()]
    return "---\n" + "\n".join(lines) + "\n---\n"


def _fallback_scalar(value) -> str:
    """Minimal okf_profile.one_line + safe quoting for layouts without scripts/.

    One line, printable characters only (no lone surrogates, BOMs or C1
    controls that YAML or UTF-8 would reject), runs of 3+ hyphens collapsed so
    nothing reads as a `---` fence, capped at 200 chars. ensure_ascii=False
    keeps astral characters (emoji) whole instead of as surrogate escapes.
    """
    text = "".join(ch for ch in " ".join(str(value).split()) if ch.isprintable())
    text = re.sub(r"-{3,}", "-", text)[:200]
    return json.dumps(text, ensure_ascii=False)


def maybe_capture_minilearning(session_id: str, prompt: str) -> bool:
    """If PostToolUse armed a watcher for this session and the current
    prompt looks like a correction, write a low-confidence learning to
    disk and clear the armed state.

    Returns ``True`` iff a learning was written. Best-effort; swallows
    all errors (silent-fail).
    """
    if not session_id:
        return False
    armed = armed_path(session_id)
    if not armed.exists():
        return False
    try:
        armed_data = json.loads(armed.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # Clear the broken armed file so it doesn't linger.
        try:
            armed.unlink()
        except OSError:
            pass
        return False

    if not looks_like_correction(prompt):
        # Not a correction — leave the armed state in place for a few
        # minutes in case the NEXT prompt is the correction. We add a
        # max-age check below.
        try:
            armed_age = time.time() - float(armed_data.get("ts", 0))
            if armed_age > 600:  # 10 minutes
                armed.unlink()
        except (OSError, ValueError):
            pass
        return False

    # Write the mini-learning.
    try:
        ld = learnings_dir()
        ld.mkdir(parents=True, exist_ok=True)
        ts = int(time.time())
        slug = f"lrn-mini-{ts}-{session_id[:8]}"
        uid = _new_uid()
        path = ld / f"{slug}-{uid[-8:].lower()}.md"
        tool = armed_data.get("tool", "unknown")
        tool_input = scrub_secrets(str(armed_data.get("tool_input", ""))[:200])
        tool_response = scrub_secrets(str(armed_data.get("tool_response", ""))[:200])
        correction = scrub_secrets(prompt[:500])
        title = f"Mini-learning: {tool} correction"
        body = (
            f"# {title}\n\n"
            f"**Failed tool call**: `{tool}`\n\n"
            f"Input (truncated): `{tool_input}`\n\n"
            f"Response (truncated): `{tool_response}`\n\n"
            f"**User correction**: {correction}\n\n"
            f"_Auto-captured by the PostToolUse + UserPromptSubmit watcher. "
            f"Confidence is `low` — review before relying on it._\n"
        )
        frontmatter = _note_frontmatter({
            "uid": uid,
            "id": slug,
            "title": title,
            "description": f"User correction after a failed {tool} call: {correction}",
            "confidence": "low",
            "source": "posttooluse-minilearning",
            "session_id": session_id,
            "captured_at": time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        }, body)
        _create_whole(path, frontmatter + "\n" + body)   # whole or absent, never over another note
        forensics_log(_HOOK_NAME, f"mini-learning captured: {slug}")
    except Exception:
        return False

    # Clear armed state (single shot).
    try:
        armed.unlink()
    except OSError:
        pass
    return True


# --- Permission-reply capture (Phase 2 of Notification arming, SG8) ------

def maybe_capture_permission_reply(session_id: str, prompt: str) -> bool:
    """If the Notification hook armed a permission watcher for this
    session and the current prompt reads like a permission decision,
    write a ``source: permission-pattern`` learning and clear the armed
    state.

    Single-shot: the reply to a permission prompt is the immediate next
    typed prompt or nothing — a non-matching prompt clears the armed file
    (unlike the failure-correction watcher, which lingers for 10 min).

    Returns ``True`` iff a learning was written. Best-effort; swallows
    all errors (silent-fail).
    """
    if not session_id:
        return False
    armed = permission_armed_path(session_id)
    if not armed.exists():
        return False
    try:
        armed_data = json.loads(armed.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        try:
            armed.unlink()
        except OSError:
            pass
        return False

    # Stale armed file (e.g. session resumed hours later) — discard.
    try:
        armed_age = time.time() - float(armed_data.get("ts", 0))
    except (TypeError, ValueError):
        armed_age = 0.0
    classified = None if armed_age > 600 else classify_permission_reply(prompt)

    if classified is None:
        # The permission moment has passed — clear the watcher.
        try:
            armed.unlink()
        except OSError:
            pass
        return False

    decision, confidence = classified

    # Write the permission-pattern learning.
    try:
        ld = learnings_dir()
        ld.mkdir(parents=True, exist_ok=True)
        ts = int(time.time())
        slug = f"lrn-perm-{ts}-{session_id[:8]}"
        uid = _new_uid()
        path = ld / f"{slug}-{uid[-8:].lower()}.md"
        tool = str(armed_data.get("tool", "unknown") or "unknown")
        message = scrub_secrets(str(armed_data.get("message", ""))[:300])
        title = f"Permission decision: {decision} for {tool}"
        body = (
            f"# {title}\n\n"
            f"**Permission prompt**: {message}\n\n"
            f"**Tool**: `{tool}`\n\n"
            f"**User reply**: {scrub_secrets(prompt[:300])}\n\n"
            f"**Decision**: `{decision}`\n\n"
            f"_Auto-captured by the Notification + UserPromptSubmit permission "
            f"watcher. Durable replies ('always'/'never'/'only for X') are "
            f"`high` confidence — they state project policy._\n"
        )
        frontmatter = _note_frontmatter({
            "uid": uid,
            "id": slug,
            "title": title,
            "description": f"User answered {decision} to a {tool} permission prompt.",
            "confidence": confidence,
            "source": "permission-pattern",
            "session_id": session_id,
            "captured_at": time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        }, body)
        _create_whole(path, frontmatter + "\n" + body)   # whole or absent, never over another note
        forensics_log(_HOOK_NAME, f"permission-pattern captured: {slug} ({decision})")
    except Exception:
        return False

    # Clear armed state (single shot).
    try:
        armed.unlink()
    except OSError:
        pass
    return True


# --- Output --------------------------------------------------------------

def emit(additional_context: str) -> NoReturn:
    """Always exit 0 with valid JSON for the UserPromptSubmit event.

    Output envelope is harness-gated on ``REFLECT_HARNESS`` (set by the
    adapter on the hook command), mirroring ``session_start_recall.emit``.

    NOTE: on Copilot the ``userPromptSubmitted`` hook's *output is ignored*
    by the CLI, so neither envelope can actually surface recall to the
    model on that harness — this hook still fires there purely for its
    capture/dedupe side-effects (the mini-learning watcher, the
    session-injected dedupe set). We emit the plain copilot shape anyway
    so the contract is consistent and a future Copilot version that starts
    honouring the output would Just Work.

    TODO(copilot-envelope): same docs-silent caveat as
    ``session_start_recall.emit`` — confirm against the live binary once
    policy is lifted.
    """
    if getenv("REFLECT_HARNESS") == "copilot":
        print(json.dumps({"additionalContext": additional_context}))
    else:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "UserPromptSubmit",
                        "additionalContext": additional_context,
                    }
                }
            )
        )
    sys.exit(0)


def _main_body() -> NoReturn:
    raw = ""
    try:
        raw = sys.stdin.read()
    except Exception:
        pass

    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        data = {}

    session_id = str(get_session_id(data) or "").strip()
    # ``prompt`` is the claude/codex key. Copilot's userPromptSubmitted
    # payload is camelCase elsewhere, so tolerate ``userPrompt`` too —
    # presence-first, snake_case wins when both are absent is moot here.
    prompt = ""
    for _k in ("prompt", "userPrompt"):
        if _k in data:
            prompt = str(data[_k] or "").strip()
            break

    # If we can capture a mini-learning, do it BEFORE recall — the
    # captured learning won't be in the index yet but the act of
    # writing it is the side-effect we care about.
    if session_id and prompt:
        maybe_capture_minilearning(session_id, prompt)
        # SG8: permission-prompt replies (Notification hook armed the
        # watcher; we capture the user's approve/deny decision here).
        maybe_capture_permission_reply(session_id, prompt)

    if len(prompt) < MIN_PROMPT_CHARS:
        emit("")

    # Automated notices carry no question to recall against.
    kind = notice_filter.notice_kind(prompt) if notice_filter else None
    if kind:
        notice_filter.record_skip(state_dir(), kind, prompt)
        emit("")

    os.environ.setdefault("REFLECT_CALLER", "prompt_hook")

    # Query recall with the prompt itself (a /loop command: its task text).
    query = notice_filter.recall_query(prompt) if notice_filter else prompt
    if len(query) < MIN_PROMPT_CHARS:
        emit("")
    markdown, _ = query_recall(query, session_id)
    if not markdown:
        emit(recall_down_notice(session_id))

    already = load_session_injected(session_id)
    filtered, new_ids = filter_to_new(markdown, already)
    if not filtered:
        emit("")

    # Persist only the IDs actually emitted (filter_to_new enforces the char
    # budget at block boundaries), so a dropped learning stays eligible.
    if session_id and new_ids:
        save_session_injected(session_id, already | set(new_ids))

    emit(filtered)


def main() -> NoReturn:
    """Top-level entry. Silent-fail wrapper — any uncaught exception
    becomes an empty inject + a breadcrumb on ~/.reflect/last-event.json."""
    try:
        _main_body()
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001 — deliberately broadest catch
        detail = str(exc) or traceback.format_exc(limit=2)
        write_last_event(
            hook_name=_HOOK_NAME,
            event="error",
            kind=type(exc).__name__,
            detail=detail,
        )
        forensics_log(_HOOK_NAME, f"{type(exc).__name__}: {detail}")
        try:
            sys.stdout.write(
                '{"hookSpecificOutput":{"hookEventName":"UserPromptSubmit",'
                '"additionalContext":""}}\n'
            )
            sys.stdout.flush()
        except Exception:
            pass
        sys.exit(0)


if __name__ == "__main__":
    main()
