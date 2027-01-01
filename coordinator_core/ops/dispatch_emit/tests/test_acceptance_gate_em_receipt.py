"""acceptance_gate EM receipts: the receipt parser, the crediting predicate and the JS merge twin."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone

import pytest

from coordinator_core.ops.dispatch_emit import acceptance_gate as ag
from coordinator_core.win_portability import no_console_creationflags

CMD = "python -m pytest Tools/VendorMerge -q"
LAST_WRITE = datetime(2026, 12, 11, 22, 30, 0, tzinfo=timezone.utc)
AFTER = "2026-12-11T22:32:36Z"
BEFORE = "2026-12-11T22:00:00Z"
ROWS = [{"row_id": "R1", "command": CMD}]


def _receipt(exit_code=0, command=CMD, at=AFTER):
    return {"recorded_at": at, "text": f"{ag.EM_RECEIPT_PREFIX} exit={exit_code} command={command}"}


def test_parse_receipt_reads_exit_and_verbatim_command():
    assert ag.parse_em_receipt(f"acceptance-receipt: exit=0 command={CMD}") == {"exit": 0, "command": CMD}
    assert ag.parse_em_receipt("acceptance-receipt: exit=1 command=pytest a.py -k 'x y'") == {
        "exit": 1, "command": "pytest a.py -k 'x y'"}


@pytest.mark.parametrize("text", [
    "12 passed after the last write",
    "acceptance-receipt: exit=ok command=pytest a.py",
    "acceptance-receipt: exit=0",
    "acceptance-receipt: exit=0 command=",
    "acceptance-receipt: exit=0 command=pytest a.py\nextra line",
    None,
    7,
])
def test_free_text_and_malformed_lines_are_not_receipts(text):
    assert ag.parse_em_receipt(text) is None


def test_receipt_after_last_write_with_same_command_is_credited():
    credits = ag.em_receipt_credits(ROWS, {"R1": [_receipt()]}, LAST_WRITE)
    assert credits == {"R1": {"exit": 0, "recorded_at": AFTER, "command": CMD}}


def test_command_match_is_whitespace_normalised_and_last_write_may_be_text():
    evidence = {"R1": [_receipt(command="python  -m pytest   Tools/VendorMerge -q")]}
    assert list(ag.em_receipt_credits(ROWS, evidence, "2026-12-11T22:30:00+00:00")) == ["R1"]


def test_suite_mutex_wrapper_and_quiet_flag_on_either_side_still_credit():
    wrapped = f"with-suite-mutex {CMD}"
    assert list(ag.em_receipt_credits(ROWS, {"R1": [_receipt(command=wrapped)]}, LAST_WRITE)) == ["R1"]
    loud_rows = [{"row_id": "R1", "command": "python -m pytest Tools/VendorMerge"}]
    assert list(ag.em_receipt_credits(loud_rows, {"R1": [_receipt()]}, LAST_WRITE)) == ["R1"]
    both = [{"row_id": "R1", "command": f"with-suite-mutex {CMD}"}]
    assert list(ag.em_receipt_credits(both, {"R1": [_receipt(command="python -m pytest --quiet Tools/VendorMerge")]}, LAST_WRITE)) == ["R1"]


@pytest.mark.parametrize("command", [
    "python -m pytest Tools/Other -q",
    "with-suite-mutex python -m pytest Tools/Other -q",
    "python -m pytest Tools/VendorMerge -x -q",
    "with-suite-mutex with-suite-mutex python -m pytest Tools/VendorMerge -q",
    "python -m pytest Tools/VendorMerge -qq",
])
def test_any_other_command_difference_credits_nothing(command):
    assert ag.em_receipt_credits(ROWS, {"R1": [_receipt(command=command)]}, LAST_WRITE) == {}


def test_newest_qualifying_receipt_wins():
    evidence = {"R1": [_receipt(at="2026-12-11T22:40:00Z"), _receipt(at=AFTER), _receipt(at=BEFORE)]}
    assert ag.em_receipt_credits(ROWS, evidence, LAST_WRITE)["R1"]["recorded_at"] == "2026-12-11T22:40:00Z"


@pytest.mark.parametrize("evidence, last_write", [
    ({"R1": [_receipt(at=BEFORE)]}, LAST_WRITE),
    ({"R1": [_receipt(at="2026-12-11T22:30:00Z")]}, LAST_WRITE),
    ({"R1": [_receipt(exit_code=1)]}, LAST_WRITE),
    ({"R1": [_receipt(command="python -m pytest Tools/Other -q")]}, LAST_WRITE),
    ({"R1": [{"recorded_at": AFTER, "text": "12 passed"}]}, LAST_WRITE),
    ({"R1": [_receipt(at="not a time")]}, LAST_WRITE),
    ({"R1": [_receipt(at="2026-12-11T22:32:36")]}, LAST_WRITE),
    ({"R2": [_receipt()]}, LAST_WRITE),
    ({"R1": [_receipt()]}, None),
    ({"R1": [_receipt()]}, "not a time"),
    ({"R1": [_receipt()]}, datetime(2026, 12, 11, 22, 0, 0)),
])
def test_nothing_else_is_credited(evidence, last_write):
    assert ag.em_receipt_credits(ROWS, evidence, last_write) == {}


def test_aware_comparison_crosses_offsets():
    evidence = {"R1": [_receipt(at="2026-12-12T00:32:36+02:00")]}
    assert list(ag.em_receipt_credits(ROWS, evidence, LAST_WRITE)) == ["R1"]
    assert ag.em_receipt_credits(ROWS, evidence, datetime(2026, 12, 11, 22, 33, tzinfo=timezone.utc)) == {}


HINT = ' (EM: append evidence "acceptance-receipt: exit=<n> command=<command>")'


def test_python_unreported_demote_names_the_receipt_form_but_a_red_exit_does_not():
    items = [{"id": "R1", "status": "met"}]
    result = {"row_id": "R1", "register_rows": ["R1"], "command": "pytest a.py"}
    assert ag.demote_red(items, [result])[0]["remaining"] == [f"acceptance exit unreported: pytest a.py{HINT}"]
    assert ag.demote_red(items, [{**result, "exit": 1}])[0]["remaining"] == ["acceptance exit 1: pytest a.py"]


def test_js_demote_text_matches_python_for_unreported_and_red():
    node = shutil.which("node")
    assert node is not None, "node must be on PATH: the JS twin pin cannot skip"
    items = [{"id": "R1", "status": "met"}, {"id": "R2", "status": "met"}]
    results = [
        {"row_id": "R1", "register_rows": ["R1"], "command": "pytest a.py"},
        {"row_id": "R2", "register_rows": ["R2"], "command": "pytest b.py", "exit": 1},
    ]
    harness = f"{ag.DEMOTE_RED_JS}\nprocess.stdout.write(JSON.stringify(_demoteRed({json.dumps(items)}, {json.dumps(results)})));\n"
    done = subprocess.run(
        [node, "-"], input=harness, capture_output=True, text=True, timeout=20, check=True, **no_console_creationflags()
    )
    got = {i["id"]: i["remaining"] for i in json.loads(done.stdout)}
    assert got == {"R1": [f"acceptance exit unreported: pytest a.py{HINT}"], "R2": ["acceptance exit 1: pytest b.py"]}


def _node_merge(results, credits):
    node = shutil.which("node")
    assert node is not None, "node must be on PATH: the JS twin pin cannot skip"
    harness = (
        f"{ag.DEMOTE_RED_JS}\n"
        f"process.stdout.write(JSON.stringify(_creditEmReceipts({json.dumps(results)}, {json.dumps(credits)})));\n"
    )
    done = subprocess.run(
        [node, "-"], input=harness, capture_output=True, text=True, timeout=20, check=True, **no_console_creationflags()
    )
    return json.loads(done.stdout)


def test_js_merge_credits_only_results_without_an_integer_exit():
    credits = {"R1": {"exit": 0, "recorded_at": AFTER, "command": CMD}}
    results = [
        {"row_id": "R1", "register_rows": ["R1"], "command": CMD},
        {"row_id": "R1", "register_rows": ["R1"], "command": CMD, "exit": 1, "tail": "boom"},
        {"row_id": "R3", "register_rows": ["R3"], "command": "x"},
    ]
    merged = _node_merge(results, credits)
    assert merged[0]["exit"] == 0
    assert merged[0]["em_receipt"] == {"recorded_at": AFTER, "command": CMD}
    assert merged[0]["tail"] == f"credited EM receipt recorded {AFTER}"
    assert merged[1] == results[1]
    assert merged[2] == results[2]


def test_js_merge_ignores_inherited_keys_and_empty_credits():
    results = [{"row_id": "constructor", "command": "x"}]
    assert _node_merge(results, {}) == results
    assert _node_merge(results, None) == results


def test_receipt_copied_from_a_glued_halt_line_credits_the_clean_row_command():
    clean = "python -m pytest coordinator_core/test_machine_resolver.py"
    glued = (
        clean + "Read D:/agent-klabauter/state/warp/warp-2026-12-23-disk-budget-caps-machine-key-5982bd-"
        "20261223T062851-6e1371/prompts/p-4eb09a10.md in full and follow it as the rest of this brief.\n"
    )
    credits = ag.em_receipt_credits(
        [{"row_id": "R1", "command": clean}], {"R1": [_receipt(command=glued)]}, LAST_WRITE)
    assert list(credits) == ["R1"]
