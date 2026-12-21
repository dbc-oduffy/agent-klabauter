"""A submission naming `after_run`, or overlapping a live run's writes, is queued in the ask spool, not refused."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from coordinator_core.ask_spool import held, record
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ipc import dispatch_message
from coordinator_core.ops.dispatch_emit import live_run_index

BLOCKER = "blocker-run-1"
SIZING = "state/sizings/2026-11-30-queued.yaml"


def _repo(root: Path) -> Path:
    (root / ".git").mkdir(exist_ok=True)
    sizing = root / SIZING
    sizing.parent.mkdir(parents=True, exist_ok=True)
    sizing.write_text("deliverable_id: dlv-queued\n", encoding="utf-8")
    return root


def _known_run(root: Path, run_id: str = BLOCKER) -> None:
    (root / "state" / "warp" / run_id).mkdir(parents=True, exist_ok=True)


def _live(root: Path, run_id: str = BLOCKER) -> None:
    _known_run(root, run_id)
    (root / "state" / "warp" / run_id / "run-stage.json").write_text('{"stage": "minted"}', encoding="utf-8")
    live_run_index.stage(root, run_id, {"pkg/mod.py"}, minted_at=1.0)


def _payload(root: Path, args: dict) -> dict:
    return {
        "tool_name": "Workflow", "cwd": str(root), "session_id": "s1",
        "tool_input": {"name": mod.SUBMIT_WORKFLOW_NAME, "args": args},
    }


def _emit_recorder(root: Path, seen: list):
    def emit(params: dict, at: Path) -> dict:
        seen.append(params)
        return {"path": str(root / "run.js"), "run_id": "r1", "fire_args": {}}

    return emit


def _hso(envelope: dict) -> dict:
    return envelope["hookSpecificOutput"]


def test_a_sizing_after_run_is_queued_on_the_claude_route_and_nothing_is_emitted(tmp_path):
    root = _repo(tmp_path)
    _known_run(root)
    seen: list = []
    env = mod.evaluate(
        _payload(root, {"sizing": SIZING, "after_run": {"run_id": BLOCKER}}), emit=_emit_recorder(root, seen)
    )
    hso = _hso(env)
    assert hso["permissionDecision"] == "allow" and seen == []
    spool_id = hso["queued"]["spool_id"]
    assert f"QUEUED as {spool_id} behind {BLOCKER}" in hso["additionalContext"]
    assert ": it fires itself when they clear. Do not resubmit." in hso["additionalContext"]
    assert "ask_spool.withdraw" in hso["additionalContext"]
    ((found, header),) = held.held_entries(root)
    assert found == spool_id and header["queued"] is True
    assert header["typed_blockers"] == [{"kind": "run_end", "ref": BLOCKER}]
    assert header["on_blocker_dead"] == "surface" and "fire" not in header


def test_a_sizing_overlapping_a_live_run_is_queued_behind_its_run_end(tmp_path):
    root = _repo(tmp_path)
    _live(root)
    seen: list = []
    env = mod.evaluate(
        _payload(root, {"sizing": SIZING, "writes": ["pkg/mod.py"]}), emit=_emit_recorder(root, seen)
    )
    assert _hso(env)["queued"]["blockers"] == [{"kind": "run_end", "ref": BLOCKER}]
    ((_, header),) = held.held_entries(root)
    assert header["typed_blockers"] == [{"kind": "run_end", "ref": BLOCKER}] and header["on_blocker_dead"] == "proceed"
    assert seen == []


def test_a_repeat_identical_submission_returns_the_same_spool_id(tmp_path):
    root = _repo(tmp_path)
    _live(root)
    args = {"sizing": SIZING, "writes": ["pkg/mod.py"]}
    first = _hso(mod.evaluate(_payload(root, args), emit=_emit_recorder(root, [])))["queued"]["spool_id"]
    again = _hso(mod.evaluate(_payload(root, args), emit=_emit_recorder(root, [])))["queued"]["spool_id"]
    assert first == again and len(held.held_entries(root)) == 1


def test_a_blocker_that_has_already_cleared_still_writes_a_ready_entry(tmp_path):
    root = _repo(tmp_path)
    _known_run(root)
    env = mod.evaluate(_payload(root, {"sizing": SIZING, "after_run": {"run_id": BLOCKER}}), emit=_emit_recorder(root, []))
    ((_, header),) = held.held_entries(root)
    assert "queued" in _hso(env) and held.evaluate(root, header) == held.READY


def test_a_spool_ref_chains_one_submission_behind_another(tmp_path):
    root = _repo(tmp_path)
    _live(root)
    first = _hso(mod.evaluate(_payload(root, {"sizing": SIZING, "writes": ["pkg/mod.py"]}), emit=_emit_recorder(root, [])))
    spool = f"spool:{first['queued']['spool_id']}"
    env = mod.evaluate(_payload(root, {"ask": "second", "source": "pm", "after_run": {"run_id": spool}}), emit=_emit_recorder(root, []))
    assert _hso(env)["queued"]["blockers"] == [{"kind": "run_end", "ref": spool}]
    assert len(held.held_entries(root)) == 2


def test_a_commit_landed_blocker_queues_with_its_ref(tmp_path):
    root = _repo(tmp_path)
    env = mod.evaluate(
        _payload(root, {"sizing": SIZING, "after_run": {"kind": "commit_landed", "ref": "state/sizings/other.yaml"}}),
        emit=_emit_recorder(root, []),
    )
    assert _hso(env)["queued"]["blockers"] == [{"kind": "commit_landed", "ref": "state/sizings/other.yaml"}]


@pytest.mark.parametrize(
    "after_run, fragment",
    [
        ({"run_id": "no-such-run"}, "not a known run"),
        ({"run_id": "spool:nope"}, "not a known spool entry"),
        ({"run_id": BLOCKER, "kind": "file_state"}, "is not one of"),
        ({"run_id": BLOCKER, "extra": 1}, "unknown key"),
        ({"run_id": BLOCKER, "repo": "relative/path"}, "absolute path"),
        ({"run_id": BLOCKER, "repo": "/no/such/dir-after-run"}, "not a directory"),
        ({"kind": "commit_landed", "ref": "../escape"}, "commit_landed"),
        ([], "at least one"),
    ],
)
def test_a_bad_after_run_is_refused_and_queues_nothing(tmp_path, after_run, fragment):
    root = _repo(tmp_path)
    _known_run(root)
    env = mod.evaluate(_payload(root, {"sizing": SIZING, "after_run": after_run}), emit=_emit_recorder(root, []))
    assert _hso(env)["permissionDecision"] == "deny" and fragment in _hso(env)["permissionDecisionReason"]
    assert held.held_entries(root) == []


def test_after_run_on_a_set_of_asks_is_refused(tmp_path):
    root = _repo(tmp_path)
    env = mod.evaluate(
        _payload(root, {"asks": [{"ask": "a", "source": "pm"}, {"ask": "b", "source": "pm"}], "after_run": {"run_id": BLOCKER}}),
        emit=_emit_recorder(root, []),
    )
    assert _hso(env)["permissionDecision"] == "deny" and "asks[i].after_run" in _hso(env)["permissionDecisionReason"]


def test_a_drained_entry_meeting_after_run_reholds_without_a_second_entry(tmp_path):
    root = _repo(tmp_path)
    _known_run(root)
    with held.releasing(str(root), "spool-1") as context:
        env = mod.evaluate(_payload(root, {"sizing": SIZING, "after_run": {"run_id": BLOCKER}}), emit=_emit_recorder(root, []))
    assert _hso(env)["permissionDecision"] == "deny" and "QUEUED as spool-1 behind blocker-run-1" in _hso(env)["permissionDecisionReason"]
    assert [b["ref"] for b in context.blockers] == [BLOCKER] and context.on_blocker_dead == "surface"
    assert held.held_entries(root) == [] and record.list_pending(str(root)) == []


def _released_entry(root: Path, args: dict) -> str:
    spool_id = _hso(mod.evaluate(_payload(root, args), emit=_emit_recorder(root, [])))["queued"]["spool_id"]
    path = record.entry_path(str(root), spool_id)
    header, body = record.read_entry(path)
    held._rewrite_header(path, {**header, "released": True}, body)
    return spool_id


def test_a_released_header_skips_after_run_and_the_drain_goes_on_to_emit(tmp_path):
    root = _repo(tmp_path)
    _known_run(root)
    args = {"sizing": SIZING, "after_run": {"run_id": BLOCKER}}
    spool_id = _released_entry(root, args)
    seen: list = []
    with held.releasing(str(root), spool_id) as context:
        env = mod.evaluate(_payload(root, args), emit=_emit_recorder(root, seen))
    assert _hso(env)["permissionDecision"] == "allow" and len(seen) == 1 and context.blockers is None


def test_a_released_header_meeting_a_new_overlap_reholds_on_the_overlap_alone(tmp_path):
    root = _repo(tmp_path)
    _known_run(root)
    args = {"sizing": SIZING, "after_run": {"run_id": BLOCKER}}
    spool_id = _released_entry(root, args)
    other = "overlap-run"
    _live(root, other)
    seen: list = []
    with held.releasing(str(root), spool_id) as context:
        env = mod.evaluate(_payload(root, {**args, "writes": ["pkg/mod.py"]}), emit=_emit_recorder(root, seen))
    assert [b["ref"] for b in context.blockers] == [other] and context.on_blocker_dead == "proceed"
    assert _hso(env)["permissionDecision"] == "deny" and seen == []
    assert len(held.held_entries(root)) == 1


def _dispatch(params: dict, root: Path) -> dict:
    msg = {"jsonrpc": "2.0", "id": 1, "method": "engine_ask.submit", "params": params, "_origin_worktree": str(root)}
    reply = asyncio.run(dispatch_message(msg))
    assert "result" in reply, reply
    return reply["result"]


@pytest.fixture
def principal(monkeypatch):
    from coordinator_core.ops import engine_ask_submit
    from coordinator_core.ops.workflow_fire import authority

    state = {"role": "em", "caller": "codex-em"}
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("sess-1", state["role"], {}))
    # The authenticated session and provider the submit requires.
    monkeypatch.setattr(
        engine_ask_submit, "_with_bound_identity",
        lambda params, root: {"session_id": "sess-1", "caller": state["caller"], "cwd": str(root)},
    )
    return state


@pytest.mark.parametrize("caller, backend", [("codex-em", "codex"), ("muse-em", "muse")])
def test_engine_ask_submit_queues_and_stores_the_driver_for_each_backend(tmp_path, principal, caller, backend):
    principal["caller"] = caller
    root = _repo(tmp_path)
    _known_run(root)
    base = {"sizing": SIZING, "session_id": "sess-1", "caller": caller, "cwd": str(root)}
    for extra in ({"after_run": {"run_id": BLOCKER}}, {"after_run": {"run_id": BLOCKER}, "writes": ["pkg/mod.py"]}):
        result = _dispatch({**base, **extra}, root)
        assert result["queued"] is True and result["blockers"] == [{"kind": "run_end", "ref": BLOCKER}]
        assert "run_id" not in result and "fire" not in result
    ((spool_id, header),) = held.held_entries(root)
    assert spool_id == result["spool_id"]
    fire = header["fire"]
    assert fire["backend"] == backend and fire["executor"] == "headless" and fire["caller_session_id"] == "sess-1"
    assert fire["notify_to"] == "sess-1" and fire["start"] is True
    assert fire["principal"] == {"session_id": "sess-1", "role": "em", "grant_verified": False}


def test_engine_ask_submit_overlap_queues_behind_the_live_run(tmp_path, principal):
    root = _repo(tmp_path)
    _live(root)
    result = _dispatch(
        {"sizing": SIZING, "session_id": "sess-1", "caller": "codex-em", "cwd": str(root), "writes": ["pkg/mod.py"]}, root
    )
    assert result["queued"] is True and result["blockers"] == [{"kind": "run_end", "ref": BLOCKER}]
    assert len(held.held_entries(root)) == 1


def test_a_caller_without_queue_authority_is_refused_and_writes_no_entry(tmp_path, principal):
    root = _repo(tmp_path)
    _known_run(root)
    principal["role"] = "worker"
    result = _dispatch(
        {"sizing": SIZING, "session_id": "sess-1", "caller": "codex-em", "cwd": str(root), "after_run": {"run_id": BLOCKER}}, root
    )
    assert result["refused"] == "gate-refused" and "Nothing was queued" in result["reason"]
    assert held.held_entries(root) == [] and record.list_pending(str(root)) == []


def test_fire_false_queues_mint_only_with_no_principal(tmp_path, principal):
    root = _repo(tmp_path)
    _known_run(root)
    principal["role"] = "worker"
    result = _dispatch(
        {"sizing": SIZING, "session_id": "sess-1", "caller": "codex-em", "cwd": str(root), "fire": False,
         "after_run": {"run_id": BLOCKER}}, root,
    )
    assert result["queued"] is True
    ((_, header),) = held.held_entries(root)
    assert header["fire"]["start"] is False and "principal" not in header["fire"]

