"""A child pytest spawned with the overlay's env resolves scratch, build and session basetemp under the run's holder at `pytest_configure` and at collection, before any function-scoped fixture runs."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import run_scratch
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _isolated_system_temp  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]

_PROBE_CONFTEST = '''\
import json
import os
from pathlib import Path

import pytest

from coordinator_core import run_scratch

OUT = Path(os.environ["PROBE_OUT"])


def _record(stage, config):
    factory = getattr(config, "_tmp_path_factory", None)
    row = {
        "stage": stage,
        "scratch_root": str(run_scratch.scratch_root()),
        "build_root": str(run_scratch.build_root()),
        "basetemp": str(factory.getbasetemp()) if factory is not None else None,
    }
    with OUT.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\\n")


@pytest.hookimpl(trylast=True)
def pytest_configure(config):
    _record("configure", config)


def pytest_collection_modifyitems(config, items):
    _record("collection", config)
'''

_PROBE_TEST = "def test_probe():\n    assert True\n"
_PIN_KEYS = (
    run_scratch.SCRATCH_PIN_ENV,
    run_scratch.BUILD_PIN_ENV,
    run_scratch.root_env_name(run_scratch.SCRATCH),
    run_scratch.root_env_name(run_scratch.BUILD),
)


@pytest.fixture(autouse=True)
def _scratch_root(tmp_path, monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", str(tmp_path / "scratch-root"))
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_BUILD_ROOT", str(tmp_path / "build-root"))


def _probe_repo(tmp_path: Path) -> Path:
    root = tmp_path / "probe-repo"
    (root / "t").mkdir(parents=True)
    (root / "t" / "conftest.py").write_text(_PROBE_CONFTEST, encoding="utf-8")
    (root / "t" / "test_probe.py").write_text(_PROBE_TEST, encoding="utf-8")
    return root


def _spawn(root: Path, env: dict, out: Path, basetemp: Path | None) -> list:
    env = {**env, "PROBE_OUT": str(out), "PYTHONPATH": str(Path(run_scratch.__file__).resolve().parents[1])}
    argv = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(root)]
    if basetemp is not None:
        argv += ["--basetemp", str(basetemp)]
    done = subprocess.run([*argv, "t/test_probe.py"], cwd=root, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [r["stage"] for r in rows] == ["configure", "collection"], rows
    return rows


def _under(path: str, parent: Path) -> bool:
    return Path(os.path.realpath(path)).is_relative_to(Path(os.path.realpath(parent)))


@pytest.fixture
def claimed(tmp_path):
    root = _probe_repo(tmp_path)
    holder, basetemp, tmp = cov._claim_run_dirs(root, "pinned")
    try:
        yield root, holder, basetemp, tmp
    finally:
        cov._finish_holder(holder, root, "pinned", "test")


def _assert_pinned(rows, root: Path, holder: Path, tmp: Path):
    parent_kind_dir = run_scratch.kind_dir_for(cov._repo_segment(root), cov.RUN_HOLDER_KIND)
    for row in rows:
        assert _under(row["scratch_root"], tmp / "child-scratch"), row
        assert _under(row["build_root"], tmp / "child-scratch"), row
        assert _under(row["basetemp"], holder), row
        assert Path(os.path.realpath(row["scratch_root"])) != Path(os.path.realpath(run_scratch.scratch_root())), row
        assert not _under(str(parent_kind_dir), Path(row["scratch_root"])), row


def test_child_scratch_and_session_basetemp_resolve_under_the_holder_at_configure_and_collection(tmp_path, claimed):
    root, holder, basetemp, tmp = claimed
    env = cov._pytest_env(tmp, root, ["t/test_probe.py"])

    rows = _spawn(root, env, tmp_path / "probe-out", basetemp)

    _assert_pinned(rows, root, holder, tmp)


def test_child_without_a_basetemp_argument_places_its_session_basetemp_under_the_holder_tmp(tmp_path, claimed):
    root, holder, _, tmp = claimed
    env = cov._pytest_env(tmp, root, ["t/test_probe.py"])

    rows = _spawn(root, env, tmp_path / "probe-out", None)

    assert all(_under(r["basetemp"], tmp) for r in rows), rows
    assert all(_under(r["scratch_root"], tmp / "child-scratch") for r in rows), rows


def test_child_without_the_pins_resolves_scratch_outside_the_holder(tmp_path, claimed):
    root, holder, basetemp, tmp = claimed
    env = {k: v for k, v in cov._pytest_env(tmp, root, ["t/test_probe.py"]).items() if k not in _PIN_KEYS}
    env["MACHINE_LOCAL_PATHS_SCRATCH_ROOT"] = os.environ["MACHINE_LOCAL_PATHS_SCRATCH_ROOT"]

    rows = _spawn(root, env, tmp_path / "probe-out", basetemp)

    assert all(not _under(r["scratch_root"], tmp / "child-scratch") for r in rows), rows
