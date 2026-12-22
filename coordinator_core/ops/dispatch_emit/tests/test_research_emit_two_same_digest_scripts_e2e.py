"""A full `dispatch.emit` over two same-digest scripts, one scratch-used and one state-only, reuses neither and mints a fresh id."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_cli_research_route import _write_sizing
from coordinator_core.ops.dispatch_emit.tests.test_research_emit_never_reuses_state_launched_id_e2e import (
    SHAPES,
    _emit,
    _script_for,
    _sha,
    _tree_sha,
    repo,
    settings_home,
)
from coordinator_core.session import record_homes

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process]

__all__ = ["repo", "settings_home"]


def test_two_same_digest_scripts_one_scratch_used_one_state_only_are_both_skipped(repo, settings_home) -> None:
    sizing = _write_sizing(repo, "--research-class", "scouts", "--research-question", "What is X?")
    working = repo / "scratch" / "working"
    working.mkdir(parents=True)
    params = {"from_sizing": sizing, "target_root": str(repo), "scratch_dir": str(working)}

    first = _emit(repo, settings_home, params)
    scratch_used = first["run_id"]
    run_dir = repo / RUN_DIR_ROOT / scratch_used
    (run_dir / "outputs").mkdir(parents=True, exist_ok=True)
    (run_dir / "outputs" / "advisory.md").write_text("runtime output", encoding="utf-8")

    second = _emit(repo, settings_home, params)
    state_only = second["run_id"]
    assert state_only != scratch_used
    state = Path(record_homes.home_dir(str(repo), "warp")) / state_only
    state.mkdir(parents=True)
    for name, body in SHAPES["archived_011519"].items():
        (state / name).write_text(json.dumps(body), encoding="utf-8")
    shutil.rmtree(repo / RUN_DIR_ROOT / state_only, ignore_errors=True)
    assert not (repo / RUN_DIR_ROOT / state_only).exists()

    old = [_script_for(repo, first), _script_for(repo, second)]
    assert all(s.is_file() and c.is_file() for s, c in old)
    before = ([(_sha(s), _sha(c)) for s, c in old], _tree_sha(run_dir), _tree_sha(working), _tree_sha(state))

    third = _emit(repo, settings_home, params)
    assert third["run_id"] not in (scratch_used, state_only)
    new_script, new_sidecar = _script_for(repo, third)
    assert new_script.is_file() and new_sidecar.is_file() and new_script not in [s for s, _ in old]
    assert ([(_sha(s), _sha(c)) for s, c in old], _tree_sha(run_dir), _tree_sha(working), _tree_sha(state)) == before
