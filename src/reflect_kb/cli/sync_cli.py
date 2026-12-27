"""reflect sync: read-only tools for sharing a KB between machines."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import click

from reflect_kb import outbound, outbox, outbox_index, outbox_sync, outbox_trust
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
    click.echo(f"signing key: {outbox_trust.own_fingerprint()}")
    click.echo(f"to pair another machine: run 'reflect sync trust {outbox.host_id()}' there and type this fingerprint")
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
                "held_list": "the held-back list is unreadable, nothing was published",
                "untrusted_tip": _untrusted_tip_text(result),
                "unsigned_tip": "the commit to publish is not signed by this machine's key, so it was not pushed to main"}.get(
                    result.reason, result.reason)
        click.echo(f"sync stopped: {said}", err=True)
        raise click.exceptions.Exit(1)
    if result.unconfirmed:
        click.echo("this machine's key is not part of main yet: only its branch was pushed. On a machine you trust run "
                   f"'reflect sync trust {outbox.host_id()}' (type this machine's fingerprint), sync there, then sync here again")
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
    if report["signing"]["fingerprint"]:
        trust = report["trust"]
        click.echo(f"signing key: {report['signing']['fingerprint']}; machines pinned here: {trust['trusted']}; "
                   f"revoked: {trust['revoked']}")
        if trust["damaged"]:
            click.echo("trust: the trust list is missing or unreadable; no sync runs until it is restored")
        for pending in trust["pending_revokes"]:
            click.echo(f"REVOKE PENDING for machine {pending}: a machine you trust asked to revoke a key you pinned; tips it signs "
                       f"are refused until you run reflect sync revoke {pending} or reflect sync trust {pending}")
    elif report["initialised"]:
        click.echo("signing: this outbox has no signing key; commits are refused (run reflect sync init)")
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


def _untrusted_tip_text(result) -> str:
    if result.tip_reason == "rewrite":
        return ("main did not move forward from the last main this machine accepted (it was rewritten or removed on the hub). "
                "Nothing was taken or published. Remove the access of whoever did it; the command that puts a trusted tip "
                "back on top comes in 4b")
    if result.tip_reason == "revoked_signer":
        return ("main's new commits include one signed by a key revoked here. Nothing was taken or published. "
                "Remove that machine's access to the hub and put a trusted tip back (4b brings the command)")
    if result.tip_reason == "pending_revoke":
        return (f"main's last commit was written by machine {result.tip_host}, whose revoke is pending: a machine you trust asked "
                f"to revoke it. Decide on this machine: reflect sync revoke {result.tip_host}, or reflect sync trust {result.tip_host} to keep it")
    who = (f"machine {result.tip_host}" if result.tip_host
           else f"an unknown key ({result.tip_fingerprint})" if result.tip_fingerprint else "an unsigned or unreadable signature")
    return (f"main's last commit was written by {who}, which this machine does not trust. Nothing was taken or published. "
            "If it is yours, run reflect sync trust <id>; if not, remove its access to the hub")


def _interactive() -> bool:
    """Is a person at a terminal? Confirming a machine cannot be done by a script or an agent's pipe."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def _need_outbox() -> Path:
    repo = outbox.outbox_repo()
    if repo is None:
        click.echo("run reflect sync init first", err=True)
        raise click.exceptions.Exit(2)
    return repo


@sync_group.command("hosts")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def sync_hosts(as_json: bool):
    """List the machines whose host files this machine has seen, and whether it trusts each key.

    States: this machine; trusted (confirmed here, or by a trusted machine); pending (new, not confirmed);
    changed (another key of that id is trusted: the new one is not); revoked. Local only.

    Examples:
        reflect sync hosts
        reflect sync hosts --json
    """
    if _project_sync_refused():
        raise click.exceptions.Exit(2)
    repo = _need_outbox()
    try:
        rows = outbox_trust.host_rows(repo)
    except outbox.OutboxError as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(2) from exc
    if as_json:
        click.echo(json.dumps({"this": outbox.host_id(), "hosts": rows}, indent=2, sort_keys=True))
        return
    for row in rows:
        click.echo(f"{row['id']}  {row['state']:<12} {row['fingerprint']}" + ("  (retired)" if row["retired"] else ""))
    if not rows:
        click.echo("no host files yet")


@sync_group.command("trust")
@click.argument("host")
@click.option("--kb", "kb", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="KB home: the directory that holds documents/ (default: the live KB)")
def sync_trust(host: str, kb: Path | None):
    """Pin another machine's signing key, by typing its fingerprint.

    Run this yourself in a terminal: it will not take the fingerprint from a pipe or a script. Read the
    fingerprint on the other machine (reflect sync status there), compare, then type it. After that this
    machine merges main when that machine wrote its last commit, and a signed confirmation lets the machines
    that trust this one follow (and lets that machine write main) after the next sync now.

    Examples:
        reflect sync trust 0123456789abcdef
    """
    if _project_sync_refused():
        raise click.exceptions.Exit(2)
    if not _interactive():
        click.echo("confirming a machine needs a terminal: run this yourself, it cannot be scripted", err=True)
        raise click.exceptions.Exit(2)
    repo = _need_outbox()
    try:
        rows = [r for r in outbox_trust.host_rows(repo) if r["id"] == host]
    except outbox.OutboxError as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(2) from exc
    if not rows:
        click.echo("no host file for that machine has arrived here: run reflect sync now first", err=True)
        raise click.exceptions.Exit(2)
    for row in rows:
        click.echo(f"machine {host}: state {row['state']}; key {row['fingerprint']}")
    typed = click.prompt("Type the fingerprint shown on that machine to confirm it", prompt_suffix=": ", err=True)
    try:
        outbox_sync.trust_machine(_kb_root(kb), host, typed)
    except (outbox.OutboxError, outbound.OutboundConfigError, ImportError) as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(2) from exc
    click.echo(f"trusted {host}. Run reflect sync now to share the confirmation.")


@sync_group.command("rekey")
@click.option("--kb", "kb", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="KB home: the directory that holds documents/ (default: the live KB)")
def sync_rekey(kb: Path | None):
    """Give this machine a new signing key. This is how a revoked machine comes back.

    A revoked key stays revoked everywhere. The old key pair is moved aside (never deleted), a new one is made and
    this machine's host file is committed with it. The new key is not part of main until the owner confirms it on a
    machine that is trusted: run reflect sync trust <this id> there and type the fingerprint printed here. Run it
    yourself in a terminal.

    Examples:
        reflect sync rekey
    """
    if _project_sync_refused():
        raise click.exceptions.Exit(2)
    if not _interactive():
        click.echo("changing this machine's key needs a terminal: run this yourself, it cannot be scripted", err=True)
        raise click.exceptions.Exit(2)
    _need_outbox()
    try:
        fingerprint = outbox_sync.rekey_machine(_kb_root(kb))
    except (outbox.OutboxError, outbound.OutboundConfigError, ImportError) as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(2) from exc
    click.echo(f"new signing key: {fingerprint}")
    click.echo(f"to confirm it: run 'reflect sync trust {outbox.host_id()}' on a machine you trust and type this fingerprint; "
               "until then this machine pushes only its own branch")


@sync_group.command("revoke")
@click.argument("host")
@click.option("--drop-notes", "--drop", "drop_notes", is_flag=True,
              help="Also remove the notes whose first adding commit that machine's key signed")
@click.option("--anyway", is_flag=True,
              help="Revoke even though machines trusted only through it would drop to pending")
@click.option("--kb", "kb", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="KB home: the directory that holds documents/ (default: the live KB)")
def sync_revoke(host: str, drop_notes: bool, anyway: bool, kb: Path | None):
    """Stop trusting a machine's key.

    A signed Sync-Revoke commit makes the machines that trust this one follow. Machines that are trusted only
    through the revoked one drop to pending: the command lists them and stops unless they are pinned first
    (reflect sync trust <id>) or --anyway is given. It does NOT stop that machine pushing: remove its key from the
    remote (for a hub, take away its write access or its deploy key). With --drop-notes the notes whose first adding
    commit its key signed are removed here and, with the next sync, everywhere. Notes stay without it.

    Examples:
        reflect sync revoke 0123456789abcdef
        reflect sync revoke 0123456789abcdef --drop-notes
    """
    if _project_sync_refused():
        raise click.exceptions.Exit(2)
    _need_outbox()
    try:
        done = outbox_sync.revoke_machine(_kb_root(kb), host, drop_notes=drop_notes, anyway=anyway)
    except (outbox.OutboxError, outbound.OutboundConfigError, ImportError) as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(2) from exc
    click.echo(f"revoked {host} here: main is no longer merged when its key wrote the last commit")
    if done.dependants:
        click.echo("dropped to pending (trusted only through it): " + ", ".join(done.dependants))
    if drop_notes:
        click.echo(f"removed what it added: {done.dropped} paths; run reflect sync now --reindex to share the removal "
                   "and bring the search index in line")
        for host_id, count in sorted(done.kept.items()):
            click.echo(f"kept: {count} note(s) edited since by machine {host_id}")
    if done.closed_main:
        click.echo("main's last commit was signed by that key: main stays closed to this machine until its access is gone "
                   "and a trusted commit is on top (4b brings the command; until then reset main on the hub by hand)")
    click.echo("This does not stop that machine pushing. Remove its key from the remote: for a hub, take away its "
               "write access (its deploy key or its account). Until then it can still push.")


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
