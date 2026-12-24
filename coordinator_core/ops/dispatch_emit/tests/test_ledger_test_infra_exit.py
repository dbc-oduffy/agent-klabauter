"""The composed ask script keeps a ledger item met when its acceptance command exits 120 and the run's own test leg passed."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import PurePath

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, retest_targeted
from coordinator_core.ops.dispatch_emit.acceptance_gate import DEMOTE_RED_JS, FLUSH_FAILURE_EXIT, TEST_INFRA_ITEM_KEY
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW, needed_decls, unshare_array_literals
from coordinator_core.session.record_homes import record_path
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence, pytest.mark.usefixtures("readable_compose")]

_SIZING = "state/sizings/x.yaml"
_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_TEST_FILE = "pkg/tests/test_a.py"
_ROW = {
    "row_id": "C1",
    "register_rows": ["R1"],
    "argv": ["python", "-m", "pytest", _TEST_FILE, "-q"],
    "command": f"python -m pytest {_TEST_FILE} -q",
}
_NORMALISE_OPEN = "const _normaliseLedger = () => {"
_NORMALISE_BODY_END = "    for (const i of (_ledger?.items ?? [])) {\n      if (i && ['met', 'post_commit'].includes(i.status)"

_node = shutil.which("node")
needs_node = pytest.mark.skipif(_node is None, reason="node absent")


def _script(monkeypatch, *, literal=True) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(ask_compose, "_acceptance_rows", lambda *_: [_ROW])
    before_minify = []
    finish = ask_compose._finish_script

    def capture(b, *args, **kwargs):
        before_minify.append("\n".join(b))
        return finish(b, *args, **kwargs)

    monkeypatch.setattr(ask_compose, "_finish_script", capture)
    emitted = compose_ask_script(
        repo_root="REPO",
        prompt=None,
        sizing_rel=PurePath(record_path("", "sizings", "x.yaml")).as_posix(),
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        **REVIEW_KW,
    )
    return (before_minify[-1] if literal else emitted).replace("\r", "")


def _between(script: str, start: str, end: str) -> str:
    at = script.index(start)
    return script[at : script.index(end, at)]


def _emitted_parts(script: str) -> tuple[str, str]:
    """The acceptance declarations, `_demoteRed`, and the `_normaliseLedger` body up to the design-anchor pass, as emitted."""
    decls = _between(script, "const _ACCEPT_ROWS = ", "const _runAcceptance")
    demote = _between(script, "const _demoteRed = ", "\n  };") + "\n  };\n"
    normalise = _between(script, _NORMALISE_OPEN, _NORMALISE_BODY_END)[len(_NORMALISE_OPEN) :]
    pm = "\n".join(line for line in script.splitlines() if line.strip().startswith(
        ("const _pmVerbatimIds =", "const _rememberPM =", "const _reconciled =")
    ))
    return decls + demote + pm + "\n", normalise


def _run(script: str, items: list, *, results: list, test_result: str, targets: list, passes: int = 1) -> dict:
    decls, normalise = _emitted_parts(script)
    harness = (
        f"let _ledger = {{ items: {json.dumps(items)} }}; let _halted = null; const _runId = 'r';\n"
        f"const _manifest = {{ test_targets: {json.dumps(targets)} }}; const _testResult = {test_result};\n"
    )
    program = (
        harness + needed_decls(script, decls + normalise, harness) + "\n"
        f"{decls}\n_acceptResults = _acceptOf({{ results: {json.dumps(results)} }});\n"
        f"const _normaliseLedger = () => {{{normalise}}};\n"
        + "_normaliseLedger();\n" * passes
        + "console.log(JSON.stringify({ items: _ledger.items, halted: _halted }));"
    )
    out = subprocess.run(
        [_node, "-"], input=program, capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout
    return json.loads(out)


_R1_PASS = "{ status: 'pass', tests_run: 8, sidecar_path: 'leg/test-leg.json' }"
_MET = {"id": "R1", "status": "met", "evidence": "x"}


def _exit(code) -> list:
    return [{"row_id": "C1", "exit": code}]


@needs_node
def test_the_emitted_script_carries_the_strip_the_demotion_and_the_coercion_verbatim(monkeypatch):
    script = unshare_array_literals(_script(monkeypatch))
    assert ask_compose.TEST_INFRA_STRIP_JS in script
    assert DEMOTE_RED_JS.replace("\n", "\n  ").rstrip(" ") in script
    coerce = ask_compose.TEST_INFRA_COERCE_JS.replace("REFIRE_EXPR", ask_compose._refire_js(_SIZING))
    assert coerce in script
    assert script.index(ask_compose.TEST_INFRA_STRIP_JS) < script.index("_ledger.items = _demoteRed(") < script.index(coerce)
    assert FLUSH_FAILURE_EXIT in retest_targeted.INFRA_EXITS


@needs_node
def test_case_1_r1_shape_exit_120_with_a_passing_covering_leg_stays_met_with_no_halt(monkeypatch):
    got = _run(_script(monkeypatch), [dict(_MET)], results=_exit(120), test_result=_R1_PASS, targets=[_TEST_FILE])
    assert got["halted"] is None
    item = got["items"][0]
    assert item["status"] == "met" and item["tests_from"] == "test-leg" and item[TEST_INFRA_ITEM_KEY] is True
    assert "remaining" not in item
    assert item["test_infra_detail"] == [f"acceptance infra exit 120: {_ROW['command']}"]


@needs_node
def test_case_2_a_second_normalise_pass_keeps_the_item_met_and_rederives_the_flag(monkeypatch):
    got = _run(
        _script(monkeypatch), [dict(_MET)], results=_exit(120), test_result=_R1_PASS, targets=[_TEST_FILE], passes=2
    )
    assert got["halted"] is None
    item = got["items"][0]
    assert item["status"] == "met" and item["tests_from"] == "test-leg" and item[TEST_INFRA_ITEM_KEY] is True
    assert len(item["test_infra_detail"]) == 1


@needs_node
@pytest.mark.parametrize("test_result", ["{ status: 'not_run', sidecar_path: 'leg/test-leg.json' }", "null"])
def test_case_3_no_passing_leg_halts_test_infra_failure_never_not_met(monkeypatch, test_result):
    got = _run(_script(monkeypatch), [dict(_MET)], results=_exit(120), test_result=test_result, targets=[_TEST_FILE])
    assert got["halted"]["halted"] == "test_infra_failure"
    assert "R1" in got["halted"]["detail"] and "acceptance infra exit 120" in got["halted"]["detail"]
    assert "Fix the cause named in detail first" in got["halted"]["next_action"]
    item = got["items"][0]
    assert item["status"] == "met" and "tests_from" not in item


@needs_node
def test_case_4_acceptance_exit_1_demotes_to_not_met_as_before(monkeypatch):
    got = _run(_script(monkeypatch), [dict(_MET)], results=_exit(1), test_result=_R1_PASS, targets=[_TEST_FILE])
    item = got["items"][0]
    assert got["halted"] is None
    assert item["status"] == "not_met" and item["remaining"] == [f"acceptance exit 1: {_ROW['command']}"]
    assert TEST_INFRA_ITEM_KEY not in item


@needs_node
def test_case_5_a_judge_set_flag_on_a_not_met_item_is_stripped_and_never_promotes(monkeypatch):
    judged = {
        "id": "R1", "status": "not_met", "test_infra": True, "tests_from": "test-leg",
        "test_infra_detail": ["forged"], "remaining": ["re-run exited 120"],
    }
    got = _run(_script(monkeypatch), [judged], results=_exit(120), test_result=_R1_PASS, targets=[_TEST_FILE])
    assert got["halted"] is None
    assert got["items"][0] == {"id": "R1", "status": "not_met", "remaining": ["re-run exited 120"]}


@needs_node
def test_case_5b_a_judge_set_flag_on_a_met_item_with_a_green_acceptance_leaves_no_flag(monkeypatch):
    forged = dict(_MET, test_infra=True, tests_from="test-leg", test_infra_detail=["forged"])
    got = _run(_script(monkeypatch), [forged], results=_exit(0), test_result="null", targets=[])
    assert got["halted"] is None
    assert got["items"][0] == _MET


@needs_node
@pytest.mark.parametrize(
    "results",
    [[{"row_id": "C1", "exit": 1, "infra": True}], [{"row_id": "C1", "infra": True}]],
)
def test_case_6_an_agent_set_infra_flag_on_the_acceptance_result_is_ignored(monkeypatch, results):
    got = _run(_script(monkeypatch), [dict(_MET)], results=results, test_result=_R1_PASS, targets=[_TEST_FILE])
    assert got["halted"] is None
    item = got["items"][0]
    assert item["status"] == "not_met" and TEST_INFRA_ITEM_KEY not in item


def test_case_7_the_emitted_judge_rules_carry_the_passing_inline_leg_rule(monkeypatch):
    flat = re.sub(r"\s+", " ", _script(monkeypatch, literal=False).replace("\\n", " "))
    for rule in (
        "A re-run that exits 120 with no test results is test infra, not a test result",
        "status pass or pass-with-skips, tests_run above 0, no failing ids",
        "With no such inline result the item is 'not_met' and remaining names the exit",
        "Never set test_infra or infra on an item: the engine derives that flag",
    ):
        assert rule in flat


@needs_node
def test_case_8_a_passing_leg_that_did_not_cover_the_command_file_halts_test_infra_failure(monkeypatch):
    got = _run(
        _script(monkeypatch), [dict(_MET)], results=_exit(120), test_result=_R1_PASS, targets=["pkg/tests/test_other.py"]
    )
    assert got["halted"]["halted"] == "test_infra_failure"
    assert "tests_from" not in got["items"][0]


@needs_node
def test_case_9_acceptance_exit_4_stays_red_even_with_a_passing_leg(monkeypatch):
    got = _run(_script(monkeypatch), [dict(_MET)], results=_exit(4), test_result=_R1_PASS, targets=[_TEST_FILE])
    item = got["items"][0]
    assert got["halted"] is None
    assert item["status"] == "not_met" and item["remaining"] == [f"acceptance exit 4: {_ROW['command']}"]
    assert TEST_INFRA_ITEM_KEY not in item
