"""Shared plugin test config: reap every process group a test spawned."""

from procgroup import _reap_spawned_groups  # noqa: F401  (autouse fixture, see tests/procgroup.py)
