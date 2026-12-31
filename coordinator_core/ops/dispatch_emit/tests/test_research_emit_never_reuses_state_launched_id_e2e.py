"""A full `coordinator-invoke dispatch.emit` never re-emits a run id whose durable state/warp record shows it launched or halted.

Shape follows the recorded 011519 replay: state/warp/<id> holds fire-intake.json, halted.json and run-stage.json,
and no scratch/warp/<id>/ dir exists, so only the durable record says the id was used.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT
from coordinator_core.testing import git_setup
from coordinator_core.content_root import POINTER_NAME
from coordinator_core.ops.dispatch_emit.tests.test_cli_research_route import _FIXTURE, _write_sizing
from coordinator_core.session import record_homes

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process]

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_ENGINE_ROOT = Path(__file__).resolve().parents[4]
_THREAD_CAPS = {k: "4" for k in (
    "OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
)}
_FIRE_INTAKE = {"fire_id": "968ab399", "sizing_rel": None}
_HALTED = {"status": "halted", "halted": "run_failed", "sizing_rel": None}
_RUN_STAGE = {"stage": "running"}
SHAPES = {
    "intake_only": {"fire-intake.json": _FIRE_INTAKE},
    "halted_only": {"halted.json": _HALTED},
    "archived_011519": {"fire-intake.json": _FIRE_INTAKE, "halted.json": _HALTED, "run-stage.json": _RUN_STAGE},
}


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, text=True, check=True, creationflags=_NOWIN,
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "commit", "-q", "--allow-empty", "-m", "seed")
    monkeypatch.chdir(r)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-state-launched")
    return r


@pytest.fixture
def settings_home(tmp_path) -> Path:
    """A settings home whose content-root pointer names a tree carrying the pipeline manifests the emit loads."""
    content = tmp_path / "content"
    shutil.copytree(_FIXTURE / "pipelines", content / "coordinator" / "pipelines")
    home = tmp_path / "settings"
    (home / "machine-local").mkdir(parents=True)
    (home / "machine-local" / POINTER_NAME).write_text(str(content), encoding="utf-8")
    return home


def _emit(repo: Path, settings_home: Path, params: dict) -> dict:
    """The installed-shape call: `coordinator-invoke --repo <repo> dispatch.emit '<params>'` run from this working tree."""
    env = {**os.environ, **_THREAD_CAPS, "COORDINATOR_SETTINGS_HOME": str(settings_home), "PYTHONPATH": os.pathsep.join(filter(None, [str(_ENGINE_ROOT), os.environ.get("PYTHONPATH")]))}
    proc = subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", "--repo", str(repo), "dispatch.emit", json.dumps(params)],
        cwd=repo, env=env, capture_output=True, text=True, timeout=300, creationflags=_NOWIN,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    envelope = json.loads(proc.stdout[proc.stdout.index("{"):])
    assert "error" not in envelope, envelope
    return envelope["result"]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_sha(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): _sha(p) for p in sorted(root.rglob("*")) if p.is_file()}


def _script_for(repo: Path, reply: dict) -> tuple[Path, Path]:
    script = Path(reply["path"])
    script = script if script.is_absolute() else repo / script
    return script, script.with_name(script.name + ".emitted.json")


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_a_state_launched_run_id_is_never_re_emitted(repo, settings_home, shape) -> None:
    sizing = _write_sizing(repo, "--research-class", "scouts", "--research-question", "What is X?")
    working = repo / "scratch" / "working"
    working.mkdir(parents=True)
    params = {"from_sizing": sizing, "target_root": str(repo), "scratch_dir": str(working)}

    first = _emit(repo, settings_home, params)
    assert "run_id" in first, first
    seeded = first["run_id"]
    old_script, old_sidecar = _script_for(repo, first)
    assert old_script.is_file() and old_sidecar.is_file()

    state = Path(record_homes.home_dir(str(repo), "warp")) / seeded
    state.mkdir(parents=True)
    for name, body in SHAPES[shape].items():
        (state / name).write_text(json.dumps(body), encoding="utf-8")
    shutil.rmtree(repo / RUN_DIR_ROOT / seeded, ignore_errors=True)
    assert not (repo / RUN_DIR_ROOT / seeded).exists()

    before = (_sha(old_script), _sha(old_sidecar), _tree_sha(working), _tree_sha(state))

    second = _emit(repo, settings_home, params)
    new_script, new_sidecar = _script_for(repo, second)

    assert second["run_id"] != seeded
    assert new_script != old_script and new_script.is_file() and new_sidecar.is_file()
    assert (_sha(old_script), _sha(old_sidecar), _tree_sha(working), _tree_sha(state)) == before


def test_an_unrecorded_same_digest_run_id_is_still_reused(repo, settings_home) -> None:
    sizing = _write_sizing(repo, "--research-class", "scouts", "--research-question", "What is X?")
    working = repo / "scratch" / "working"
    working.mkdir(parents=True)
    params = {"from_sizing": sizing, "target_root": str(repo), "scratch_dir": str(working)}

    first = _emit(repo, settings_home, params)
    state = Path(record_homes.home_dir(str(repo), "warp")) / first["run_id"]
    assert not state.exists()

    second = _emit(repo, settings_home, params)
    assert second["run_id"] == first["run_id"]
