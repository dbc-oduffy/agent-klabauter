"""A refire by sizing whose halt-time record is missing starts one launcher, and that launcher's own nested
emit is not refused as a second launcher; a live launcher of another identity on the run still is.

The hook holds the run token (its `launcher_pid` is a live process that is not the nested emit's), and the
launcher it starts emits the run as its child with `launcher_id` (the launcher's run-parent id) in the emit params."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import resume_gate, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.run_token_retire import mint_retiring_terminal_holder
from coordinator_core.warm import live_runs

pytestmark = pytest.mark.complete

SIZING_REL = "state/sizings/2026-12-10-stale-halt-single-launcher.yaml"
RUN = "warp-2026-12-10-stale-halt-single-launcher-20261210T130600-f6dc6c"
RUN_SCRIPT = f"{RUN_DIR_ROOT}/{RUN}.workflow.mjs"
SESSION = "s1"


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "interaction_mode": "pm", "deliverable_id": "dlv-stale-halt-single-launcher",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-12-10", "mode": "pm"}},
    }
    (tmp_path / SIZING_REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    rd = tmp_path / RECORD_DIR_ROOT / RUN
    rd.mkdir(parents=True)
    (rd / "halted.json").write_text(json.dumps({"status": "halted", "halted": "commit", "sizing_rel": SIZING_REL}), encoding="utf-8")
    (rd / "run-stage.json").write_text(json.dumps({"stage": "commit"}), encoding="utf-8")
    return tmp_path


def _payload(root: Path) -> dict:
    return {
        "tool_name": "Workflow", "cwd": str(root), "session_id": SESSION, "tool_use_id": "toolu_x",
        "tool_input": {"name": mod.SUBMIT_WORKFLOW_NAME, "args": {"sizing": SIZING_REL}},
    }


def _refire(root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[list, list, list]:
    """Refire by sizing with no stored halt-time record; the hook is a live process other than this one.
    Returns (launches, recompose spawns, the launched children)."""
    monkeypatch.setattr(hrr, "engine_sha", lambda: None)
    monkeypatch.setattr(live_runs, "run_is_live", lambda r, run_id, **k: False)
    monkeypatch.setattr(run_token, "_own_launcher_pid", lambda: os.getppid())
    spawned: list = []
    monkeypatch.setattr(mod, "_spawn_recompose", lambda r, run_id: spawned.append(run_id) or True)
    launches: list = []
    children: list = []

    def launch(r, parent_id, kids, session_id) -> Path:
        launches.append(parent_id)
        children.extend(kids)
        path = r / "scratch" / f"{parent_id}.workflow.mjs"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("// launcher\n", encoding="utf-8")
        return path

    env = mod.evaluate(_payload(root), launch=launch)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    monkeypatch.undo()
    return launches, spawned, children


def _nested_emit_mint(root: Path, emit_params: dict) -> str:
    """The mint `dispatch.emit` makes for the launcher's child (op `_dispatch_emit_body`), in a process other than the holder's."""
    return mint_retiring_terminal_holder(
        root, RUN, RUN_SCRIPT, caller_session=SESSION, params=emit_params,
        session_id=SESSION, sizing_rel=SIZING_REL, carry_prior=True,
    )


def test_a_stale_halt_refire_starts_one_launcher_and_its_nested_emit_is_not_refused(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    launches, spawned, children = _refire(root, monkeypatch)
    assert len(launches) == 1 and spawned == [RUN] and len(children) == 1
    emit_params = children[0].emit_params
    assert emit_params["launcher_id"] == launches[0]
    held = run_token._read_rec(root, RUN)
    assert held["launcher_id"] == launches[0] and held["launcher_pid"] == os.getppid()

    token = _nested_emit_mint(root, emit_params)

    assert run_token.admits(root, RUN, token, RUN_SCRIPT)
    assert run_token._read_rec(root, RUN)["launcher_id"] == launches[0]


@pytest.mark.parametrize("other", [{"launcher_id": "resume-other-000000"}, {}], ids=["other-launcher-id", "no-launcher-id"])
def test_a_live_launcher_of_another_identity_on_the_same_run_is_still_refused_in_the_same_session(tmp_path, monkeypatch, other):
    root = _repo(tmp_path)
    launches, _spawned, children = _refire(root, monkeypatch)
    foreign = {k: v for k, v in children[0].emit_params.items() if k != "launcher_id"} | other

    with pytest.raises(run_token.RunInFlight) as raised:
        _nested_emit_mint(root, foreign)

    assert raised.value.holder_session == SESSION and raised.value.holder_pid == os.getppid()
    assert run_token._read_rec(root, RUN)["launcher_id"] == launches[0]
    refusal = resume_gate.run_in_flight_refusal(raised.value)
    assert refusal.reason == resume_gate.REFUSE_RUN_TOKEN_IN_FLIGHT


def test_a_launcher_id_binds_only_a_record_this_process_holds(tmp_path):
    (tmp_path / ".git").mkdir()
    run_token.mint(tmp_path, "ask-1", "a.mjs", launcher_pid=os.getppid())
    assert not run_token.bind_launcher(tmp_path, "ask-1", "resume-ask-1-aaaaaa")
    assert "launcher_id" not in run_token._read_rec(tmp_path, "ask-1")
    run_token.mint(tmp_path, "ask-2", "a.mjs")
    assert run_token.bind_launcher(tmp_path, "ask-2", "resume-ask-2-aaaaaa")
    assert not run_token.bind_launcher(tmp_path, "ask-2", "resume-ask-2-bbbbbb")
    assert run_token._read_rec(tmp_path, "ask-2")["launcher_id"] == "resume-ask-2-aaaaaa"
