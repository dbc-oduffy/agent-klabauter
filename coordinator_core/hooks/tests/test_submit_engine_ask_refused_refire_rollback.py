"""A refused refire never leaves its halt read `resumed` with no fire: the refire door stamps its launch line with the
call's tool_use_id, and an in-process refusal after the engine flipped the marker rolls the halt back to `halted`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing import git_setup

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ops.dispatch_emit import halted_run as hr
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

SIZING = "state/sizings/2026-10-29-rec.yaml"
PLAN = "docs/plans/2026-10-29-rec.md"
RUN_ID = "warp-2026-10-29-rec-20261029T010101-abc123"


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    for rel, text in ((SIZING, "schema: sizing-object\n"), (PLAN, "# plan\n")):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    rd = record_dir(tmp_path, RUN_ID)
    hr.write_halt_marker(rd, halted="ledger-check", sizing_rel=SIZING, plan_rel=PLAN, run_base_sha="a" * 40)
    return rd


def _status(rd: Path) -> str:
    return json.loads((rd / "halted.json").read_text(encoding="utf-8"))["status"]


def _log(rd: Path) -> list:
    """The run's launch records: the bound log lines, then the parked unbound launch (no fire attaches in these tests)."""
    path = rd / "refire-launches.jsonl"
    lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
    pending = rd / "refire-pending.json"
    return lines + ([json.loads(pending.read_text(encoding="utf-8"))] if pending.exists() else [])


@pytest.fixture
def no_live_fire(monkeypatch):
    monkeypatch.setattr(hr, "fire_live", lambda *a, **k: False)
    monkeypatch.setattr("coordinator_core.warm.live_runs.run_owner_holds", lambda *a, **k: False)


def test_a_launcher_refire_stamps_its_line_and_leaves_the_halt_halted(tmp_path, monkeypatch):
    rd = _repo(tmp_path)
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, rid: True)
    launcher = tmp_path / "scratch" / "launcher.workflow.mjs"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text("// launcher\n", encoding="utf-8")
    payload = {"tool_use_id": "toolu_door", "tool_input": {"name": hook.SUBMIT_WORKFLOW_NAME, "args": {"sizing": SIZING}}}
    env, result = hook._resume_route(tmp_path, SIZING, payload, {}, "s1", lambda r, pid, kids, sid: launcher)
    assert env is not None and result is None  # the door rewrote the call; no fire ever attaches in this test
    (entry,) = _log(rd)
    assert entry["tool_use_id"] == "toolu_door"
    assert _status(rd) == "halted"


def test_a_refused_refire_rolls_the_flip_back_and_stamps_the_line(tmp_path, no_live_fire):
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr

    rd = _repo(tmp_path)
    script = tmp_path / "launcher.mjs"
    script.write_text("//", encoding="utf-8")
    hook._record_refire(rd, script, "launcher", None, "toolu_door")
    assert hr.mark_resumed(rd) and _status(rd) == "resumed"
    hook._roll_back_refused_refire(tmp_path, [RUN_ID], "toolu_door")
    assert _status(rd) == "halted"
    assert _log(rd)[-1]["refused"] is True
    assert hrr.latest_launcher(rd) is not None


def _git_repo(tmp_path: Path) -> Path:
    rd = _repo(tmp_path)
    for argv in (["init", "-q"], ["config", "user.email", "t@t.example"], ["config", "user.name", "t"], ["add", "-A"], ["commit", "-q", "-m", "base"]):
        git_setup.run(["git", *argv], cwd=str(tmp_path), check=True, capture_output=True, **no_console_creationflags())
    return rd


def _call_specific_payload(tmp_path: Path) -> dict:
    return {
        "hook_event_name": "PreToolUse", "tool_name": "Workflow", "cwd": str(tmp_path), "session_id": "s1",
        "transcript_path": str(tmp_path / "t.jsonl"), "tool_use_id": "toolu_refused",
        "tool_input": {"name": hook.SUBMIT_WORKFLOW_NAME, "args": {"sizing": SIZING, "repo": str(tmp_path), "writes": ["a.py"]}},
    }


def _door_that_retires_the_halt(rd: Path):
    """The call-specific door: it flips the halt `resumed`, names it retired and leaves the emit to the plain path."""

    def route(root, sizing_rel, payload, params, session_id, launch, **kw):
        assert hr.mark_resumed(rd)
        kw["retired"].append(RUN_ID)
        return None, None

    return route


def test_an_emit_refused_after_the_door_flipped_the_halt_leaves_it_halted(tmp_path, monkeypatch, no_live_fire):
    rd = _git_repo(tmp_path)
    monkeypatch.setattr(hook, "_resume_route", _door_that_retires_the_halt(rd))

    def emit(params, root):
        raise RuntimeError("engine refused the submission")

    env = hook.evaluate(_call_specific_payload(tmp_path), emit=emit)
    assert env["hookSpecificOutput"]["permissionDecision"] == "deny", env
    assert _status(rd) == "halted"


def test_an_emit_that_returns_no_run_leaves_the_halt_halted(tmp_path, monkeypatch, no_live_fire):
    rd = _git_repo(tmp_path)
    monkeypatch.setattr(hook, "_resume_route", _door_that_retires_the_halt(rd))
    env = hook.evaluate(_call_specific_payload(tmp_path), emit=lambda params, root: {"ok": False})
    assert env["hookSpecificOutput"]["permissionDecision"] == "deny", env
    assert _status(rd) == "halted"


def test_an_emit_that_lands_keeps_the_halt_resumed(tmp_path, monkeypatch, no_live_fire):
    rd = _git_repo(tmp_path)
    monkeypatch.setattr(hook, "_resume_route", _door_that_retires_the_halt(rd))
    env = hook.evaluate(
        _call_specific_payload(tmp_path), emit=lambda params, root: {"path": str(root / "run.js"), "run_id": "r1", "fire_args": {}}
    )
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert _status(rd) == "resumed"


def test_a_refire_whose_fire_is_live_keeps_its_resumed_marker(tmp_path, monkeypatch):
    rd = _repo(tmp_path)
    script = tmp_path / "launcher.mjs"
    script.write_text("//", encoding="utf-8")
    hook._record_refire(rd, script, "launcher", None, "toolu_door")
    assert hr.mark_resumed(rd)
    monkeypatch.setattr(hr, "fire_live", lambda *a, **k: True)
    hook._roll_back_refused_refire(tmp_path, [RUN_ID], "toolu_door")
    assert _status(rd) == "resumed"


def test_the_rollback_is_idempotent_and_ignores_an_unknown_or_missing_run(tmp_path, no_live_fire):
    rd = _repo(tmp_path)
    hook._roll_back_refused_refire(tmp_path, [RUN_ID, None, "no-such-run", RUN_ID], "toolu_x")
    assert _status(rd) == "halted"
