"""An outside-footprint halt whose needed path a revise note named carries the `workflow.revise` `add_writes` call."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_refire as hr
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.win_portability import no_console_creationflags

CALL = 'Workflow({name: "coordinator:engine-ask", args: {"sizing": "s.yaml"}})'
NEEDED = "coordinator_core/x.py"
OTHER = "coordinator_core/y.py"
SCOPE_HALT = {
    "halted": "review_blocked",
    "chunk": "C2",
    "self_correction": {"status": "scope", "needs_paths": [NEEDED, OTHER]},
}


def _payload(call: str) -> dict:
    head, tail = "coordinator-invoke workflow.revise '", "'"
    assert call.startswith(head) and call.endswith(tail)
    return json.loads(call[len(head):-len(tail)])


def test_a_noted_needed_path_names_the_add_writes_call_for_the_halting_chunk() -> None:
    got = hr.replan_input(SCOPE_HALT, [NEEDED, "unrelated.py"], "run-1")

    assert _payload(got["revise"]["call"]) == {
        "run_id": "run-1",
        "add_writes": [{"chunk": "C2", "path": NEEDED, "reason": hr.ADD_WRITES_REASON}],
    }


def test_the_chunk_is_a_question_mark_when_the_halt_names_none() -> None:
    halt = {"self_correction": SCOPE_HALT["self_correction"]}

    assert _payload(hr.replan_input(halt, [NEEDED], "run-1")["revise"]["call"])["add_writes"][0]["chunk"] == "?"


@pytest.mark.parametrize("noted", [[], ["unrelated.py"]])
def test_a_halt_with_no_noted_needed_path_keeps_the_existing_replan_input(noted) -> None:
    assert hr.replan_input(SCOPE_HALT, noted, "run-1") == hr.replan_input(SCOPE_HALT)
    assert "revise" not in hr.replan_input(SCOPE_HALT, noted, "run-1")


def test_a_premise_widened_halt_never_names_add_writes() -> None:
    halt = {"halted": "refusal", "reason": "PREMISE-WIDENED: p", "self_correction": {"needs_paths": [NEEDED]}}

    assert "revise" not in hr.replan_input(halt, [NEEDED], "run-1")


def test_the_envelope_with_the_revise_call_is_still_one_valid_refire_envelope() -> None:
    env = hr.refire_next_action(
        call=CALL, run_id="r1", sizing="s.yaml", halted=hr.HALT_OUTSIDE_FOOTPRINT,
        input=hr.replan_input(SCOPE_HALT, [NEEDED], "r1"), host=None,
    )

    assert hr.is_refire_next_action(env) and "add_writes" in env["input"]["revise"]["call"]
    assert hr.with_add_writes_route(env, [NEEDED]) == env
    assert "revise" not in hr.with_add_writes_route({**env, "input": hr.replan_input(SCOPE_HALT)}, [])["input"]


def test_the_halt_marker_names_the_call_from_the_run_notes(tmp_path: Path) -> None:
    run_id = "ask-20261209T000000-abc123"
    (tmp_path / NEEDED).parent.mkdir(parents=True)
    (tmp_path / NEEDED).write_text("x = 1\n", encoding="utf-8")
    rl.start(tmp_path, run_id)
    rl.revise(tmp_path, run_id, note=f"reuse the helper in `{NEEDED}`")
    record = rl.run_dir(tmp_path, run_id)
    env = hr.refire_next_action(
        call=CALL, run_id=run_id, sizing="s.yaml", halted=hr.HALT_OUTSIDE_FOOTPRINT,
        input=hr.replan_input(SCOPE_HALT), host=None,
    )

    path = halted_run.write_halt_marker(record, halted="review_blocked", sizing_rel="s.yaml", next_action=env)

    written = json.loads(path.read_text(encoding="utf-8"))["next_action"]
    assert _payload(written["input"]["revise"]["call"])["add_writes"][0]["path"] == NEEDED
    assert written["call"] == CALL


def _run_js(tmp_path: Path, halt: dict, noted: list | None) -> dict:
    js = hr.refire_next_action_js(json.dumps(CALL), "_halted.next_action", "_halted.halted", "null", host=None)
    declare = f"const _notedPaths = {json.dumps(noted)};\n" if noted is not None else ""
    script = (
        "let _runId='run-1', _sizingRel='s.yaml';\nlet _halted;\n" + declare + js
        + f"\n_halted = {json.dumps(halt)}; _refireNextAction(); console.log(JSON.stringify(_halted.next_action));"
    )
    f = tmp_path / "t.js"
    f.write_text(script, encoding="utf-8")
    out = subprocess.run(["node", str(f)], capture_output=True, text=True, check=True, **no_console_creationflags())
    return json.loads(out.stdout.strip())


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_the_emitted_finaliser_matches_the_python_twin(tmp_path: Path) -> None:
    noted = _run_js(tmp_path, SCOPE_HALT, [NEEDED])
    plain = _run_js(tmp_path, SCOPE_HALT, None)

    assert _payload(noted["input"]["revise"]["call"]) == _payload(hr.replan_input(SCOPE_HALT, [NEEDED], "run-1")["revise"]["call"])
    assert noted["kind"] == "replan" and hr.is_refire_next_action(noted)
    assert "revise" not in plain["input"] and plain["input"] == hr.replan_input(SCOPE_HALT)


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_the_emitted_finaliser_shell_escapes_a_single_quote_in_the_path(tmp_path: Path) -> None:
    import shlex

    quoted = "coordinator_core/it's.py"
    halt = {**SCOPE_HALT, "self_correction": {"status": "scope", "needs_paths": [quoted]}}
    call = _run_js(tmp_path, halt, [quoted])["input"]["revise"]["call"]

    assert json.loads(shlex.split(call)[2])["add_writes"][0]["path"] == quoted
    py = hr.replan_input(halt, [quoted], "run-1")["revise"]["call"]
    assert json.loads(shlex.split(py)[2]) == json.loads(shlex.split(call)[2])
