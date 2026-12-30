"""reflect sync: read-only tools for sharing a KB between machines."""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

import click

from reflect_kb import outbound, outbox, outbox_hosts, outbox_index, outbox_sync, outbox_trust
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
    click.echo("what was already pushed stays in the hub's history: what was shared once was shared")
    for reason, n in counts["held_by_reason"].items():
        click.echo(f"  held: {reason}: {n}")
    if counts["failed"]:
        click.echo(retry, err=True)
        raise click.exceptions.Exit(1)


@sync_group.command("now")
@click.option("--hub", "hub", type=str, default=None,
              help="The hub for this run: a bare git repo in a local folder (path or file:// URL). Without it the stored remote is used, else the folder of an earlier run.")
@click.option("--kb", "kb", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="KB home: the directory that holds documents/ (default: the live KB)")
@click.option("--reindex", "reindex", is_flag=True,
              help="Then bring the search index in line with the notes that came from other machines (needs the graph extra)")
def sync_now(hub: str | None, kb: Path | None, reindex: bool):
    """Meet the other machines through a local hub: merge its main into this host's branch, then publish.

    With --hub, or with no remote stored, the hub is a local folder (a URL there exits 2). Without
    --hub, the remote stored by sync remote set is used and this sync sends to it and pulls from
    it; the output says which kind was used. Needs sync init first and the stored policy; refuses
    while a project-level sync setting or REFLECT_SYNC_EXCLUDE_PROJECTS exists. Prints counts only.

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
    click.echo(f"syncing with: {result.source}")
    click.echo(f"conflicts: {result.conflicts}; false conflicts: {result.false_conflicts}; "
               f"edits kept against a removal: {result.kept_edit}; not taken here: {result.not_taken}; "
               f"retries: {result.retries}")
    if not result.ok:
        said = {"busy": "main kept moving (busy), try again",
                "held_list": "the held-back list is unreadable, nothing was published",
                "untrusted_tip": _untrusted_tip_text(result),
                "unsigned_tip": "the commit to publish is not signed by this machine's key, so it was not pushed to main",
                "too_big": "what the hub has is bigger than a pull may be: nothing was taken, run it again after the hub is looked at",
                "push_refused": "a secret was found in a file about to be pushed: nothing was pushed and the file was removed; sync again"}.get(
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
@click.option("--held", "held", is_flag=True, help="List the notes of this machine that are held back, why, and how to fix each")
def sync_status(as_json: bool, held: bool):
    """Show outbox state. Counts only: no titles, paths or project names.

    Read-only: it creates nothing and starts no git process. With --held it lists the paths of
    this machine's held-back notes instead (for your terminal: keep that list on this machine).

    Examples:
        reflect sync status
        reflect sync status --json
        reflect sync status --held
    """
    if held:
        rows = outbox.held_notes()
        if as_json:
            click.echo(json.dumps([{"path": rel, "reasons": reasons, "fix": [outbox.held_fix(r) for r in reasons]}
                                   for rel, reasons in rows], indent=2))
            return
        for rel, reasons in rows:
            click.echo(f"{rel}: {', '.join(reasons)}")
            for reason in reasons:
                click.echo(f"  fix: {outbox.held_fix(reason)}")
        click.echo(f"held back: {len(rows)} notes")
        return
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
        click.echo(f"    fix: {outbox.held_fix(reason)}")
    if report["held"]["total"]:
        click.echo("  reflect sync status --held lists them (paths: keep that list on this machine)")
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
    click.echo(f"last push: {s['last_push'] or 'never'}; last pull: {s['last_pull'] or 'never'}"
               + ("; refused: " + ", ".join(f"{k} {v}" for k, v in s["refused_by_reason"].items()) if s["refused_by_reason"] else "")
               + (f"; previous hub: {s['previous_hub']['pending']} machine(s) not seen on the new remote yet" if s["previous_hub"] else ""))
    click.echo(f"syncs: {s['syncs']}; conflicts: {s['conflicts']}; false conflicts: {s['false_conflicts']}; "
               f"not taken here: {s['dropped']}; last sync: {s['last_sync'] or 'never'}; hub: {'set' if s['hub'] else 'none'}; "
               f"remote: {'set' if s['remote'] else 'none'}; push refused: {s['push_refused']}")
    if _project_sync_refused():
        raise click.exceptions.Exit(2)


def _untrusted_tip_text(result) -> str:
    if result.tip_reason == "no_main":
        return ("the hub has no main, but this machine accepted one before. If you moved to a new, empty remote, "
                "that move is not available yet (it comes in a later part): nothing was lost here and only this machine's "
                "own branch was sent. If you did not, main was removed on the hub: remove the access of whoever did it, then run reflect sync reclaim")
    if result.tip_reason == "rewrite":
        return ("main did not move forward from the last main this machine accepted (it was rewritten or removed on the hub). "
                "Nothing was taken or published. Remove the access of whoever did it, then run reflect sync reclaim")
    if result.tip_reason == "revoked_signer":
        return ("main's new commits include one signed by a key revoked here. Nothing was taken or published. "
                "Remove that machine's access to the hub, then run reflect sync reclaim to put a trusted tip back")
    if not result.tip_fingerprint:
        return ("main's last commit has no valid ssh signature, so this machine does not trust it. Nothing was taken or "
                "published. If this hub was made before signing, start with a new, empty hub folder; otherwise remove "
                "the access of whoever wrote it, then run reflect sync reclaim")
    who = (f"machine {result.tip_host}" if result.tip_host else f"an unknown key ({result.tip_fingerprint})")
    return (f"main's last commit was written by {who}, which this machine does not trust. Nothing was taken or published. "
            "If it is yours, run reflect sync trust <id>; if not, remove its access to the hub, then run reflect sync reclaim")


def _interactive() -> bool:
    """Is a person at a terminal? Confirming a machine cannot be done by a script or an agent's pipe."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def _need_outbox() -> Path:
    repo = outbox.outbox_repo()
    if repo is None:
        click.echo("run reflect sync init first", err=True)
        raise click.exceptions.Exit(2)
    return repo


@sync_group.group("remote")
def sync_remote():
    """The remote the machines of one owner share (stored in the sync config, never in a note)."""


@sync_remote.command("set")
@click.argument("url")
@click.option("--allow-local", "allow_local", is_flag=True, hidden=True, help="A local bare folder instead of a url (tests, a local hub)")
@click.option("--kb", "kb", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="KB home: the directory that holds documents/ (default: the live KB)")
def sync_remote_set(url: str, allow_local: bool, kb: Path | None):
    """Store the remote address: ssh://host/path, user@host:path or https://host/path, without credentials.

    A private repository that only your machines can write. The address is stored and checked, and never shown again (not
    in sync status either). After this, sync now without --hub pulls from it and sends to it. If this machine already
    shares notes through a hub or another remote, this moves the set: the new remote must exist and be empty, or hold a
    main this machine trusts (a foreign or rewritten main is refused); on an empty one this machine's accepted main and
    its branch are sent. Notes that are not shared yet stay in this machine's branch. Run it on every machine: sync
    status says how many have not been seen on the new remote yet. The deploy key of each machine is its signing key.

    Examples:
        reflect sync remote set git@github.com:me/kb.git
    """
    if _project_sync_refused():
        raise click.exceptions.Exit(2)
    _need_outbox()
    try:
        moved = outbox_sync.move_remote(_kb_root(kb), url, allow_local=allow_local)
    except (outbox.OutboxError, outbound.OutboundConfigError, ImportError) as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(2) from exc
    click.echo("remote stored. Owner's checklist: a private repository, no collaborators, one deploy key per machine "
               "(its signing key) with write access, no other keys or tokens on it, no CI that can push.")
    if moved.pushed:
        click.echo("this machine's accepted main and its branch are on the new remote")
    if moved.joined:
        click.echo("two mains were joined: the new remote's main and the one this machine accepted were merged, both sides' notes "
                   "are kept; the next sync publishes the result")
    if moved.waiting:
        click.echo(f"{moved.waiting} machine(s) of the set have not been seen on the new remote yet: run the same command there "
                   "(reflect sync status shows how many are left)")


@sync_group.command("join")
@click.option("--remote", "remote", type=str, default=None, help="The remote of your set: ssh://host/path, user@host:path or https://host/path, no credentials")
@click.option("--hub", "hub", type=str, default=None, help="A bare git repository in a local folder, instead of a remote")
@click.option("--kb", "kb", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="KB home: the directory that holds documents/ (default: the live KB)")
@click.option("--reindex/--no-reindex", default=True, help="Then bring the search index in line with the notes that came (default: yes)")
def sync_join(remote: str | None, hub: str | None, kb: Path | None, reindex: bool):
    """Bring this machine into your set of machines.

    The repository must exist already: join never creates it. It makes a copy of the notes first, makes this machine's
    key, takes the remote's main into quarantine, and trusts nothing until you type the fingerprint of one machine you
    already use (reflect sync hosts there, or reflect sync status). This machine writes main once a machine in the set
    confirms it (reflect sync trust <this id> there). Run it yourself in a terminal. It stops without changes to the notes;
    run it again to carry on.

    Examples:
        reflect sync join --remote git@github.com:me/kb.git
    """
    if _project_sync_refused():
        raise click.exceptions.Exit(2)
    if not _interactive():
        click.echo("joining needs a terminal: you type a fingerprint, it cannot be scripted", err=True)
        raise click.exceptions.Exit(2)

    def ask(rows: list[dict]) -> str:
        for row in rows:
            click.echo(f"machine {row['id']} (not trusted yet)")
        return click.prompt("Type the fingerprint of one machine you already use (shown there by reflect sync status)",
                            prompt_suffix=": ", err=True)

    try:
        done = outbox_sync.join_machine(_kb_root(kb), hub_spec=hub, remote_spec=remote, ask=ask)
    except (outbox.OutboxError, outbound.OutboundConfigError, ImportError) as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(2) from exc
    if done.backup:
        click.echo(f"a copy of the notes was made first: {done.backup}")
        click.echo("the copy stays on this machine until you remove it")
    click.echo(f"this machine: {outbox.host_id()}; signing key {done.fingerprint}")
    if done.key_needed:
        click.echo(f"public key ({done.public_key_path}):")
        click.echo(done.public_key)
        click.echo("Nothing was fetched yet. Add this key to the repository as a deploy key with write access (on GitHub: "
                   f"gh repo deploy-key add {shlex.quote(done.public_key_path)} --allow-write -R <owner>/<repo>), then run the same "
                   "reflect sync join again")
        return
    if done.first:
        click.echo("the repository had no main: this machine wrote it and is the first machine")
    else:
        click.echo(f"trusted machine {done.pinned}. This machine's key is part of main once a machine in the set confirms it: "
                   f"there run 'reflect sync trust {outbox.host_id()}' (type the key above), sync there, then sync here again")
    click.echo("Owner's checklist: " + "A private repository, no collaborators, one deploy key per machine (its signing key) with write access, no other keys or tokens on it, no CI that can push.")
    if not outbox.enabled():
        click.echo("sync.enabled is off: nothing is committed on write until a user-level reflect.toml sets it")
    if reindex:
        try:
            indexed = outbox_index.update_index(_kb_root(kb))
        except (outbox.OutboxError, ImportError) as exc:
            click.echo(f"index: not updated ({exc}); run reflect sync now --reindex", err=True)
        else:
            if indexed is not None:
                click.echo(f"index: {indexed.indexed} added; {'complete' if indexed.complete else 'stopped early'}")


@sync_group.command("reclaim")
@click.option("--hub", "hub", type=str, default=None, help="The hub folder, when this machine syncs with a folder given for the run")
@click.option("--kb", "kb", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="KB home: the directory that holds documents/ (default: the live KB)")
def sync_reclaim(hub: str | None, kb: Path | None):
    """Put the main this machine accepted back on top of a main that is untrusted or was rewritten.

    First remove the access of whoever wrote that main on the remote (sync cannot do it). Then run this yourself in a
    terminal and type that machine's id or fingerprint (shown below) to say its access is gone. One signed commit goes to
    the remote's main on top of what is there: its tree is exactly the main this machine accepted, and it names what it
    replaced. Other machines accept it when they trust its signer and its tree is a main they accept too. Only a machine
    whose key is part of main can do this. If main moves while it runs, it stops: nothing is retried.

    Examples:
        reflect sync reclaim
    """
    if _project_sync_refused():
        raise click.exceptions.Exit(2)
    if not _interactive():
        click.echo("reclaiming needs a terminal: you type the writer's id or fingerprint, it cannot be scripted", err=True)
        raise click.exceptions.Exit(2)
    _need_outbox()

    def ask(info: dict) -> str:
        click.echo(f"main on the remote is not one this machine trusts. Written by: "
                   f"{info['host'] or 'an unknown machine'} ({info['fingerprint'] or 'no valid signature'})")
        click.echo(f"it will be covered by a commit holding the main accepted here ({info['accepted'][:12]})")
        return click.prompt("Type the id or fingerprint above once its access to the remote is removed "
                            "(or 'unknown' when nothing is shown)", prompt_suffix=": ", err=True)

    try:
        done = outbox_sync.reclaim_machine(_kb_root(kb), hub, ask=ask)
    except (outbox.OutboxError, outbound.OutboundConfigError, ImportError) as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(2) from exc
    click.echo(f"main put back ({done.commit[:12]}); writer {done.writer}. Run reflect sync now here, and on the other machines "
               "(they accept it when its tree is a main they accept). Revoke that machine's key with reflect sync revoke")


@sync_group.command("leave")
@click.option("--hub", "hub", type=str, default=None, help="The hub folder, when this machine syncs with a folder given for the run")
@click.option("--kb", "kb", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="KB home: the directory that holds documents/ (default: the live KB)")
@click.option("--yes", "yes", is_flag=True, help="Do not ask")
def sync_leave(hub: str | None, kb: Path | None, yes: bool):
    """Leave your set of machines. The notes on every machine, and on main, stay.

    A last sync; this machine's host file is marked retired (signed) and shared; the tag retired/host/<id> is put on the
    remote and this machine's branch there is deleted. To come back, run reflect sync rekey (a new machine) and have
    it confirmed. Removing this machine's key from the remote is still yours to do.

    Examples:
        reflect sync leave
    """
    if _project_sync_refused():
        raise click.exceptions.Exit(2)
    _need_outbox()
    if not yes:
        click.confirm("Leave the set? This machine stops syncing; its notes stay everywhere", abort=True, err=True)
    try:
        host = outbox_sync.leave_machine(_kb_root(kb), hub)
    except (outbox.OutboxError, outbound.OutboundConfigError, ImportError) as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(2) from exc
    click.echo(f"machine {host} left: retired, tagged retired/host/{host}, its branch on the remote deleted. "
               "Remove its deploy key from the remote yourself: until then it can still push")


@sync_group.command("hosts")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def sync_hosts(as_json: bool):
    """List the machines whose host files this machine has seen, and whether it trusts each key.

    States: this machine; trusted (confirmed here, or by a trusted machine); pending (new, not confirmed);
    changed (another key of that id is trusted: the new one is not); two keys (that id was confirmed with two keys,
    shares its key with another id, or was named by a revoke of another key, so it is not trusted through confirmations:
    on that machine run reflect sync rekey, then trust its new id and revoke the old one); revoked. Local only.

    Examples:
        reflect sync hosts
        reflect sync hosts --json
    """
    if _project_sync_refused():
        raise click.exceptions.Exit(2)
    repo = _need_outbox()
    try:
        rows = outbox_hosts.host_rows(repo)
    except outbox.OutboxError as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(2) from exc
    if as_json:
        click.echo(json.dumps({"this": outbox.host_id(), "hosts": rows}, indent=2, sort_keys=True))
        return
    for row in rows:
        click.echo(f"{row['id']}  {row['state']:<12} {row['fingerprint']}" + (("  (retired; its key stays trusted until you revoke it)" if row["state"] == "trusted" else "  (retired)") if row["retired"] else ""))
    if any(row["state"] == "two keys" for row in rows):
        click.echo("an id marked 'two keys' is not trusted through confirmations; if this machine pinned two keys for it, both stay "
                   "trusted here. On that machine run reflect sync rekey, then trust its new id here and revoke the old id")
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
        rows = [r for r in outbox_hosts.host_rows(repo) if r["id"] == host]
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
        try:
            outbox_sync.trust_machine(_kb_root(kb), host, typed)
        except outbox_hosts.AdvisoryError as exc:
            click.echo(str(exc), err=True)
            again = click.prompt(f"Type the id of the machine this one revoked ({exc.machines[0]}) to go on", prompt_suffix=": ", err=True)
            if again.strip() not in exc.machines:
                raise outbox.OutboxError("not confirmed") from exc
            outbox_sync.trust_machine(_kb_root(kb), host, typed, again=True)
    except (outbox.OutboxError, outbound.OutboundConfigError, ImportError) as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(2) from exc
    click.echo(f"trusted {host}. Run reflect sync now to share the confirmation.")


@sync_group.command("rekey")
@click.option("--kb", "kb", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="KB home: the directory that holds documents/ (default: the live KB)")
@click.option("--anyway", "anyway", is_flag=True, help="Rekey although a trust or revoke decision of this machine was not published")
def sync_rekey(kb: Path | None, anyway: bool):
    """Give this machine a new id and a new key. This is how a revoked machine comes back.

    A new key is a new machine: a new id, a new key and a new branch with one commit signed by the new key, whose tree
    is this machine's current tree and whose parent is the last main this machine accepted. The old id and branch stay.
    The owner trusts the new id on a machine that is trusted (reflect sync trust <new id>, typing the fingerprint
    printed here) and revokes the old id there. Run it yourself in a terminal. It is refused while a trust or revoke decision of
    this machine is unpublished (run sync now first). A rekey that stopped can be run again: it finishes the same rotation. The
    old private key is kept in a private old-* folder of the state folder (nothing needs it any more; remove it by hand once
    the old id is revoked everywhere).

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
        old_id, new_id, fingerprint = outbox_sync.rekey_machine(_kb_root(kb), anyway=anyway)
    except (outbox.OutboxError, outbound.OutboundConfigError, ImportError) as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(2) from exc
    click.echo(f"new machine id: {new_id}; new signing key: {fingerprint}")
    click.echo(f"on a machine you trust run 'reflect sync trust {new_id}' (type this fingerprint) and 'reflect sync revoke {old_id}'; "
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
        click.echo("main's last commit was signed by that key and this machine had not accepted it yet: main stays closed to "
                   "this machine, so the revoke does not spread (run reflect sync now before revoking next time). Reset main on the hub "
                   "to a trusted commit by hand until 4b brings the command")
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
