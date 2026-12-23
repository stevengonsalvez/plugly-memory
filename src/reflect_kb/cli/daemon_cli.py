"""``reflect daemon`` subgroup: read-only view of the model daemon's counters."""

from __future__ import annotations

import json
from pathlib import Path

import click

from reflect_kb import daemon_stats, model_daemon
from reflect_kb.identity import getenv


def _state_dir() -> Path:
    return Path(getenv("REFLECT_STATE_DIR", str(Path.home() / ".reflect")))


def _socket_present() -> bool:
    try:
        return model_daemon.socket_path().exists()
    except OSError:
        return False


@click.group("daemon")
def daemon_group():
    """Inspect the model daemon (embed/rerank server)."""


@daemon_group.command("stop")
def stop_command():
    """Ask the running daemon to exit; the next client starts one from the installed build.

    Run once after an upgrade: a daemon keeps the code it started with.
    """
    if model_daemon._request({"op": "shutdown"}, 5.0):
        click.echo("daemon stopped (shutdown acknowledged)")
    else:
        click.echo("no reply within 5s (daemon absent or busy)")


@daemon_group.command("stats")
@click.option("--minutes", default=15, show_default=True, help="Window to total over.")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def stats_command(minutes: int, as_json: bool):
    """Calls per minute by op and caller, cache hit rate, CPU and skipped notices."""
    path = model_daemon.stats_path()
    data = daemon_stats.load_stats(path) if path else None
    if data is None:
        click.echo(json.dumps({"available": False}) if as_json else "no daemon stats yet")
        return
    summary = daemon_stats.summarize(data, minutes)
    summary["stale"] = summary["stale"] or not _socket_present()  # a reused pid is not our daemon
    summary["notices_skipped"] = daemon_stats.count_skips(_state_dir(), minutes)
    if as_json:
        click.echo(json.dumps(summary))
        return
    state = "not running, counters are from its last run" if summary["stale"] else "running"
    click.echo(f"window: last {summary['window_minutes']} min (daemon pid {summary['pid']}, {state})")
    click.echo(f"calls: {summary['calls_total']} ({summary['calls_per_min']}/min)")
    for key, n in summary["calls"].items():
        click.echo(f"  {key}: {n}")
    rate = summary["cache_hit_rate"]
    click.echo(
        f"embed cache: {summary['cache_hits']} hits, {summary['cache_misses']} misses"
        + ("" if rate is None else f" ({rate * 100:.0f}% hit)")
        + f", {summary['cache_entries']} entries"
    )
    click.echo(f"cpu: {summary['daemon_cpu_s']} s ({summary['daemon_cpu_pct']}% of one core)")
    rss = summary["rss_kb"]
    click.echo(f"peak rss: {rss} kB" if rss is not None else "peak rss: n/a")
    click.echo(f"notices skipped: {sum(summary['notices_skipped'].values())} {summary['notices_skipped']}")
