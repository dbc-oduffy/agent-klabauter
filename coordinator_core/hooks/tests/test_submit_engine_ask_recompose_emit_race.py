"""The launcher child's emit and the background recompose of the same halted run agree on one reserved run id.

The first refire after a halt hands the launcher child `reserved_run_id=<halted run>` and starts `halt_resume_build`
detached; the child's `dispatch.emit` runs before, after, or beside that build and starts either way.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ops.dispatch_emit import halt_resume_build, halt_resume_record as hrr, halted_run, op
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.emission_receipt import emission_receipt_path
from coordinator_core.ops.dispatch_emit.fan_launcher import LAUNCHER_CHILD_EMIT_PARAM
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


@pytest.fixture(autouse=True)
def _plugin_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")


def _halt_revised(repo: Path, *, with_peer: bool) -> None:
    """WARP emitted by a non-launcher emit (its script holds a stage reader), halted again and revised; ASK halted beside it."""
    _halt(repo, WARP, "a" * 40)
    assert op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=repo)["run_id"] == WARP
    _halt(repo, WARP, "a" * 40)
    if with_peer:
        _halt(repo, ASK, "a" * 40)
    receipt = emission_receipt_path(repo / RUN_DIR_ROOT / f"{WARP}.workflow.mjs")
    stamped = json.loads(receipt.read_text(encoding="utf-8"))
    receipt.write_text(json.dumps({**stamped, "session_id": ""}), encoding="utf-8")
    assert halted_run.mark_revised(record_dir(repo, WARP), _REVISED_AT)


def _halt_ask_with_reader_script(repo: Path) -> None:
    """Only ASK halted, its script holding a stage reader, revised."""
    _halt(repo, ASK, "a" * 40)
    script = repo / RUN_DIR_ROOT / f"{ASK}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("const r = await workflow('stage');\n", encoding="utf-8")
    assert halted_run.mark_revised(record_dir(repo, ASK), _REVISED_AT)


def _first_refire(repo: Path, monkeypatch: pytest.MonkeyPatch):
    """The launcher child of the first refire and the recompose the hook started (held, not yet run)."""
    spawned: list = []
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, run_id: spawned.append(run_id) or True)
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
    env = hook.evaluate(payload, emit=lambda p, r: pytest.fail("plain emit"), launch=launch)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert "background recompose was started" in json.dumps(env)
    (child,) = seen
    (recompose_run,) = spawned
    return child, recompose_run


def _emit(repo: Path, child) -> dict:
    return op._dispatch_emit({**child.emit_params, LAUNCHER_CHILD_EMIT_PARAM: True}, repo_root=repo)


def _recompose(repo: Path, run_id: str) -> None:
    halt_resume_build.build(repo, run_id)
    hrr.release_recompose(record_dir(repo, run_id))


@pytest.mark.parametrize("with_peer", [False, True], ids=["warp-only", "warp-and-ask"])
@pytest.mark.parametrize("order", ["recompose-then-emit", "emit-then-recompose"])
def test_the_first_refire_starts_in_either_order_of_emit_and_recompose(repo, composed, monkeypatch, order, with_peer):
    _halt_revised(repo, with_peer=with_peer)
    child, recompose_run = _first_refire(repo, monkeypatch)
    assert recompose_run == child.run_id == child.emit_params["reserved_run_id"]

    if order == "recompose-then-emit":
        _recompose(repo, recompose_run)
        reply = _emit(repo, child)
    else:
        reply = _emit(repo, child)
        _recompose(repo, recompose_run)

    assert reply["run_id"] == child.run_id


@pytest.mark.parametrize("with_peer", [False, True], ids=["warp-only", "warp-and-ask"])
def test_the_first_refire_starts_when_emit_and_recompose_run_at_once(repo, composed, monkeypatch, with_peer):
    _halt_revised(repo, with_peer=with_peer)
    child, recompose_run = _first_refire(repo, monkeypatch)
    errors: list = []
    replies: list = []

    def build() -> None:
        try:
            _recompose(repo, recompose_run)
        except Exception as exc:  # noqa: BLE001 -- surfaced by the assertion below
            errors.append(exc)

    worker = threading.Thread(target=build)
    worker.start()
    try:
        replies.append(_emit(repo, child))
    finally:
        worker.join(timeout=60)

    assert not errors, errors
    assert replies[0]["run_id"] == child.run_id


def test_a_reserved_id_of_another_sizing_is_still_refused_after_a_recompose(repo, composed, monkeypatch):
    _halt_revised(repo, with_peer=False)
    child, recompose_run = _first_refire(repo, monkeypatch)
    _recompose(repo, recompose_run)
    stranger = "warp-2026-10-16-other-sizing-20260101T000000-cccccc"
    halted_run.write_halt_marker(
        record_dir(repo, stranger), halted="criterion", sizing_rel="state/sizings/2026-10-16-other-sizing.yaml",
        run_base_sha="a" * 40,
    )
    with pytest.raises(ValueError, match="is not the run .* reserves"):
        op._dispatch_emit({**child.emit_params, "reserved_run_id": stranger}, repo_root=repo)


def test_a_halted_run_the_listings_dropped_after_the_hook_resolved_it_still_starts(repo, composed, monkeypatch):
    _halt_ask_with_reader_script(repo)
    child, recompose_run = _first_refire(repo, monkeypatch)
    assert child.run_id == ASK == child.emit_params["reserved_run_id"]
    monkeypatch.setattr(halted_run, "_halted_asks", lambda *a, **k: [])
    assert ASK not in halted_run._halted_candidates(repo, REL)

    _recompose(repo, recompose_run)
    reply = _emit(repo, child)

    assert reply["run_id"].startswith(f"warp-{Path(REL).stem}-") and reply["run_id"] != ASK
    run = json.loads((record_dir(repo, reply["run_id"]) / "run.json").read_text(encoding="utf-8"))
    assert run["resumed_from"] == ASK


def test_a_dropped_listing_does_not_admit_a_run_that_is_no_longer_halted(repo, composed, monkeypatch):
    _halt_ask_with_reader_script(repo)
    child, _ = _first_refire(repo, monkeypatch)
    record_dir(repo, "warp-2026-10-16-refire-c3b-20261120T000000-dddddd").mkdir(parents=True)
    assert halted_run.mark_closed(record_dir(repo, ASK), "test", "2026-11-20T00:00:00Z")
    with pytest.raises(ValueError, match="is not the run .* reserves"):
        _emit(repo, child)


def test_a_stalled_lookup_never_launches_a_hint_naming_a_run_no_longer_halted(repo, composed, monkeypatch):
    _halt_ask_with_reader_script(repo)
    hrr.write_hint(repo, REL, ASK)
    assert halted_run.mark_closed(record_dir(repo, ASK), "test", "2026-11-20T00:00:00Z")
    monkeypatch.setattr(halted_run, "halted_run_to_resume", lambda *a, **k: hrr.STALLED)
    payload = {
        "tool_name": "Workflow", "cwd": str(repo), "session_id": _REFIRER, "tool_use_id": "toolu_refire",
        "tool_input": {"name": "coordinator:engine-ask", "args": {"sizing": REL}},
    }
    env = hook.evaluate(
        payload, emit=lambda p, r: pytest.fail("plain emit"), launch=lambda *a: pytest.fail("launcher for a stale hint"),
    )
    assert "SPOOLED" in env["hookSpecificOutput"]["permissionDecisionReason"]  # kept for a retry, nothing launched


def test_a_stalled_lookup_launches_a_hint_naming_a_halted_run(repo, composed, monkeypatch):
    _halt_ask_with_reader_script(repo)
    hrr.write_hint(repo, REL, ASK)
    monkeypatch.setattr(halted_run, "halted_run_to_resume", lambda *a, **k: hrr.STALLED)
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, run_id: True)
    seen: list = []
    launcher = repo / "launcher.js"
    launcher.write_text("//", encoding="utf-8")

    def launch(root, parent_id, children, session_id):
        seen.extend(children)
        return launcher

    payload = {
        "tool_name": "Workflow", "cwd": str(repo), "session_id": _REFIRER, "tool_use_id": "toolu_refire",
        "tool_input": {"name": "coordinator:engine-ask", "args": {"sizing": REL}},
    }
    hook.evaluate(payload, emit=lambda p, r: pytest.fail("plain emit"), launch=launch)
    assert [c.run_id for c in seen] == [ASK]


def test_a_refire_with_a_live_in_deadline_claim_spawns_nothing_and_writes_no_receipt(repo, composed, monkeypatch):
    import time

    _halt_revised(repo, with_peer=False)
    rd = record_dir(repo, WARP)
    assert hrr.claim_recompose(rd, time.time(), hrr.RECOMPOSE_TTL_S)
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, run_id: pytest.fail("spawned beside a live claim"))
    launcher = repo / "launcher.js"
    launcher.write_text("//", encoding="utf-8")
    payload = {
        "tool_name": "Workflow", "cwd": str(repo), "session_id": _REFIRER, "tool_use_id": "toolu_refire",
        "tool_input": {"name": "coordinator:engine-ask", "args": {"sizing": REL}},
    }
    env = hook.evaluate(payload, emit=lambda p, r: pytest.fail("plain emit"), launch=lambda *a: launcher)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert (rd / hrr.BUILDING_FILE).exists()
    assert not (rd / hrr.RECLAIM_RECEIPTS_FILE).exists()


def test_a_refire_reclaims_an_expired_claim_with_a_receipt_then_spawns_once(repo, composed, monkeypatch):
    _halt_revised(repo, with_peer=False)
    rd = record_dir(repo, WARP)
    (rd / hrr.BUILDING_FILE).write_text(json.dumps({"at": 1.0, "deadline_at": 2.0, "owner": None}), encoding="utf-8")
    child, recompose_run = _first_refire(repo, monkeypatch)
    assert recompose_run == child.run_id
    receipts = [json.loads(ln) for ln in (rd / hrr.RECLAIM_RECEIPTS_FILE).read_text().splitlines()]
    assert [r["reason"] for r in receipts] == ["expired"]
    assert hrr.claim_stamp(rd) is not None
