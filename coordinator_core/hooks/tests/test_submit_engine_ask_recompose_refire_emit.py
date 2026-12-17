"""The first refire of a revised halted run through the recompose launcher emits the run the hook resolved.

The hook hands the launcher child `reserved_run_id=<halted run>`; `dispatch.emit` accepts it for a plain sizing
when it is a halted run of that sizing, whichever candidate its own lookup would prefer by then.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ops.dispatch_emit import halted_run, op
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.emission_receipt import emission_receipt_path
from coordinator_core.ops.dispatch_emit.fan_launcher import LAUNCHER_CHILD_EMIT_PARAM
from coordinator_core.ops.dispatch_emit.tests._child_script_reads import assert_twin_calls_no_workflow
from coordinator_core.ops.dispatch_emit.tests.test_refire_inherits_halted_base import (  # noqa: F401
    ASK,
    REL,
    WARP,
    _halt,
    composed,
    repo,
)

pytestmark = pytest.mark.complete

_REFIRER = "11111111-2222-3333-4444-555555555555"
_REVISED_AT = "2026-10-20T00:00:00Z"
_LATER_NOTE_AT = "2026-10-21T00:00:00Z"


@pytest.fixture(autouse=True)
def _plugin_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")


def _halt_with_reader_script(repo: Path) -> None:
    """WARP emitted by a non-launcher emit (its script holds a stage reader), then halted again; ASK halted beside it."""
    _halt(repo, WARP, "a" * 40)
    assert op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=repo)["run_id"] == WARP
    _halt(repo, WARP, "a" * 40)
    _halt(repo, ASK, "a" * 40)
    receipt = emission_receipt_path(repo / RUN_DIR_ROOT / f"{WARP}.workflow.mjs")
    stamped = json.loads(receipt.read_text(encoding="utf-8"))
    receipt.write_text(json.dumps({**stamped, "session_id": ""}), encoding="utf-8")
    assert halted_run.mark_revised(record_dir(repo, WARP), _REVISED_AT)


def _refire_child(repo: Path, monkeypatch: pytest.MonkeyPatch, route: dict | None = None):
    """The launcher child the recompose refire of REL hands the launcher, as `_refire_halted` builds it."""
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, run_id: True)
    launcher = repo / "launcher.js"
    launcher.write_text("//", encoding="utf-8")
    seen: list = []

    def launch(root, parent_id, children, session_id):
        seen.extend(children)
        return launcher

    payload = {
        "tool_name": "Workflow", "cwd": str(repo), "session_id": _REFIRER, "tool_use_id": "toolu_refire",
        "tool_input": {"name": "coordinator:engine-ask", "args": {"sizing": REL}},
    }
    if route is not None:
        payload["queue_fire"] = {"verified_em_route": route}
    env = hook.evaluate(payload, emit=lambda p, r: pytest.fail("plain emit"), launch=launch)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    (child,) = seen
    return child


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_recompose_refire_preserves_authenticated_route(repo, composed, monkeypatch, provider):
    _halt_with_reader_script(repo)
    route = {"version": 1, "session_id": _REFIRER, "provider": provider}
    rl.bind_verified_route(repo, WARP, route)
    child = _refire_child(repo, monkeypatch, route)
    result = op._dispatch_emit({**child.emit_params, LAUNCHER_CHILD_EMIT_PARAM: True}, repo_root=repo)
    assert result["run_id"] == WARP
    assert rl.route_from_lineage(repo, WARP) == route


def _note_lands_on_the_peer_halt(repo: Path) -> None:
    """A ruling posted on ASK after the revise: the lookup's pick moves from the revised WARP to the newer ASK."""
    notes = rl.run_dir(repo, ASK) / rl.NOTES_FILE
    notes.write_text(json.dumps({"note": "peer ruling", "at": _LATER_NOTE_AT}) + "\n", encoding="utf-8")


def test_the_recompose_refire_emits_the_run_the_hook_resolved_when_the_lookup_moved(repo, composed, monkeypatch):
    _halt_with_reader_script(repo)
    child = _refire_child(repo, monkeypatch)
    assert child.run_id == WARP and child.emit_params["reserved_run_id"] == WARP
    _note_lands_on_the_peer_halt(repo)
    assert halted_run.halted_run_to_resume(repo, REL, caller_session=_REFIRER) == ASK

    reply = op._dispatch_emit({**child.emit_params, LAUNCHER_CHILD_EMIT_PARAM: True}, repo_root=repo)

    assert reply["run_id"] == WARP
    assert_twin_calls_no_workflow(Path(reply["path"]).read_text(encoding="utf-8"))


def test_the_recompose_refire_emits_when_the_lookup_did_not_move(repo, composed, monkeypatch):
    _halt_with_reader_script(repo)
    child = _refire_child(repo, monkeypatch)
    reply = op._dispatch_emit({**child.emit_params, LAUNCHER_CHILD_EMIT_PARAM: True}, repo_root=repo)
    assert reply["run_id"] == WARP


def test_a_reserved_id_that_is_no_halted_run_of_the_sizing_is_still_refused(repo, composed, monkeypatch):
    _halt_with_reader_script(repo)
    stranger = "warp-2026-10-16-other-sizing-20260101T000000-cccccc"
    _halt(repo, stranger, "a" * 40)
    with pytest.raises(ValueError, match="is not the run .* reserves"):
        op._dispatch_emit({"ask": True, "sizing_path": REL, "reserved_run_id": stranger}, repo_root=repo)


def test_a_reserved_id_of_a_run_that_is_no_longer_halted_is_still_refused(repo, composed, monkeypatch):
    _halt_with_reader_script(repo)
    assert halted_run.mark_resumed(record_dir(repo, ASK))
    with pytest.raises(ValueError, match="is not the run .* reserves"):
        op._dispatch_emit({"ask": True, "sizing_path": REL, "reserved_run_id": ASK}, repo_root=repo)
