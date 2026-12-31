"""A row whose work is done is never held only because its report file was not written: a PARTIAL or BLOCKED
reply that says so is asked once whether anything else is open, and the reply itself stands as the report."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import ask_compose, emit, row_returns
from coordinator_core.win_portability import no_console_creationflags

from .test_stop_rule_halt_records_row_return import _script as _ask_script
from .test_halt_on_unstarted_dependents import _HARNESS

# A3's reply in run warp-2026-11-22-run-death-leaves-typed-halted-record-655577.
_A3 = (
    "PARTIAL: A3's code is done and green; I did not write the sidecar at `sidecar_path` or under `sidecar_dir`. "
    "The Pixel3DMM single-image baseline (L45) is still owed."
)


def _node(program: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    proc = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, encoding="utf-8", timeout=60,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _go(reply: str, answer: str) -> dict:
    """Rows A and B (B waits on A); `answer` is the JS body of the re-ask leg."""
    harness = _HARNESS.replace(
        "const agent = () => { throw new Error('no agent'); };",
        "const asks = []; const agent = async (p, o) => { asks.push({ label: o.label, prompt: p }); %s };" % answer,
    ).replace(
        "const _rowPlan = {};", "const _rowPlan = {}, _stoppedText = {};",
    ).replace(
        "notStarted: _notStarted }",
        "notStarted: _notStarted, asks, a: await _rows.A, blocked: _blockedChunks, incomplete: _incompleteChunks }",
    )
    rows = f"_rows.A = _runRow('A', [], null, run('A', {json.dumps(reply)})); _rows.B = _runRow('B', [_rows.A], null, run('B'));"
    return _node(harness % {"helper": emit._run_row_helper_js(), "rows": rows})


@pytest.mark.parametrize("reply", [
    _A3,
    "BLOCKED: every edit is in and the tests pass, but the report at state/x/A.md could not be saved; not written.",
    "PARTIAL: work finished.\nThe report file was never created.",
])
def test_a_row_that_misses_only_its_report_is_asked_once_and_releases(reply: str) -> None:
    out = _go(reply, "return 'DONE: nothing else is open';")
    assert [a["label"] for a in out["asks"]] == ["status-reask:A"]
    assert reply in out["asks"][0]["prompt"]
    assert out["reason"] is None and out["notStarted"] == []
    assert out["incomplete"] == [] and out["blocked"] == []


def test_the_released_reply_carries_the_worker_s_own_text_to_landing() -> None:
    out = _go(_A3, "return 'DONE: nothing else is open';")
    params = {row_returns.CONSUMED_RETURNS_PARAM: {"A": out["a"]}}
    assert row_returns.inband_done(params) == {"A"}
    assert "Pixel3DMM single-image baseline (L45) is still owed" in row_returns.inband_reports(params)["A"]


@pytest.mark.parametrize("answer", [
    "return 'PARTIAL: the baseline is still open';",
    "return 'BLOCKED: no work was done in this turn';",
    "return '';",
    "return null;",
    "throw new Error('leg died');",
    "return 'nothing more to say';",
])
def test_any_other_answer_keeps_the_hold_and_the_worker_s_reason(answer: str) -> None:
    out = _go(_A3, answer)
    assert len(out["asks"]) == 1
    assert out["notStarted"] == ["B"] and "A" in out["incomplete"]
    assert "missing sidecar" in out["reason"]
    assert "A3's code is done and green" in out["reason"]
    assert out["a"] == _A3


@pytest.mark.parametrize("reply", [
    "PARTIAL: test_x still fails on the second case.",
    "BLOCKED: the schema in a.py is not decided. Report: state/x/A.md",
    "BLOCKED: the report was not written.\nSTOP-RULE-FIRED: rule_id=R1; threshold=2; observed=3",
])
def test_a_row_with_other_open_work_is_not_asked(reply: str) -> None:
    out = _go(reply, "return 'DONE: x';")
    assert out["asks"] == [] and out["notStarted"] == ["B"]


def test_the_question_never_excuses_a_file_the_row_was_to_produce() -> None:
    """A row whose product is itself a report says the same words; the ask must leave it room to stay open."""
    reply = "PARTIAL: docs/research/x-report.md could not be written because the figures from B are missing."
    out = _go(reply, "return 'PARTIAL: x-report.md is still to be written';")
    (ask,) = out["asks"]
    question = ask["prompt"].split("Your earlier reply was:")[0]
    assert "Only the row's own status report is not owed" in question
    assert "a file it was to produce included?" in question
    assert out["notStarted"] == ["B"] and "x-report.md could not be written" in out["reason"]


def test_a_done_reply_that_names_no_report_is_not_asked() -> None:
    out = _go("DONE: A green", "return 'PARTIAL: x';")
    assert out["asks"] == [] and out["reason"] is None and out["notStarted"] == []


def _collected(monkeypatch: pytest.MonkeyPatch, replies: dict, deps: dict) -> dict:
    """What the ask script hands to landing for these row replies."""
    script = _ask_script(monkeypatch)
    start = script.index("  { const _consumedIds = new Set(")
    block = script[start : script.index("\n    }\n  }", start) + 10]
    rows = [{"id": k, "deps": deps.get(k, [])} for k in replies]
    program = (
        "(async () => {\n"
        "const _incompleteChunks = [], _blockedChunks = [], _unansweredBriefs = [], _stoppedBy = [], _notStarted = [],"
        " _verifications = [], _landed = {}, _gateOwed = {}, _chunkReason = {}, _rowPlan = {};\n"
        "let _halted = null; const _haltedPlans = new Set(), _haltedPlanReasons = new Map(), _ROW_VERIFY_SCHEMA = {};\n"
        "const agent = async () => null;\n"
        + emit._run_row_helper_js()
        + f"\nconst _manifest = {{ rows: {json.dumps(rows)} }}; const _rows = {json.dumps(replies)}; const _consumedReturns = {{}};\n"
        + block
        + "\nconsole.log(JSON.stringify(_consumedReturns));\n})();"
    )
    return _node(program)


def test_the_ask_route_passes_every_done_reply_to_landing(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = {
        "LONE": "DONE: work is in",
        "WAITED": "DONE: figures 1 2 3",
        "USER": "DONE: used them",
        "OPEN": "PARTIAL: test_x fails",
        "STUCK": "BLOCKED: seam",
        "SILENT": None,
        "BLANK": "  ",
    }
    got = _collected(monkeypatch, replies, {"USER": ["WAITED"]})
    assert got == {k: replies[k] for k in ("LONE", "WAITED", "USER")}


def test_only_a_plain_reply_no_row_waits_on_is_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    long = "x" * (ask_compose._PLAIN_REPLY_CAP * 3)
    replies = {
        "PLAIN": f"DONE: {long}",
        "WAITED": f"DONE: {long}",
        "INBAND": f"DONE: ok\nREPORT-INBAND:\n{long}",
        "USER": "DONE: used",
    }
    got = _collected(monkeypatch, replies, {"USER": ["WAITED"]})
    assert {k: got[k] for k in ("WAITED", "INBAND", "USER")} == {k: replies[k] for k in ("WAITED", "INBAND", "USER")}
    assert got["PLAIN"] == replies["PLAIN"][: ask_compose._PLAIN_REPLY_CAP] + "\n[reply cut]"
