"""The legacy reflect-kb distribution must never own files the engine needs."""
import shutil
import subprocess
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "packaging" / "reflect-kb-bridge"


def _toml(path):
    return tomllib.loads(path.read_text())


def test_bridge_version_pin_and_extras_track_the_engine():
    engine, bridge = _toml(ROOT / "pyproject.toml")["project"], _toml(BRIDGE / "pyproject.toml")["project"]
    assert bridge["name"] == "reflect-kb" and engine["name"] == "plugly-memory"
    assert bridge["version"] == engine["version"]
    assert bridge["dependencies"] == [f"plugly-memory=={engine['version']}"]
    # every extra of the engine stays installable through the old name
    for extra in ("graph", "postgres", "dev"):
        assert bridge["optional-dependencies"][extra] == [f"plugly-memory[{extra}]=={engine['version']}"]
        assert extra in engine["optional-dependencies"]


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv to build wheels")
def test_bridge_wheel_owns_no_files_and_removing_it_cannot_break_the_engine(tmp_path):
    for source, out in ((ROOT, tmp_path / "engine"), (BRIDGE, tmp_path / "bridge")):
        built = subprocess.run(["uv", "build", "--wheel", "-o", str(out), str(source)],
                               capture_output=True, text=True)
        assert built.returncode == 0, built.stderr
    engine_wheel = next((tmp_path / "engine").glob("*.whl"))
    bridge_wheel = next((tmp_path / "bridge").glob("*.whl"))

    def records(wheel):
        with zipfile.ZipFile(wheel) as archive:
            return set(archive.namelist()), archive.read(
                next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))).decode()

    engine_files, _ = records(engine_wheel)
    bridge_files, bridge_metadata = records(bridge_wheel)
    assert "Requires-Dist: plugly-memory==" in bridge_metadata
    payload = {n for n in bridge_files if ".dist-info/" not in n}
    assert payload == set(), f"the bridge must not ship files: {payload}"
    engine_payload = {n for n in engine_files if ".dist-info/" not in n}
    assert any(n.startswith("reflect_kb/") for n in engine_payload)
    # An install puts both wheels in one environment; removing the bridge deletes exactly
    # its own files, which cannot intersect the engine's.
    assert {n for n in bridge_files if ".dist-info/" not in n} & engine_payload == set()
    assert any(n.endswith("entry_points.txt") for n in engine_files)           # `reflect` stays with the engine
    assert not any(n.endswith("entry_points.txt") for n in bridge_files)
