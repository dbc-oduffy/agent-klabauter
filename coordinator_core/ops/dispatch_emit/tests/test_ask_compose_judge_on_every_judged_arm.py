"""The roster's exit-criterion judge rides inside the one warp-ask Verify agent on every arm."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs
from coordinator_core.ops.dispatch_emit.run_truth_contract import ARM_ROADMAP, ARMS
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _JUDGE_KW, _compose
from coordinator_core.ops.review_mint.roster import EMIT_ROUTE_PLAN
from coordinator_core.win_portability import no_console_creationflags


#: The roadmap arm composes no Verify leg (it halts at a roadmap), so it rosters no judge.
VERIFY_ARMS = tuple(a for a in ARMS if a != ARM_ROADMAP)


def _real_roster_kw() -> dict:
    fragment, schemas = _load_review_inputs(EMIT_ROUTE_PLAN)
    return {"review_roster_fragment": fragment, "review_stage_schemas": schemas}


def _verify_leg(script: str) -> str:
    assert script.count("label: 'verify'") == 1
    return script[script.index("label: 'verify'") :]


def _assert_judge_in_verify(script: str) -> None:
    _verify_leg(script)
    assert "(3) VERDICT." in script
    assert "`judge`" in script
    assert "_falsifierResult = (_verify && _verify.judge) ? " in script
    assert "unjudged: verify leg returned no verdict" in script
    assert "_reconcileJudged();" in script


@pytest.mark.parametrize("arm", VERIFY_ARMS)
def test_a_judge_rostered_run_judges_inside_the_verify_agent_on_every_arm(monkeypatch, arm):
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    script = _compose(prompt=None, sizing_rel="state/sizings/x.yaml", xs_minimal=False, **_JUDGE_KW)
    _assert_judge_in_verify(script)
    assert "agentType: 'coordinator:criterion-judge'" not in script


@pytest.mark.parametrize("arm", VERIFY_ARMS)
def test_the_unjudged_side_stays_unjudged_on_every_arm(monkeypatch, arm):
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    script = _compose(prompt=None, sizing_rel="state/sizings/x.yaml")
    assert "_falsifierResult" not in script
    assert "_reconcileJudged();" not in script


@pytest.mark.parametrize("arm", VERIFY_ARMS)
def test_the_shipped_roster_judge_rides_the_verify_agent_on_every_arm(monkeypatch, arm):
    try:
        kw = _real_roster_kw()
    except Exception as exc:  # DoE roster not installed on this box
        pytest.skip(f"shipped roster unloadable: {exc}")
    judge_stages = [s for s in kw["review_roster_fragment"]["execute_review"]["stages"] if s.get("kind") == "judge"]
    assert len(judge_stages) == 1 and judge_stages[0]["agents"], "shipped roster declares no judge"
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    script = _compose(prompt=None, sizing_rel="state/sizings/x.yaml", xs_minimal=False, **kw)
    _assert_judge_in_verify(script)


_PM_WORDS = "pfft, I outrank the APM.  we publish."


def _register_with_pm_verbatim(monkeypatch):
    register = {
        "rows": [
            {"id": "R1", "anchor": "pm_verbatims", "source_text": _PM_WORDS},
            {"id": "R2", "anchor": "plan-row:C1", "source_text": "a lever the plan wrote"},
        ]
    }
    monkeypatch.setattr(ask_compose, "load_sizing_effective", lambda *_: {"requirement_register": register})


@pytest.mark.parametrize("arm", VERIFY_ARMS)
@pytest.mark.parametrize("prior_run_ids", [(), ("halted-predecessor",)], ids=["fresh", "refire"])
def test_every_judge_dispatch_carries_the_recorded_pm_verbatim_not_the_lever_text(monkeypatch, arm, prior_run_ids):
    _register_with_pm_verbatim(monkeypatch)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    script = _compose(prompt=None, sizing_rel="state/sizings/x.yaml", prior_run_ids=prior_run_ids, xs_minimal=False, **_JUDGE_KW)
    verify = _verify_leg(script)
    assert f"PM verbatim (R1):\\n{_PM_WORDS}" in script
    assert "a lever the plan wrote" not in verify
    assert "pm-intent.md" in script and "relayed-ask.md" in script and "requirements.md" in script


def test_the_judge_carries_no_pm_verbatim_block_when_the_sizing_holds_none(monkeypatch):
    monkeypatch.setattr(ask_compose, "load_sizing_effective", lambda *_: {"requirement_register": {"rows": []}})
    script = _compose(prompt=None, sizing_rel="state/sizings/x.yaml", **_JUDGE_KW)
    assert "PM verbatim (" not in script


def _fold(falsifier: dict, test_result: dict) -> dict:
    """Run the composed verdict fold in node: the verdict that reaches `_criterionOpen`."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    source = (
        f"let _falsifierResult = {json.dumps(falsifier)};\n"
        f"let _testResult = {json.dumps(test_result)};\n"
        + ask_compose._criterion_latest_test_reconcile_js()
        + "\nconst _criterionOpen = !!(_falsifierResult && _falsifierResult.status === 'not_met');\n"
        "console.log(JSON.stringify({ falsifier: _falsifierResult, criterionOpen: _criterionOpen }));\n"
    )
    proc = subprocess.run(
        [node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_a_staged_new_run_file_is_overlaid_so_review_never_halts_on_tests_green_on_disk(monkeypatch, tmp_path):
    """A staged-new run test is overlaid onto the clean tree; a path HEAD holds is never overlaid."""
    from coordinator_core.git import git_state
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    for rel in ("t/test_new.py", "t/test_held.py"):
        (tmp_path / rel).parent.mkdir(exist_ok=True)
        (tmp_path / rel).write_text("")
    monkeypatch.setattr(cov, "_own_write_set", lambda *_: frozenset({"t/test_new.py", "t/test_held.py"}))
    monkeypatch.setattr(cov, "_printed_writes", lambda *_: [])
    monkeypatch.setattr(cov, "_ls_tree", lambda *_: [])
    monkeypatch.setattr(git_state, "head_blobs", lambda _r, paths: {p: (0o100644, "x") for p in paths if p == "t/test_held.py"})
    assert cov.own_untracked_writes(tmp_path, "run", "sha") == ["t/test_new.py"]


_GREEN = {"status": "pass"}
_MET = {"status": "met", "reason": "all clauses observed"}
_NODE_ID = "coordinator_core/tests/test_x.py::test_probe"


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("red", ["SCOPE_SMALLER_THAN_REQUIREMENT", "REQUIREMENT_SCOPE_UNDECLARED"])
def test_a_met_over_a_red_coverage_leaves_the_criterion_open_for_refire_or_halt(red):
    out = _fold({**_MET, "coverage": {"verdict": red, "missed_sites": ["a/b.py"]}}, _GREEN)
    assert out["falsifier"]["status"] == "not_met" and out["criterionOpen"] is True
    assert red in out["falsifier"]["reason"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_met_over_an_uncheckable_coverage_stands():
    out = _fold({**_MET, "coverage": {"verdict": "UNCHECKABLE"}}, _GREEN)
    assert out["falsifier"]["status"] == "met" and out["criterionOpen"] is False


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_met_over_a_covered_instrument_still_closes():
    out = _fold({**_MET, "coverage": {"verdict": "COVERED"}}, _GREEN)
    assert out["falsifier"]["status"] == "met" and out["criterionOpen"] is False
    assert _fold(_MET, _GREEN)["criterionOpen"] is False


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    "falsifier",
    [
        {"status": "not_met", "failing": [_NODE_ID], "reason": "SCOPE_SMALLER_THAN_REQUIREMENT: misses a/b.py"},
        {"status": "not_met", "failing": [_NODE_ID], "reason": "x", "coverage": {"verdict": "UNCHECKABLE"}},
    ],
    ids=["reason-names-it", "coverage-names-it"],
)
def test_an_uncovered_not_met_is_never_reconciled_to_met_by_a_later_green_test(falsifier):
    out = _fold(falsifier, _GREEN)
    assert out["falsifier"]["status"] == "not_met" and out["criterionOpen"] is True


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_an_ordinary_not_met_with_failing_tests_is_still_reconciled_by_a_later_green_test():
    out = _fold({"status": "not_met", "failing": [_NODE_ID], "reason": "76 scoped tests still fail"}, _GREEN)
    assert out["falsifier"]["status"] == "met" and out["criterionOpen"] is False
