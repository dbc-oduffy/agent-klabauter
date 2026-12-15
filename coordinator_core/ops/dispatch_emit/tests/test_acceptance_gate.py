"""acceptance_gate: test-command row selection and red-acceptance demotion, Python and JS twin."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys

import pytest

from coordinator_core.ops.dispatch_emit import acceptance_gate as ag
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.clean_overlay_verify import EXPORT_INFRA_LINE
from coordinator_core.win_portability import no_console_creationflags

C1_ACCEPTANCE = (
    "python -m pytest coordinator_core/ops/dispatch_emit/tests/test_acceptance_gate.py "
    "coordinator_core/ops/dispatch_emit/tests/test_review_floor.py -q exits 0"
)


def test_plan_prose_acceptance_keeps_argv0_as_written_and_drops_exits_clause():
    rows = [{"id": "C1", "acceptance": C1_ACCEPTANCE, "register_rows": ["R1"]}]
    [(row_id, regs, argv)] = ag.acceptance_test_command_rows(rows)
    assert (row_id, regs) == ("C1", ["R1"])
    assert argv[:3] == ["python", "-m", "pytest"] and argv[0] != sys.executable
    assert argv[-1] == "-q" and "exits" not in argv and "0" not in argv


def test_backticked_pytest_command_is_selected():
    rows = [{"id": "C2", "acceptance": "`pytest tests/test_a.py -q` exits 0", "register_rows": ["R2"]}]
    assert ag.acceptance_test_command_rows(rows) == [("C2", ["R2"], ["pytest", "tests/test_a.py", "-q"])]


@pytest.mark.parametrize("acceptance, expected", [
    ("python -m pytest tests/test_a.py -q and the suite is green", ["python", "-m", "pytest", "tests/test_a.py", "-q"]),
    ("pytest tests/test_a.py tests/test_b.py passes with no failures", ["pytest", "tests/test_a.py", "tests/test_b.py"]),
    ("pytest -q -x then every case passes", ["pytest", "-q", "-x"]),
    ("python -m pytest tests/test_a.py -k foo -q (green) exits 0", ["python", "-m", "pytest", "tests/test_a.py", "-k", "foo", "-q"]),
    ("pytest tests/test_a.py::test_one --maxfail=1 and nothing else", ["pytest", "tests/test_a.py::test_one", "--maxfail=1"]),
    ("pytest a.py exits 0", ["pytest", "a.py"]),
    ("pytest coordinator_core -k foo and then green", ["pytest", "coordinator_core", "-k", "foo"]),
    ("pytest nosuchdir -q", ["pytest"]),
])
def test_trailing_prose_never_reaches_argv(acceptance, expected):
    [(_, _, argv)] = ag.acceptance_test_command_rows([{"id": "C1", "acceptance": acceptance}])
    assert argv == expected


def test_backticked_command_is_not_trimmed():
    rows = [{"id": "C2", "acceptance": "`pytest tests -k foo` green"}]
    assert ag.acceptance_test_command_rows(rows) == [("C2", [], ["pytest", "tests", "-k", "foo"])]


@pytest.mark.parametrize("acceptance", [
    "A run whose plan row names an acceptance test command is not marked met.",
    "python scripts/check.py exits 0",
    "`python -m ruff check .`",
    "",
    None,
    7,
])
def test_non_runner_and_prose_acceptance_is_skipped(acceptance):
    assert ag.acceptance_test_command_rows([{"id": "C9", "acceptance": acceptance, "register_rows": ["R1"]}]) == []


def test_row_without_register_rows_yields_empty_list():
    assert ag.acceptance_test_command_rows([{"id": "C3", "acceptance": "pytest a.py"}]) == [("C3", [], ["pytest", "a.py"])]


def _items():
    return [
        {"id": "R1", "status": "met"},
        {"id": "R2", "status": "met"},
        {"id": "R3", "status": "not_met", "remaining": ["x"]},
    ]


def _result(exit_code, regs=("R1",), command="pytest a.py"):
    r = {"row_id": "C1", "register_rows": list(regs), "command": command}
    if exit_code is not ...:
        r["exit"] = exit_code
    return r


CASES = [
    ("red", [_result(1)]),
    ("green", [_result(0)]),
    ("missing-exit", [_result(...)]),
    ("non-integer-exit", [_result("0")]),
    ("bool-exit", [_result(True)]),
    ("none-exit", [_result(None)]),
    ("other-row-red", [_result(2, regs=("R3",))]),
    ("two-rows-one-red", [_result(0, regs=("R1",)), _result(3, regs=("R2",), command="pytest b.py")]),
    ("no-results", []),
]


def test_red_result_demotes_met_row_with_exit_status_in_remaining():
    out = ag.demote_red(_items(), [_result(1)])
    assert out[0] == {"id": "R1", "status": "not_met", "remaining": ["acceptance exit 1: pytest a.py"]}
    assert out[1] == {"id": "R2", "status": "met"}


def test_green_result_leaves_met_row_met():
    assert ag.demote_red(_items(), [_result(0)]) == _items()


@pytest.mark.parametrize("bad", [..., None, "0", True, 0.5])
def test_missing_or_non_integer_exit_is_red(bad):
    out = ag.demote_red(_items(), [_result(bad)])
    assert out[0]["status"] == "not_met"
    assert out[0]["remaining"] == ['acceptance exit unreported: pytest a.py (EM: append evidence "acceptance-receipt: exit=<n> command=<command>")']


def test_non_met_rows_and_input_are_untouched():
    items = _items()
    out = ag.demote_red(items, [_result(2, regs=("R3",))])
    assert out == _items() and items == _items()


def _node_demote(items, results):
    node = shutil.which("node")
    assert node is not None, "node must be on PATH: the JS twin parity pin cannot skip"
    harness = (
        f"{ag.DEMOTE_RED_JS}\n"
        f"process.stdout.write(JSON.stringify(_demoteRed({json.dumps(items)}, {json.dumps(results)})));\n"
    )
    out = subprocess.run(
        [node, "-"], input=harness, capture_output=True, text=True, timeout=20, check=True, **no_console_creationflags()
    )
    return json.loads(out.stdout)


INFRA_CASES = [
    ("infra-120", [_result(120)]),
    ("infra-then-red", [_result(120), _result(1, command="pytest b.py")]),
    ("red-then-infra", [_result(1), _result(120, command="pytest b.py")]),
    ("two-infra", [_result(120), _result(120, command="pytest b.py")]),
    ("infra-other-row", [_result(120, regs=("R3",))]),
    ("exit-4", [_result(4)]),
    ("exit-1", [_result(1)]),
    ("unreported", [_result(...)]),
    ("string-120", [_result("120")]),
    ("agent-infra-flag", [{**_result(1), "infra": True}]),
    ("agent-infra-flag-no-exit", [{**_result(...), "infra": True}]),
]


def test_flush_failure_exit_is_a_retest_infra_exit():
    from coordinator_core.ops.dispatch_emit import retest_targeted

    assert ag.FLUSH_FAILURE_EXIT == 120
    assert ag.FLUSH_FAILURE_EXIT in retest_targeted.INFRA_EXITS
    assert ag.TEST_INFRA_ITEM_KEY == "test_infra"
    assert {"FLUSH_FAILURE_EXIT", "TEST_INFRA_ITEM_KEY"} <= set(ag.__all__)


def test_exit_120_keeps_met_and_marks_test_infra():
    out = ag.demote_red(_items(), [_result(120)])
    assert out[0] == {
        "id": "R1",
        "status": "met",
        "test_infra": True,
        "test_infra_detail": ["acceptance infra exit 120: pytest a.py"],
    }
    assert out[1] == {"id": "R2", "status": "met"}


def test_red_result_beats_infra_result_for_the_same_item():
    out = ag.demote_red(_items(), [_result(120), _result(1, command="pytest b.py")])
    assert out[0] == {"id": "R1", "status": "not_met", "remaining": ["acceptance exit 1: pytest b.py"]}


@pytest.mark.parametrize("code", [1, 4, ..., None, "120", True])
def test_non_120_exit_demotes_and_never_marks_infra(code):
    out = ag.demote_red(_items(), [_result(code)])
    assert out[0]["status"] == "not_met" and "test_infra" not in out[0]


def test_agent_set_infra_flag_never_qualifies():
    out = ag.demote_red(_items(), [{**_result(1), "infra": True}])
    assert out[0]["status"] == "not_met" and "test_infra" not in out[0]


def _tailed(exit_code, tail, **extra):
    return {**_result(exit_code), "tail": tail, **extra}


EXPORT_TAIL = f"{EXPORT_INFRA_LINE} [export]: clean export failed: x"
LAUNCH_TAIL = f"noise\r\n{EXPORT_INFRA_LINE} [launch]: clean export test command did not start: OSError: y\r\n"

STAGE_CASES = [
    ("export-tail", [_tailed(2, EXPORT_TAIL)]),
    ("launch-tail-crlf", [_tailed(2, LAUNCH_TAIL)]),
    ("exit-2-no-prefix", [_result(2)]),
    ("exit-2-usage-error", [_tailed(2, "ERROR: usage: pytest [options]")]),
    ("prefix-not-at-line-start", [_tailed(2, f"x {EXPORT_TAIL}")]),
    ("prefix-unknown-stage", [_tailed(2, f"{EXPORT_INFRA_LINE} [test]: z")]),
    ("prefix-exit-1", [_tailed(1, EXPORT_TAIL)]),
    ("model-set-stage", [_tailed(1, "1 failed", stage="export")]),
    ("model-set-stage-exit-2", [_tailed(2, "1 failed", stage="launch")]),
    ("no-exit-with-prefix", [{**_result(...), "tail": EXPORT_TAIL}]),
    ("red-tail", [_tailed(1, "1 failed")]),
    ("long-tail", [_tailed(1, "a" * 5000 + "END")]),
    ("crlf-tail", [_tailed(1, "a\r\nb")]),
    ("none-tail", [_tailed(1, None)]),
    ("infra-then-red", [_tailed(2, EXPORT_TAIL), _tailed(1, "1 failed", command="pytest b.py")]),
]


def test_infra_constants_and_exports():
    assert ag.INFRA_STAGES == ("export", "launch", "overlay", "halted", "orphan") and ag.TAIL_CHARS == 800
    assert {"INFRA_STAGES", "TAIL_CHARS", "acceptance_stage"} <= set(ag.__all__)


@pytest.mark.parametrize("stage,tail", [("export", EXPORT_TAIL), ("launch", LAUNCH_TAIL)])
def test_exit_2_with_typed_prefix_keeps_met_and_carries_tail(stage, tail):
    assert ag.acceptance_stage(_tailed(2, tail)) == stage
    out = ag.demote_red(_items(), [_tailed(2, tail)])
    assert out[0]["status"] == "met" and out[0]["test_infra"] is True
    (detail,) = out[0]["test_infra_detail"]
    assert detail.startswith(f"acceptance {stage} infra exit 2: pytest a.py -- ")
    assert tail.replace("\r\n", "\n") in detail


@pytest.mark.parametrize(
    "result",
    [
        _result(2),
        _tailed(2, "ERROR: usage: pytest [options]"),
        _tailed(2, f"x {EXPORT_TAIL}"),
        _tailed(1, EXPORT_TAIL),
        _tailed(1, "1 failed", stage="export"),
        _tailed(2, "1 failed", stage="launch"),
        {**_result(...), "tail": EXPORT_TAIL},
    ],
)
def test_stage_is_derived_never_model_set(result):
    assert ag.acceptance_stage(result) == "test"
    out = ag.demote_red(_items(), [result])
    assert out[0]["status"] == "not_met" and "test_infra" not in out[0]


def test_red_message_appends_bounded_tail_and_no_tail_is_unchanged():
    assert ag.demote_red(_items(), [_tailed(1, "1 failed")])[0]["remaining"] == ["acceptance exit 1: pytest a.py -- 1 failed"]
    assert ag.demote_red(_items(), [_result(1)])[0]["remaining"] == ["acceptance exit 1: pytest a.py"]
    assert ag.demote_red(_items(), [_tailed(1, "")])[0]["remaining"] == ["acceptance exit 1: pytest a.py"]
    long = ag.demote_red(_items(), [_tailed(1, "a" * 5000 + "END")])[0]["remaining"][0]
    assert long.split(" -- ", 1)[1] == "a" * (ag.TAIL_CHARS - 3) + "END"
    crlf = ag.demote_red(_items(), [_tailed(1, "a\r\nb")])[0]["remaining"][0]
    assert crlf.endswith("-- a\nb")


def test_unreported_exit_stays_red_with_tail():
    out = ag.demote_red(_items(), [{**_result(...), "tail": "boom"}])
    assert out[0]["remaining"] == ['acceptance exit unreported: pytest a.py (EM: append evidence "acceptance-receipt: exit=<n> command=<command>") -- boom']


@pytest.mark.parametrize(
    "raised,stage",
    [
        (cov.ExportError("boom"), "export"),
        (subprocess.TimeoutExpired("cmd", 1), "export"),
        (FileNotFoundError("no such interpreter"), "launch"),
    ],
    ids=["export-failed", "stalled", "did-not-start"],
)
def test_export_run_failure_prints_typed_line_the_gate_classifies(monkeypatch, tmp_path, capsys, raised, stage):
    def fail(*_args, **_kwargs):
        raise raised

    monkeypatch.setattr(cov, "own_delta", lambda root, run_id, paths: ([], {}))
    monkeypatch.setattr(cov, "run_in_export", fail)
    record = cov.measured_rev_record_path(tmp_path, "r")
    record.parent.mkdir(parents=True)
    record.write_text('{"paths": []}', encoding="utf-8")

    code = cov.main(["--export-run", "--run-id", "r", "--repo-root", str(tmp_path), "--", sys.executable, "-c", "pass"])

    err = capsys.readouterr().err
    assert code == 2 and err.startswith(f"{EXPORT_INFRA_LINE} [{stage}]: ")
    assert ag.acceptance_stage({"exit": code, "tail": err}) == stage
    assert ag.acceptance_stage({"exit": 1, "tail": err}) == "test"


@pytest.mark.parametrize(
    "name,results", CASES + INFRA_CASES + STAGE_CASES, ids=[c[0] for c in CASES + INFRA_CASES + STAGE_CASES]
)
def test_js_twin_matches_python(name, results):
    assert _node_demote(_items(), results) == ag.demote_red(_items(), results)
