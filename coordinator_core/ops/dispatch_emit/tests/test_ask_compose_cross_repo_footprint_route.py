"""Ask compose: a green foreign-footprint re-verify routes to a cross-repo-memo draft; a red or zero owner run halts; no owner run keeps test_infra_failure."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc
from coordinator_core.ops.dispatch_emit.ask_stage import memo_draft_brief_text
from coordinator_core.ops.dispatch_emit.foreign_footprint import CROSS_REPO_ROUTED
from coordinator_core.ops.dispatch_emit.landing_targeted_tests import ZERO_RUN_FOREIGN_FOOTPRINT
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.win_portability import no_console_creationflags

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"

_GREEN = {
    "owner_repo": "coordinator-content-repo", "owner_root": "OWNER", "tests_run": 86, "status": "green",
    "argv": ["python", "-m", "pytest", "t.py"], "failures": [],
}


def _verdict(owner_run: dict | None, cause: str = ZERO_RUN_FOREIGN_FOOTPRINT) -> dict:
    v = {"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": cause, "foreign_paths": ["a/b.py", "a/test_b.py"]}
    if owner_run is not None:
        v["owner_run"] = owner_run
    return v


def _run_halt(reverify: dict) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    program = (
        f"let _halted = null; const _runId = 'r'; const _sizingRel = null; let _crossRepoRoute = null; "
        f"let _reviewReverify = {json.dumps(reverify)};\n"
        + ask_compose._review_test_infra_halt_js(None)
        + "\nconsole.log(JSON.stringify({ halted: _halted, route: _crossRepoRoute, reverify: _reviewReverify }));\n"
    )
    out = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, timeout=30, check=True, **no_console_creationflags()
    )
    return json.loads(out.stdout.strip())


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_green_owner_run_routes_and_does_not_halt() -> None:
    got = _run_halt(_verdict(_GREEN))
    assert got["halted"] is None
    route = got["route"]
    assert route["outcome"] == CROSS_REPO_ROUTED == "cross_repo_routed"
    assert route["owner_repo"] == "coordinator-content-repo"
    assert route["tests_run"] == 86
    assert route["argv"] == _GREEN["argv"]
    assert route["paths"] == ["a/b.py", "a/test_b.py"]
    assert got["reverify"]["outcome"] == CROSS_REPO_ROUTED


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    "owner_run",
    (
        {**_GREEN, "status": "red", "failures": ["t.py::test_x"]},
        {**_GREEN, "tests_run": 0},
        {**_GREEN, "status": "red", "tests_run": 0},
    ),
)
def test_red_or_zero_owner_run_halts_owner_red_and_never_routes(owner_run: dict) -> None:
    got = _run_halt(_verdict(owner_run))
    assert got["route"] is None
    halted = got["halted"]
    assert halted["halted"] == "cross_repo_owner_red"
    assert halted["next_action"]["kind"] == ask_compose.OWNER_ROUTE_KIND
    assert halted["next_action"]["kind"] != "refire"
    assert "coordinator-content-repo" in halted["detail"]


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    "reverify",
    (_verdict(None), _verdict(None, cause="zero-collected"), _verdict(_GREEN, cause="zero-collected")),
)
def test_empty_selection_without_a_foreign_owner_run_still_halts_test_infra_failure(reverify: dict) -> None:
    got = _run_halt(reverify)
    assert got["route"] is None
    assert got["halted"]["halted"] == "test_infra_failure"


def test_owner_red_is_a_decision_halt_with_an_irreversible_reason() -> None:
    assert hrc.HALT_REMEDY[ask_compose.HALT_CROSS_REPO_OWNER_RED] == (hrc.DECISION, None)
    assert hrc.is_irreversible(ask_compose.HALT_CROSS_REPO_OWNER_RED)


def _compose() -> str:
    return ask_compose.compose_ask_script(
        repo_root="REPO", prompt="add a thing", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=lambda text: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", **REVIEW_KW,
    )


def test_composed_script_dispatches_the_memo_draft_leg_after_each_infra_halt_call() -> None:
    script = _compose()
    assert "let _crossRepoRoute = null;" in script
    assert script.count("await _routeCrossRepo();") == 2
    assert script.index("_reviewInfraHalts();\n  await _routeCrossRepo();") > script.index("const _routeCrossRepo")
    assert f"label: {json.dumps(ask_compose.CROSS_REPO_ROUTE_LABEL)}" in script or ask_compose.CROSS_REPO_ROUTE_LABEL in script
    assert "cross-repo-memo draft" in script
    assert "Never run `cross-repo-memo send`" in script or "cross-repo-memo send" in script
    assert "'-em'" in script


def test_brief_helper_never_sends_and_names_the_draft_command() -> None:
    text = memo_draft_brief_text(
        subject="memo-send row R1", slug="s1", to="coordinator-content-repo-em", kind="ask", title="a title",
        draft_rel="outbox/s1.md", body="body text",
    )
    assert "cross-repo-memo draft s1 --to coordinator-content-repo-em --kind ask --title 'a title'" in text
    assert "Never run `cross-repo-memo send`" in text
    assert text.startswith("Stage the outbox draft for memo-send row R1.")
    assert text.endswith("Row body:\n\nbody text\n")
