"""The composed verify script tells an acceptance infra failure from a red test, carries the tail, and names the requirement text."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_COMMAND = "python -m pytest pkg/tests/test_x.py -q"
_ROW = {
    "row_id": "C2",
    "register_rows": ["R1"],
    "argv": ["python", "-m", "pytest", "pkg/tests/test_x.py", "-q"],
    "command": _COMMAND,
}
_SOURCE_TEXT = "Acceptance results carry a tail and a stage"
_SIZING = {"requirement_register": {"rows": [{"id": "R1", "source_text": _SOURCE_TEXT + "\nsecond line"}]}}
_EXPORT_TAIL = "clean export infra [export]: clean export failed: boom"
_LAUNCH_TAIL = "clean export infra [launch]: clean export test command did not start: nope"


def _compose() -> str:
    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(ask_compose, "_known_arm", lambda *_: "xs")
        mp.setattr(ask_compose, "_acceptance_rows", lambda *_: [_ROW])
        mp.setattr(ask_compose, "load_sizing_effective", lambda *_a, **_k: _SIZING)
        return compose_ask_script(
            repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
            wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs",
            **REVIEW_KW,
        )
    finally:
        mp.undo()


def _line(script: str, pattern: str) -> str:
    match = re.search(pattern, script)
    assert match, f"the composed script lacks {pattern}"
    return match.group(0)


def _run(report: str, *, test_passed: bool = False) -> dict:
    """Drive the composed acceptance decls, demotion line and test-infra coerce with the leg stubbed to `report`."""
    script = _compose()
    node = shutil.which("node")
    assert node is not None, "node is required: the classification is JS and a skip would pass the falsifier"
    demotion = _line(script, r"    if \(_ledger && Array\.isArray\(_ledger\.items\)\) _ledger\.items = _demoteRed\(.*?;\n")
    req_text = _line(script, r"  const _reqText = \{.*?\};\n")
    test_result = (
        "{ status: 'pass', sidecar_path: 'a.md', tests_run: 5, failing_ids: [] }" if test_passed else "null"
    )
    harness = (
        "const _runId = 'run-1'; const _USAGE_LIMIT_RE = /nomatch/; const log = () => {};\n"
        "const _testReuse = async () => null;\n"
        f"const _manifest = {{ test_targets: ['pkg/tests/test_x.py'] }}; const _testResult = {test_result}; let _halted = null;\n"
        f"const _stubLeg = async () => ({report});\n"
        "let _ledger = { items: [{ id: 'R1', status: 'met' }] };\n"
        f"{req_text}"
        f"{ask_compose.UNMET_ROWS_DETAIL_JS}\n"
        f"{ask_compose._acceptance_decls_js([_ROW], '_stubLeg()')}\n"
        "(async () => {\n"
        "  await _runAcceptance();\n"
        f"{demotion}"
        f"{ask_compose.TEST_INFRA_COERCE_JS.replace('REFIRE_EXPR', repr('refire'))}\n"
        "  process.stdout.write(JSON.stringify({ item: _ledger.items[0], halted: _halted, "
        "line: _unmetRowsDetail(['R1'], () => '') }));\n"
        "})();\n"
    )
    out = subprocess.run(
        [node, "-"], input=harness, capture_output=True, text=True, timeout=20, check=True, **no_console_creationflags()
    )
    return json.loads(out.stdout)


@pytest.mark.parametrize("stage,tail", [("export", _EXPORT_TAIL), ("launch", _LAUNCH_TAIL)])
def test_a_typed_export_or_launch_failure_keeps_the_row_met_as_test_infra_with_its_tail(stage: str, tail: str) -> None:
    got = _run(f"{{ results: [{{ row_id: 'C2', exit: 2, tail: {json.dumps(tail)} }}] }}", test_passed=True)
    assert got["item"]["status"] == "met"
    assert got["item"]["test_infra"] is True
    detail = got["item"]["test_infra_detail"][0]
    assert f"acceptance {stage} infra exit 2" in detail and tail in detail
    assert got["halted"] is None


def test_a_stage_infra_row_with_no_covering_passing_test_leg_halts_naming_its_tail() -> None:
    got = _run(f"{{ results: [{{ row_id: 'C2', exit: 2, tail: {json.dumps(_EXPORT_TAIL)} }}] }}")
    assert got["halted"]["halted"] == ask_compose.TEST_INFRA_CAUSE
    assert _EXPORT_TAIL in got["halted"]["detail"]
    assert "exited 120" not in got["halted"]["detail"]


@pytest.mark.parametrize(
    "report",
    [
        "{ results: [{ row_id: 'C2', exit: 1, tail: '1 failed' }] }",
        "{ results: [{ row_id: 'C2', exit: 1, stage: 'export', tail: '1 failed' }] }",
        f"{{ results: [{{ row_id: 'C2', exit: 2, tail: 'usage error' }}] }}",
        f"{{ results: [{{ row_id: 'C2', exit: 1, tail: {json.dumps(_EXPORT_TAIL)} }}] }}",
    ],
)
def test_a_test_failure_or_a_model_set_stage_still_demotes_with_its_tail(report: str) -> None:
    got = _run(report, test_passed=True)
    assert got["item"]["status"] == "not_met"
    assert "test_infra" not in got["item"]
    assert got["item"]["remaining"][0].startswith("acceptance exit ")
    assert re.search(r" -- (1 failed|usage error|clean export infra)", got["item"]["remaining"][0])


def test_a_missing_exit_stays_red_unreported() -> None:
    got = _run("{ results: [{ row_id: 'C2', tail: 'killed' }] }", test_passed=True)
    assert got["item"]["status"] == "not_met"
    assert got["item"]["remaining"][0].startswith("acceptance exit unreported: ")


def test_the_halt_line_names_the_register_text_when_the_verify_item_omits_it() -> None:
    got = _run("{ results: [{ row_id: 'C2', exit: 1, tail: '1 failed' }] }")
    assert _SOURCE_TEXT in got["line"]
    assert "second line" not in got["line"]
    assert "requirement text not in the verify item" not in got["line"]


def test_the_acceptance_schema_admits_a_tail_and_no_stage() -> None:
    props = ask_compose._ACCEPT_SCHEMA["properties"]["results"]["items"]["properties"]
    assert "tail" in props and "stage" not in props


def test_req_text_by_row_caps_the_first_line_and_is_empty_when_unreadable(monkeypatch) -> None:
    long_text = "x" * 500 + "\nsecond"
    monkeypatch.setattr(
        ask_compose, "load_sizing_effective", lambda *_a, **_k: {"requirement_register": {"rows": [{"id": "R1", "source_text": long_text}]}}
    )
    assert ask_compose._req_text_by_row("REPO", "s.yaml") == {"R1": "x" * ask_compose._REQ_TEXT_CHARS}
    assert ask_compose._req_text_by_row("REPO", None) == {}
    monkeypatch.setattr(ask_compose, "load_sizing_effective", lambda *_a, **_k: (_ for _ in ()).throw(OSError("gone")))
    assert ask_compose._req_text_by_row("REPO", "s.yaml") == {}
