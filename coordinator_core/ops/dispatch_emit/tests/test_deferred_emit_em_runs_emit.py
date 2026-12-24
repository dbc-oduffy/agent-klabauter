"""The EM's own process emits and starts its runs: no op-relay agent hop and no deferred-script hand-back remain."""

from __future__ import annotations

import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ops.dispatch_emit import deferred_emit_script as des
from coordinator_core.ops.dispatch_emit.tests.test_deferred_em_context_arrival import (  # noqa: F401 -- fixtures
    SENTINEL,
    _payload,
    repo,
)

pytestmark = pytest.mark.complete

_REMOVED_HOOK_NAMES = (
    "_taken_as_deferred", "_deferred_envelope", "_write_deferred_script", "_write_minted_start_script",
    "_premint_deferred_envelope", "_cold_fire_refire", "_deferred_child_reply", "_MINTED_START_JS",
)
_REMOVED_SCRIPT_NAMES = ("write_deferred_script", "_EMIT_RELAY_JS", "_DEFERRED_JS", "_DEFERRED_START_JS", "_deferral_branch")


def test_neither_module_composes_an_op_relay_agent_leg() -> None:
    for module in (mod, des):
        assert "agentType: 'coordinator:op-relay'" not in Path(inspect.getsourcefile(module)).read_text(encoding="utf-8")


def test_the_relay_and_hand_back_names_are_gone() -> None:
    assert [n for n in _REMOVED_HOOK_NAMES if hasattr(mod, n)] == []
    assert [n for n in _REMOVED_SCRIPT_NAMES if hasattr(des, n)] == []


def test_a_chain_hand_off_is_returned_to_the_em_not_emitted_by_the_script() -> None:
    assert "agent(" not in des._CHAIN_FOLLOW_JS
    assert "chain_handoff" in des._CHAIN_FOLLOW_JS and "run dispatch.emit" in des._CHAIN_FOLLOW_JS


def test_a_fan_child_is_emitted_inline_in_the_em_process(monkeypatch, tmp_path) -> None:
    child = SimpleNamespace(run_id="warp-child-1")
    seen: list = []

    def emit(params: dict, root: Path) -> dict:
        seen.append(params)
        return {"path": (tmp_path / "scratch" / "warp" / "warp-child-1.workflow.mjs").as_posix(), "run_id": "warp-child-1", "fire_args": {"k": 1}}

    monkeypatch.setattr(mod, "_default_emit", emit)
    reply = mod._emit_child_reply(tmp_path, child, {"ask": "x"})
    assert seen == [{"ask": "x"}]
    assert reply == {"path": "scratch/warp/warp-child-1.workflow.mjs", "run_id": "warp-child-1", "fire_args": {"k": 1}}
    assert not list(tmp_path.rglob("defer-*"))


def test_a_refused_or_raising_fan_child_emit_names_the_run(monkeypatch, tmp_path) -> None:
    child = SimpleNamespace(run_id="warp-child-2")

    def boom(params: dict, root: Path) -> dict:
        raise RuntimeError("emit refused")

    monkeypatch.setattr(mod, "_default_emit", boom)
    assert "warp-child-2" in mod._emit_child_reply(tmp_path, child, {})["error"]
    monkeypatch.setattr(mod, "_default_emit", lambda params, root: {"error": "no script"})
    assert "warp-child-2" in mod._emit_child_reply(tmp_path, child, {})["error"]


def test_several_minted_runs_are_allowed_onto_a_notice_naming_the_minted_op(monkeypatch, tmp_path) -> None:
    import time

    monkeypatch.setattr(mod, "_unminted_tail", lambda call, ids: "")
    monkeypatch.setattr(mod, "_in_release", lambda: False)
    monkeypatch.setattr(mod, "_halted_past_minted", lambda root, ids: [])
    monkeypatch.setattr(mod, "_reader_holding_runs", lambda root, ids: [])
    envelope = mod._minted_start_envelope(tmp_path, ["warp-a-1", "warp-b-2"], time.monotonic() + 1.0)
    hso = envelope["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    reason = hso["permissionDecisionReason"]
    assert mod._MINTED_OP in reason and "warp-a-1, warp-b-2" in reason and "Do not re-submit" in reason
    notice = Path(hso["updatedInput"]["scriptPath"])
    assert notice.name.startswith("minted-notice-") and list((tmp_path / "scratch" / "warp").glob("*.mjs")) == [notice]
    body = notice.read_text(encoding="utf-8")
    assert '"warp-a-1", "warp-b-2"' in body and "agent(" not in body


def test_the_hook_emits_inline_and_names_the_minted_run(repo):
    seen: list[dict] = []

    def emit(params, _root):
        seen.append(params)
        return {"ok": True, "path": "scratch/x.mjs", "run_id": "ask-20261106T000000-aaaaaa", "fire_args": {}}

    env = mod.evaluate(_payload(repo, {"ask": "build it", "source": "relayed", "em_context": SENTINEL}), emit=emit)
    assert seen, "the hook never ran the emit in the EM process"
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow" and hso["updatedInput"]["scriptPath"] == "scratch/x.mjs"
    assert not list((repo / "scratch" / "warp").glob("defer-*.workflow.mjs"))


def test_no_relay_block_or_deferred_wrapper_writer_survives():
    for name in ("_DEFERRED_JS", "_DEFERRED_START_JS", "_EMIT_RELAY_JS", "write_deferred_script", "_spill_long_brief"):
        assert not hasattr(des, name), name
    assert not hasattr(mod, "_taken_as_deferred")
    assert "coordinator:op-relay" not in open(des.__file__, encoding="utf-8").read()
