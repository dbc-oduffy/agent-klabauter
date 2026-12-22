"""The composed ask script's final return carries the run-end `validation` block on every kind of run end."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import PurePath

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_gate import _handler
from coordinator_core.ops.dispatch_emit.run_end_validation import (
    EM_DUTY,
    KEYS,
    ITEM_CAP,
    NOT_HELD,
    NOTHING_RAN,
    NOTHING_UNCHECKED,
    landed_line,
)
from coordinator_core.ops.dispatch_emit.tests._node_support import payload_file
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_verify_production_path import _fold_with
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW, write_run_scripts
from coordinator_core.ops.dispatch_emit.tests.test_all_landed_refire_e2e import (  # noqa: F401
    _BLITZ_FN,
    _LANDED,
    _MET,
    _NODE_PROGRAM,
    _RUN,
    _TOKEN,
    _UNMET,
    _example_game_repo_shape,
    repo,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import agent_gate_reply, readers_cfg
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL
from coordinator_core.ops.review_mint.wave_not_run import WAVE_NOT_RUN_VAR
from coordinator_core.ops.dispatch_emit.wake_digest import INTEGRATION_NOT_RUN_VAR
from coordinator_core.session.record_homes import record_path
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.spawns_process


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    return node


def _run_composed(root, verify, commit, monkeypatch) -> dict:
    from coordinator_core.ops.dispatch_emit.phase_ledger import RESUME_PHASES_FIELD

    gate_reply = agent_gate_reply(root, _handler({"sizing_path": REL, "run_id": _RUN}, repo_root=root))
    sidecar = root / "state" / "reviews" / "prior-wave.md"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text("PASS\n", encoding="utf-8", newline="\n")
    wave = [{"slice_id": "S1", "verdict": "PASS", "findings": 0, "applied": 0, "sidecar_path": sidecar.relative_to(root).as_posix()}]
    gate_reply[RESUME_PHASES_FIELD] = {"reuse": ["review"], "rerun": [], "verdicts": {"review": {"wave": wave}}}
    real = ask_compose._run_end_validation_js
    monkeypatch.setattr(ask_compose, "_run_end_validation_js", lambda **kw: real(**{**kw, "repo_root": str(root)}))
    script = compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel=REL, run_id=_RUN, session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub",
        script_path="scratch/warp/x.mjs", in_run_commit=True, gate_reply=gate_reply, **REVIEW_KW,
    )
    cfg = {
        "token": _TOKEN, "verify": verify, "commit": commit, **readers_cfg(root),
        "replies": {"gate": gate_reply, "gate-stage": gate_reply, "late-rows-read": {"late_rows": []}},
    }
    proc = subprocess.run(
        [_node(), "-"], input=_NODE_PROGRAM, capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={**os.environ, "SRC_FILE": payload_file(script), "CFG": json.dumps(cfg)}, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])["result"]


_LANDED_FORMS = ("commit landed ", "landed ")


def _landed_items(block: dict, sha_prefix: str = "") -> list[str]:
    """The ran items naming a landed commit, in either the clipped-sha form or the landed-line form."""
    return [i for i in block["ran"] if any(i.startswith(form + sha_prefix) for form in _LANDED_FORMS)]


def _assert_block(block: dict) -> None:
    assert list(block) == list(KEYS)
    assert block["em_duty"] == EM_DUTY
    assert isinstance(block["ran"], list) and block["ran"]
    assert isinstance(block["not_checked"], list) and block["not_checked"]


def test_a_landed_run_returns_validation_with_the_stated_task_and_what_ran(repo, m_plus_known_arm, monkeypatch) -> None:  # noqa: F811
    _example_game_repo_shape(repo)
    result = _run_composed(repo, _MET, _LANDED, monkeypatch)
    block = result["validation"]
    _assert_block(block)
    assert block["stated_task"] == "exercise the gate"
    assert block["exit_criterion"] == "done"
    assert len(_landed_items(block, "abc1234")) == 1
    assert "ledger: 2 of 2 rows met" in block["ran"]
    assert not any(item.startswith("halted") for item in block["not_checked"])
    assert result["halted_by"] is None and result["commit"]["committed"] is True


def test_a_halted_run_names_the_halt_and_claims_no_commit(repo, m_plus_known_arm, monkeypatch) -> None:  # noqa: F811
    _example_game_repo_shape(repo)
    result = _run_composed(repo, _UNMET, {"committed": False, "sha": None, "error": None, "refused": None}, monkeypatch)
    block = result["validation"]
    _assert_block(block)
    assert result["halted_by"]["halted"] == "ledger-check"
    assert block["not_checked"][0].startswith("halted: ledger-check")
    assert "ledger T2: not_met" in block["not_checked"]
    assert _landed_items(block) == []
    assert block["stated_task"] == "exercise the gate"


def _slice_script() -> str:
    return compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel=PurePath(record_path("", "sizings", "x.yaml")).as_posix(),
        run_id="run-1", session_id=None, wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub", in_run_commit=True, gate_reply={"arm": "m_plus", "halt": None}, **REVIEW_KW,
    )


def _slice(script: str) -> str:
    start = script.index("\n  function _runEndValidation() {\n")
    return script[start : script.index("\n  }\n", start) + 4]


def _validation(monkeypatch, assignments: str, repo_root: str = "/repo") -> dict:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    program = (
        f"const REPO_ROOT = {json.dumps(repo_root)}; let _commit = null, _alreadyDelivered = null, _halted = null, "
        "_testResult = null, _terminalTestsWanted = false, _reviewWave = null, _deliveryVerdict = null, "
        "_deliveryNotRun = null, _reviewIntegration = null, _ledger = null, _incompleteChunks = [], "
        f"_blockedChunks = [], _manifest = null, {WAVE_NOT_RUN_VAR} = [], {INTEGRATION_NOT_RUN_VAR} = false;\n"
        f"{assignments}\n{_slice(_slice_script())}\nconsole.log(JSON.stringify(_runEndValidation()));"
    )
    proc = subprocess.run(
        [_node(), "-"], input=program, capture_output=True, text=True, encoding="utf-8", timeout=30,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_a_partially_landed_run_lists_what_landed_and_what_did_not(monkeypatch) -> None:
    block = _validation(
        monkeypatch,
        "_commit = { committed: true, sha: 'abcdef0123456789' }; _incompleteChunks = ['C2']; "
        "_manifest = { gated: [{ id: 'G1' }], owed: [{ id: 'O1' }] }; "
        "_testResult = { status: 'degraded', summary: 'no terminal test run' };",
    )
    assert len(_landed_items(block, "abcdef0123")) == 1
    assert "incomplete: C2" in block["not_checked"]
    assert "withheld: G1" in block["not_checked"]
    assert "owed: O1" in block["not_checked"]
    assert "tests degraded: no terminal test run" in block["not_checked"]
    assert block["stated_task"] == NOT_HELD


def test_an_already_delivered_run_carries_the_close_blocks_validation(monkeypatch) -> None:
    close = {
        "stated_task": "ship the thing", "exit_criterion": "the thing ships",
        "ran": ["close leg: lessons ran"], "not_checked": ["close leg: baton queued"],
    }
    block = _validation(
        monkeypatch, f"_alreadyDelivered = {{ sha: 'abc1234def', close: {{ validation: {json.dumps(close)} }} }};"
    )
    assert block["stated_task"] == "ship the thing"
    assert block["exit_criterion"] == "the thing ships"
    assert block["ran"][:2] == ["already delivered at abc1234def", "close leg: lessons ran"]
    assert "close leg: baton queued" in block["not_checked"]


def test_a_run_with_no_recorded_evidence_reads_nothing_recorded(monkeypatch) -> None:
    block = _validation(monkeypatch, "_halted = null; _alreadyDelivered = null; _ledger = { items: [] };")
    assert block["ran"] == [NOTHING_RAN]
    assert block["not_checked"] == ["ledger: no verdict recorded"]
    assert NOTHING_UNCHECKED not in block["not_checked"]


def test_hostile_paths_are_made_relative_or_opaque_and_text_is_bounded(monkeypatch) -> None:
    long_reason = "x" * 500
    block = _validation(
        monkeypatch,
        "_halted = { halted: 'commit', reason: '/repo/state/a.yaml and D:\\\\data\\\\f.txt and /srv/secret ' + "
        f"'{long_reason}' }};",
    )
    line = block["not_checked"][0]
    assert "/repo/" not in line and "/srv" not in line and "data" not in line
    assert "state/a.yaml" in line and "<path>" in line
    assert len(line) <= 80


def test_a_throwing_input_still_returns_a_block_that_names_it(monkeypatch) -> None:
    block = _validation(monkeypatch, "_ledger = { get items() { throw new Error('boom'); } };")
    assert list(block) == list(KEYS)
    assert block["ran"] == [NOTHING_RAN]
    assert block["not_checked"] == ["validation evidence unreadable: boom"]


_FULL_SHA = "0123456789abcdef0123456789abcdef01234567"
_TARGETS = ["tests/test_a.py", "tests/test_b.py::test_x"]


def test_a_committed_run_carries_one_landed_line_with_the_full_sha_and_the_test_targets(monkeypatch) -> None:
    block = _validation(
        monkeypatch,
        f"_commit = {{ committed: true, sha: {json.dumps(_FULL_SHA)}, "
        f"landed: {json.dumps(landed_line(_FULL_SHA, _TARGETS, 'pass', 7))} }}; "
        "_testResult = { status: 'pass', tests_run: 7, tests_failed: 0 };",
    )
    assert _landed_items(block) == [landed_line(_FULL_SHA, _TARGETS, "pass", 7)]
    assert not any(i.startswith("commit landed") for i in block["ran"])


def test_a_committed_run_whose_reply_names_no_landed_string_reads_the_full_sha(monkeypatch) -> None:
    block = _validation(monkeypatch, f"_commit = {{ committed: true, sha: {json.dumps(_FULL_SHA)} }};")
    assert _landed_items(block) == [f"landed {_FULL_SHA}"]


def test_a_landed_string_at_the_landed_cap_is_not_clipped_to_the_item_cap(monkeypatch) -> None:
    long_targets = [f"coordinator_core/ops/dispatch_emit/tests/test_case_{n}.py" for n in range(30)]
    line = landed_line(_FULL_SHA, long_targets, "pass", 90)
    assert len(line) > ITEM_CAP
    block = _validation(
        monkeypatch, f"_commit = {{ committed: true, sha: {json.dumps(_FULL_SHA)}, landed: {json.dumps(line)} }};"
    )
    assert _landed_items(block) == [line]


@pytest.mark.parametrize(
    "overlay, leg, line",
    [
        ((2, "the landing set has no test seeds", False), ("pass", 108, 0), "tests pass (108 run)"),
        ((1, "one seed red", False), ("pass", 108, 0), "tests pass (108 run)"),
        ((3, "seeds stalled", True), ("pass", 108, 0), "tests pass (108 run)"),
        ((2, "the landing set has no test seeds", False), ("fail", 108, 2), "tests fail (108 run, 2 failed)"),
    ],
)
def test_ran_states_the_recorded_leg_and_the_overlay_outcome_is_its_own_item(monkeypatch, overlay, leg, line) -> None:
    exit_code, detail, timed_out = overlay
    status, run, failed = leg
    reply = json.dumps({"exit_code": exit_code, "detail": detail, "timed_out": timed_out})
    folded = _fold_with(
        f"Promise.resolve({reply})",
        test={"status": status, "tests_run": run, "tests_failed": failed, "summary": "s"},
    )
    assert folded["status"] != "pass"
    block = _validation(monkeypatch, f"_testResult = {json.dumps(folded)};")
    assert [s for s in block["ran"] if s.startswith("tests ")] == [line]
    assert any(s.startswith("clean-overlay verdict ") and detail in s for s in block["not_checked"])


def test_the_composed_list_clip_hardcodes_the_landed_prefix_and_cap_the_python_side_names() -> None:
    from coordinator_core.ops.dispatch_emit import run_end_validation as rev

    assert f"startsWith('{rev.LANDED_PREFIX}') ? {rev.LANDED_LINE_CAP} :" in ask_compose._RUN_END_VALIDATION_JS
