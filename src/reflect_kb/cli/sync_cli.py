"""reflect sync: read-only tools for sharing a KB between machines."""

from __future__ import annotations

import json
from pathlib import Path

import click

from reflect_kb import outbound, outbox, outbox_index, outbox_sync
from reflect_kb.plugin_scripts import plugin_module

DOCUMENTS_DIR = outbound.DOCUMENTS_DIR


@click.group("sync")
def sync_group():
    """Shared-memory sync tools (nothing leaves this machine yet)."""


@sync_group.command("check")
@click.option("--kb", "kb", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="KB home: the directory that holds documents/ (default: the live KB)")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def sync_check(kb: Path | None, as_json: bool):
    """Report what would leave this machine and what is held back.

    Read-only: writes nothing under the KB and uses no network. Prints counts,
    never titles or paths. gitleaks runs on each note when it is on PATH.

    Examples:
        reflect sync check
        reflect sync check --kb ./copy-of-kb --json
    """
    from reflect_kb.cli.learnings_cli import get_repo_path

    root = kb if kb is not None else get_repo_path()
    if not (root / DOCUMENTS_DIR).is_dir():
        click.echo(f"no {DOCUMENTS_DIR}/ under {root}", err=True)
        raise click.exceptions.Exit(2)
    try:
        policy = outbound.load_policy()
        for warning in policy.warnings:
            click.echo(f"warning: {warning}", err=True)
        if refusal := plugin_module("reflect_config").sync_refusal():   # the report holds more for it; commits refuse
            click.echo(f"warning: {refusal[1]}", err=True)
        if outbox.policy_status()["drift"]:
            click.echo("warning: the user sync config differs from the stored policy; "
                       "run reflect sync policy --refresh", err=True)
        report = outbound.scan_kb(root, policy=policy)
    except outbound.OutboundConfigError as exc:
        click.echo(f"sync config error, nothing would be shared: {exc}", err=True)
        raise click.exceptions.Exit(2) from exc
    except ImportError as exc:
        click.echo(f"reflect install is broken, nothing would be shared: {exc}", err=True)
        raise click.exceptions.Exit(2) from exc
    errors = report["scan_errors"] + sum(
        report[key]["held_by_reason"].get("gate_error", 0) for key in ("notes", "sidecars"))
    if report["scan_errors"]:  # stderr in both modes, so a JSON consumer's stdout stays clean
        click.echo(f"scan errors: {report['scan_errors']} folder(s) could not be read, so their files are missing "
                   "from this report", err=True)
    if as_json:
        click.echo(json.dumps(report, indent=2, sort_keys=True))
        _fail_on_gate_errors(errors)
        return
    for label, key in (("notes", "notes"), ("sidecars", "sidecars")):
        t = report[key]
        click.echo(f"{label}: {t['total']} total, {t['share']} would share, {t['held']} held back")
        for reason, n in t["held_by_reason"].items():
            click.echo(f"  held: {reason}: {n}")
        if key == "notes":
            click.echo(f"  private spans stripped: {t['private_spans_stripped']}")
            click.echo(f"  paths rewritten: {t['paths_rewritten']}")
    click.echo("never shared (files by class): " + (
        ", ".join(f"{k}={n}" for k, n in report["never_shared"].items()) or "none"))
    click.echo(f"gitleaks: {report['gitleaks']}; excluded projects: {report['excluded_projects']}")
    _fail_on_gate_errors(errors)


def _project_sync_refused() -> bool:
    """True (after saying why) when a per-folder or per-process sync setting exists: commit paths refuse then."""
    refusal = plugin_module("reflect_config").sync_refusal()
    if refusal is not None:
        click.echo(refusal[1], err=True)
        return True
    return False


def _kb_root(kb: Path | None) -> Path:
    from reflect_kb.cli.learnings_cli import get_repo_path

    return kb if kb is not None else get_repo_path()


@sync_group.command("init")
@click.option("--local", "local", type=str, default=None,
              help="Folder for the outbox repo (default: <state dir>/sync/outbox). Never a URL.")
@click.option("--kb", "kb", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="KB home: the directory that holds documents/ (default: the live KB)")
@click.option("--commit-existing", is_flag=True,
              help="Gate every note already in the KB and commit the shared copies (one commit each)")
def sync_init(local: str | None, kb: Path | None, commit_existing: bool):
    """Create this machine's outbox: a private local git repo of shared copies.

    The outbox is its own folder (mode 0700), never the KB. Notes are copied into it only as
    the outbound gate shares them, and nothing is ever written back to a note. No network:
    a URL is refused. Commit on write stays off until sync.enabled is set in a user-level
    reflect.toml.

    Examples:
        reflect sync init --local ~/.reflect/sync/outbox
        reflect sync init --commit-existing
    """
    if _project_sync_refused():
        raise click.exceptions.Exit(2)
    root = _kb_root(kb)
    try:
        outbox.init_local(local, root)
    except outbox.OutboxError as exc:
        click.echo(f"{exc}", err=True)
        raise click.exceptions.Exit(2) from exc
    click.echo("outbox ready; host branch " + outbox.BRANCH_PREFIX + outbox.host_id())
    if not outbox.enabled():
        click.echo("sync.enabled is off: nothing is committed on write until a user-level reflect.toml sets it")
    if commit_existing:
        try:
            counts = outbox.commit_existing(root)
        except (outbox.OutboxError, outbound.OutboundConfigError, ImportError) as exc:
            click.echo(f"commit-existing stopped: {exc}", err=True)
            raise click.exceptions.Exit(2) from exc
        click.echo(f"notes: {counts['notes']}; committed: {counts['committed']}; "
                   f"held back: {counts['held_notes']}; removed: {counts['removed']}; failed: {counts['failed']}")
        for reason, n in counts["held_by_reason"].items():
            click.echo(f"  held: {reason}: {n}")
        if counts["failed"]:
            raise click.exceptions.Exit(1)


@sync_group.command("policy")
@click.option("--refresh", is_flag=True, help="Re-read the user-level sync settings into the stored policy, then reconcile")
@click.option("--kb", "kb", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="KB home: the directory that holds documents/ (default: the live KB)")
def sync_policy(refresh: bool, kb: Path | None):
    """Show or refresh the sync policy stored with the outbox.

    Every commit path uses only the stored policy (resolved once by sync init), so two writers
    can never decide differently. After you change the user-level sync settings, run
    --refresh: it stores the new policy and reconciles (notes that are now excluded leave the
    outbox). Counts only; refuses while a project-level sync.* key or
    REFLECT_SYNC_EXCLUDE_PROJECTS exists.

    Examples:
        reflect sync policy
        reflect sync policy --refresh
    """
    if _project_sync_refused():
        raise click.exceptions.Exit(2)
    if not refresh:
        info = outbox.policy_status()
        click.echo(f"stored policy: {'valid' if info['valid'] else 'missing or damaged'}; "
                   f"exclusions: {info['exclusions']}; drift: {info['drift']}")
        return
    retry = "policy stored, reconcile failed: retry reflect sync policy --refresh"
    try:
        counts = outbox.refresh_policy(_kb_root(kb))
    except outbox.PolicyStoredError as exc:
        click.echo(f"{retry} ({exc})", err=True)
        raise click.exceptions.Exit(1) from exc
    except (outbox.OutboxError, outbound.OutboundConfigError, ImportError) as exc:
        click.echo(f"policy refresh stopped, the stored policy is unchanged: {exc}", err=True)
        raise click.exceptions.Exit(2) from exc
    click.echo(f"policy refreshed; notes: {counts['notes']}; committed: {counts['committed']}; "
               f"held back: {counts['held_notes']}; removed: {counts['removed']}; failed: {counts['failed']}")
    for reason, n in counts["held_by_reason"].items():
        click.echo(f"  held: {reason}: {n}")
    if counts["failed"]:
        click.echo(retry, err=True)
        raise click.exceptions.Exit(1)


@sync_group.command("now")
@click.option("--hub", "hub", type=str, default=None,
              help="The hub: a bare git repo in a local folder (path or file:// URL). Remembered after the first run.")
@click.option("--kb", "kb", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="KB home: the directory that holds documents/ (default: the live KB)")
@click.option("--reindex", "reindex", is_flag=True,
              help="Then bring the search index in line with the notes that came from other machines (needs the graph extra)")
def sync_now(hub: str | None, kb: Path | None, reindex: bool):
    """Meet the other machines through a local hub: merge its main into this host's branch, then publish.

    Local only, no network: a hub that is not a local folder exits 2 ("remote sync arrives in
    slice 4"). Needs sync init first and the stored policy; refuses while a project-level sync
    setting or REFLECT_SYNC_EXCLUDE_PROJECTS exists. Prints counts only.

    Examples:
        reflect sync now --hub ~/shared/kb-hub.git
        reflect sync now
    """
    if _project_sync_refused():
        raise click.exceptions.Exit(2)
    try:
        result = outbox_sync.sync_now(_kb_root(kb), hub)
    except (outbox.OutboxError, outbound.OutboundConfigError, ImportError) as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(2) from exc
    click.echo(f"conflicts: {result.conflicts}; false conflicts: {result.false_conflicts}; "
               f"edits kept against a removal: {result.kept_edit}; not taken here: {result.not_taken}; "
               f"retries: {result.retries}")
    if not result.ok:
        said = {"busy": "main kept moving (busy), try again",
                "held_list": "the held-back list is unreadable, nothing was published"}.get(result.reason, result.reason)
        click.echo(f"sync stopped: {said}", err=True)
        raise click.exceptions.Exit(1)
    if reindex:
        try:
            done = outbox_index.update_index(_kb_root(kb))
        except (outbox.OutboxError, ImportError) as exc:
            click.echo(f"index: not updated ({exc})", err=True)
            raise click.exceptions.Exit(1) from exc
        if done is not None:
            click.echo(f"index: {done.indexed} added; rebuilt: {'yes' if done.rebuilt else 'no'}; "
                       f"{'complete' if done.complete else 'stopped early (' + str(done.stop_reason) + ')'}")


@sync_group.command("status")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def sync_status(as_json: bool):
    """Show outbox state. Counts only: no titles, paths or project names.

    Read-only: it creates nothing and starts no git process.

    Examples:
        reflect sync status
        reflect sync status --json
    """
    report = outbox.status()
    if as_json:
        click.echo(json.dumps(report, indent=2, sort_keys=True))
        if _project_sync_refused():
            raise click.exceptions.Exit(2)
        return
    click.echo(f"sync: {'on' if report['enabled'] else 'off'}; "
               f"outbox: {'ready' if report['initialised'] else 'not initialised'}")
    click.echo(f"shared: {report['shared']['notes']} notes, {report['shared']['sidecars']} sidecars")
    click.echo(f"held back: {report['held']['total']} notes")
    for reason, n in report["held"]["by_reason"].items():
        click.echo(f"  held: {reason}: {n}")
    if report["refused"]:
        click.echo(f"refused: {report['refused']['count']} writes not committed ({report['refused']['reason']} setting); "
                   "fix the setting, then run reflect sync policy --refresh")
    click.echo(f"pending: {report['pending']}" + (f" ({report['queue_corrupt']} unreadable)" if report["queue_corrupt"] else "")
               + (f"; suspended: {report['suspended']}" if report["suspended"] else ""))
    if report["initialised"] and not report["policy"]["valid"]:
        click.echo("policy: the stored policy is missing or damaged; commits are refused (run reflect sync policy --refresh)")
    elif report["policy"]["drift"]:
        click.echo("policy: the user sync config differs from the stored policy; run reflect sync policy --refresh")
    if report["stale"]:
        click.echo(f"stale: {report['stale']} notes changed since they were last committed "
                   "(run sync init --commit-existing)")
    if report["merge_stuck"]:
        click.echo("merge_stuck: a failed merge could not be cleaned up (a git lock?); no merge runs until it is")
    if report["stale_lock"]:
        click.echo("stale_lock: a git lock older than the git timeout is waiting to be cleared by the next write")
    click.echo(f"commits: {report['commits']}; last commit: {report['last_commit'] or 'never'}")
    s = report["sync"]
    click.echo(f"syncs: {s['syncs']}; conflicts: {s['conflicts']}; false conflicts: {s['false_conflicts']}; "
               f"not taken here: {s['dropped']}; last sync: {s['last_sync'] or 'never'}; hub: {'set' if s['hub'] else 'none'}")
    if _project_sync_refused():
        raise click.exceptions.Exit(2)


@sync_group.command("commit", hidden=True)
@click.argument("note", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--kb", "kb", type=click.Path(file_okay=False, path_type=Path), default=None)
def sync_commit(note: Path, kb: Path | None):
    """Commit one written note to the outbox (called by writers outside the engine). Never fails the caller."""
    click.echo(outbox.commit_on_write(_kb_root(kb), note, from_queue=True))


def _fail_on_gate_errors(errors: int) -> None:
    if errors:
        click.echo(f"{errors} problem(s): files held as gate_error, or folders that could not be read", err=True)
        raise click.exceptions.Exit(1)
