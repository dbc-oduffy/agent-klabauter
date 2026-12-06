"""A sized engine-ask and its resume_paused recompose of example-game-repo's 5859da sizing stay 32 KiB under the Workflow runner's cap.

The fixtures are copies of example-game-repo's 4 KB sizing and the 10 KB requirements ledger of its f0982e run, laid out as a
repo under tmp_path; the review roster is the production one (`_load_review_inputs`).
"""

from __future__ import annotations

import re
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
_SIZING_REL = "state/sizings/2026-12/2026-12-02-close-loop-one-engineering-levers-5859da.yaml"
_RUN_ID = "warp-2026-12-02-close-loop-one-engineering-levers-5859da-20261202T031009-f0982e"
_PRIOR_RUN_ID = "warp-2026-12-02-close-loop-one-engineering-levers-5859da-20261202T004203-d1cd11"
_NOTE_HEAD = re.compile(r"^(\S+) (N\d+) at (\S+):\n\n> (.*)$", re.M)


@pytest.fixture
def _production_inputs(monkeypatch):
    """Production hoisting and plugin root, with the cap lifted so compose returns a measurable script."""
    assert _PLUGIN_ROOT, "plugin root did not resolve; plan-blitz.mjs is unreachable, so no size pin can run"
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)


def _lay_out_repo(root: Path) -> None:
    (root / _SIZING_REL).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(_FIXTURES / "sized_5859da_sizing.yaml", root / _SIZING_REL)
    run_dir = root / "state/warp" / _RUN_ID
    run_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(_FIXTURES / "sized_5859da_requirements.md", run_dir / "requirements.md")


def _ledger_notes() -> list[dict]:
    """The ledger's revise notes as `carried_notes` rows, the way a resubmit carries them."""
    text = (_FIXTURES / "sized_5859da_requirements.md").read_text(encoding="utf-8")
    return [
        {"id": nid, "note": body, "at": at, "run": run, "retracted": None}
        for run, nid, at, body in _NOTE_HEAD.findall(text)
    ]


def _compose(root: Path, **extra) -> str:
    fragment, schemas = _load_review_inputs(EMIT_ROUTE_PLAN)
    return ask_compose.compose_ask_script(
        repo_root=root.as_posix(), prompt=None, sizing_rel=_SIZING_REL, run_id=_RUN_ID, session_id="probe",
        script_path=f"scratch/warp/{_RUN_ID}.workflow.mjs", review_roster_fragment=fragment,
        review_stage_schemas=schemas, staged_out={}, in_run_commit=True, ask_source="pm", **extra,
    )


def _size(script: str) -> int:
    return len(script.encode("utf-8"))


def test_the_fixtures_are_example_game_repos_small_inputs():
    assert (_FIXTURES / "sized_5859da_sizing.yaml").stat().st_size <= 4096
    assert 8192 <= (_FIXTURES / "sized_5859da_requirements.md").stat().st_size <= 16384
    assert len(_ledger_notes()) == 5


def test_a_sized_ask_with_its_carried_notes_composes_under_the_cap_with_headroom(tmp_path, _production_inputs):
    _lay_out_repo(tmp_path)
    size = _size(_compose(tmp_path, carried_notes=_ledger_notes()))
    assert size <= _LIMIT, f"sized ask script is {size} bytes; limit {_LIMIT} (runner cap {_RUNNER_CAP})"


def test_a_sized_resubmit_naming_a_prior_run_stays_under_the_cap_with_headroom(tmp_path, _production_inputs):
    _lay_out_repo(tmp_path)
    size = _size(_compose(tmp_path, carried_notes=_ledger_notes(), prior_run_ids=(_PRIOR_RUN_ID,)))
    assert size <= _LIMIT, f"sized resubmit script is {size} bytes; limit {_LIMIT} (runner cap {_RUNNER_CAP})"


def test_a_resume_paused_recompose_stays_under_the_cap_with_headroom(tmp_path, _production_inputs):
    _lay_out_repo(tmp_path)
    size = _size(_compose(tmp_path, agent_type_host="coordinator", run_base_sha="a" * 40, restore_evicted_run=True))
    assert size <= _LIMIT, f"resume_paused script is {size} bytes; limit {_LIMIT} (runner cap {_RUNNER_CAP})"


def test_the_refusal_still_fires_over_the_real_cap(tmp_path, _production_inputs, monkeypatch):
    _lay_out_repo(tmp_path)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 1000)
    with pytest.raises(ask_compose.AskComposeRefused):
        _compose(tmp_path, carried_notes=_ledger_notes())
