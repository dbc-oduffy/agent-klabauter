"""The emitted script of example-game-repo's 83277f sized ask is itself shrunk under the runner cap with headroom.

The fixtures are copies of example-game-repo's 83277f sizing (5 KB) and the run's requirements ledger (6 KB), laid out as a repo
under tmp_path and composed with the production review roster and hoisting. The cap is lifted, so the byte count is what
the composer emits, with no refusal or externalisation counted toward the pin; 538120 bytes was refused at the report.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit, prompt_fragments
from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs
from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import (
    _LITERAL_TEXT_HEADROOM_BYTES,
    _PLUGIN_ROOT,
)
from coordinator_core.ops.review_mint.roster import EMIT_ROUTE_PLAN

_RUNNER_CAP = 524288
_LIMIT = _RUNNER_CAP - _LITERAL_TEXT_HEADROOM_BYTES
_FIXTURES = Path(__file__).parent / "fixtures"
_SIZING_REL = "state/sizings/2026-12/2026-12-02-hair-render-set-measure-r6-83277f.yaml"
_RUN_ID = "warp-2026-12-02-hair-render-set-measure-r6-83277f-20261202T020806-7ccc21"


@pytest.fixture
def _production_inputs(monkeypatch):
    assert _PLUGIN_ROOT, "plugin root did not resolve; plan-blitz.mjs is unreachable, so no size pin can run"
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)


def _lay_out_repo(root: Path) -> None:
    (root / _SIZING_REL).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(_FIXTURES / "sized_83277f_sizing.yaml", root / _SIZING_REL)
    run_dir = root / "state/warp" / _RUN_ID
    run_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(_FIXTURES / "sized_83277f_requirements.md", run_dir / "requirements.md")


def _compose(root: Path, **extra) -> str:
    fragment, schemas = _load_review_inputs(EMIT_ROUTE_PLAN)
    return ask_compose.compose_ask_script(
        repo_root=root.as_posix(), prompt=None, sizing_rel=_SIZING_REL, run_id=_RUN_ID, session_id="probe",
        script_path=f"scratch/warp/{_RUN_ID}.workflow.mjs", review_roster_fragment=fragment,
        review_stage_schemas=schemas, staged_out={}, in_run_commit=True, ask_source="pm", **extra,
    )


def _size(script: str) -> int:
    return len(script.encode("utf-8"))


def test_the_fixtures_are_example_game_repos_83277f_inputs():
    assert (_FIXTURES / "sized_83277f_sizing.yaml").stat().st_size <= 8192
    assert 4096 <= (_FIXTURES / "sized_83277f_requirements.md").stat().st_size <= 16384


def test_the_83277f_sized_ask_is_emitted_under_the_cap_with_headroom(tmp_path, _production_inputs):
    _lay_out_repo(tmp_path)
    size = _size(_compose(tmp_path))
    assert size <= _LIMIT, f"83277f sized ask script is {size} bytes; limit {_LIMIT} (runner cap {_RUNNER_CAP})"


def test_the_83277f_resume_paused_recompose_is_emitted_under_the_cap_with_headroom(tmp_path, _production_inputs):
    _lay_out_repo(tmp_path)
    size = _size(_compose(tmp_path, agent_type_host="coordinator", run_base_sha="a" * 40, restore_evicted_run=True))
    assert size <= _LIMIT, f"83277f resume_paused script is {size} bytes; limit {_LIMIT} (runner cap {_RUNNER_CAP})"


def test_the_refusal_still_fires_over_the_real_cap(tmp_path, _production_inputs, monkeypatch):
    _lay_out_repo(tmp_path)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 1000)
    with pytest.raises(ask_compose.AskComposeRefused):
        _compose(tmp_path)
