"""reflect sync: read-only tools for sharing a KB between machines."""

from __future__ import annotations

import json
from pathlib import Path

import click

from reflect_kb import outbound

DOCUMENTS_DIR = outbound.DOCUMENTS_DIR


@click.group("sync")
def sync_group():
    """Shared-memory sync tools (nothing is synced yet)."""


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


def _fail_on_gate_errors(errors: int) -> None:
    if errors:
        click.echo(f"{errors} problem(s): files held as gate_error, or folders that could not be read", err=True)
        raise click.exceptions.Exit(1)
