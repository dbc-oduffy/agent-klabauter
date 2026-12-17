"""A run the timed-out C door submission minted is owed a launch by the drain: the session was told SPOOLED and holds none."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.agent_pipe import bridge
from coordinator_core.ask_spool import drain, record
from coordinator_core.ask_spool.tests.test_drain import Engine, _payload, _write_submission
from coordinator_core.ops.workflow_fire import native_route

DOOR = "coordinator-door: engine gave no answer in time"
RUN_A = "ask-20261217T125528-7ef11c"
RUN_B = "ask-20261217T125528-4a97c3"
PARENT = "scratch/warp/ask-parent-20261217T125528-aaaaaa.launcher.workflow.mjs"


def _spool_door(root: Path, reason: str = DOOR, tuid: str = "tuD", session: str = "sess1") -> str:
    spool_id, created = record.spool_ask(
        str(root), _payload(tuid, session), session_id=session, tool_use_id=tuid, reason=reason, spooled_at=time.time() - 60
    )
    assert created
    return spool_id


def _minted_two_ask(root: Path, tuid: str = "tuD", launcher: bool = True) -> None:
    """The shape the witnesses left: the timed-out evaluation minted two runs, one submission names the entry."""
    scratch = root / "scratch" / "warp"
    scratch.mkdir(parents=True, exist_ok=True)
    for run in (RUN_A, RUN_B):
        (scratch / f"{run}.workflow.mjs").write_text("// run\n", encoding="utf-8")
    if launcher:
        (root / PARENT).write_text("// parent launcher\n", encoding="utf-8")
    _write_submission(root, RUN_A, session_id="sess1", tool_use_id=tuid, script_path=PARENT if launcher else None)
    _write_submission(root, RUN_B, session_id="sess1", tool_use_id=None)


class _Fires:
    def __init__(self) -> None:
        self.calls: list = []

    def __call__(self, root, run_id, **kw):
        self.calls.append((run_id, kw.get("script")))
        return {"fire_id": f"fire-{len(self.calls)}"}


def _route(monkeypatch, kind: str) -> None:
    route = native_route.NativeRoute(kind, "claude", "test")
    monkeypatch.setattr(drain, "_spool_route", lambda header: (route, "peer" if kind == native_route.NATIVE else None))


def _minted(root: Path, sid: str) -> dict:
    return record.read_entry(record.entry_path(str(root), sid, record.MINTED_SUFFIX))[0]


def test_a_door_timeout_two_ask_entry_is_fired_once_with_the_parent_launcher(tmp_path, monkeypatch):
    _route(monkeypatch, native_route.HEADLESS)
    sid = _spool_door(tmp_path)
    _minted_two_ask(tmp_path)
    fires = _Fires()
    engine = Engine(tmp_path)
    drain.run(str(tmp_path), evaluate=engine, fire=fires)
    header = _minted(tmp_path, sid)
    assert engine.calls == 0 and header["run_id"] == RUN_A and header["minted_here"] is True
    assert header["script_path"] == PARENT and header["fired"] == "fire-1"
    assert [(run, Path(str(script)).name) for run, script in fires.calls] == [(RUN_A, Path(PARENT).name)]
    drain.run(str(tmp_path), evaluate=engine, fire=fires)
    assert len(fires.calls) == 1


def test_a_door_timeout_entry_on_the_native_route_is_handed_off_once(tmp_path, monkeypatch):
    _route(monkeypatch, native_route.NATIVE)
    handoffs: list = []

    def handoff(run_id, script_path, args, notify_to):
        handoffs.append((run_id, script_path, notify_to))
        return bridge.Delivery("delivered", None, bridge.make_message("workflow.fire", "peer", "x"))

    monkeypatch.setattr(native_route, "handoff_notice", handoff)
    sid = _spool_door(tmp_path)
    _minted_two_ask(tmp_path)
    fires = _Fires()
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), fire=fires)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), fire=fires)
    assert fires.calls == [] and len(handoffs) == 1
    assert handoffs[0][0] == RUN_A and handoffs[0][1] == PARENT and handoffs[0][2] == "peer"
    assert _minted(tmp_path, sid)["fired"] == f"native-handoff:{RUN_A}"


def test_a_single_ask_door_timeout_entry_fires_the_run_script(tmp_path, monkeypatch):
    _route(monkeypatch, native_route.HEADLESS)
    sid = _spool_door(tmp_path)
    _minted_two_ask(tmp_path, launcher=False)
    fires = _Fires()
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), fire=fires)
    assert fires.calls == [(RUN_A, None)] and "script_path" not in _minted(tmp_path, sid)


def test_a_run_already_started_by_hand_is_not_fired(tmp_path, monkeypatch):
    _route(monkeypatch, native_route.HEADLESS)
    sid = _spool_door(tmp_path)
    _minted_two_ask(tmp_path)
    (tmp_path / "state" / "warp" / RUN_A).mkdir(parents=True)
    (tmp_path / "state" / "warp" / RUN_A / "run-stage.json").write_text(json.dumps({"stage": "staged"}), encoding="utf-8")
    fires = _Fires()
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), fire=fires)
    assert fires.calls == [] and not _minted(tmp_path, sid).get("minted_here")


@pytest.mark.parametrize("reason", ["engine_unreachable", "hook-reply: minted"])
def test_any_other_reason_keeps_the_run_unfired(tmp_path, monkeypatch, reason):
    _route(monkeypatch, native_route.HEADLESS)
    sid = _spool_door(tmp_path, reason=reason)
    _minted_two_ask(tmp_path)
    fires = _Fires()
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), fire=fires)
    assert fires.calls == [] and not _minted(tmp_path, sid).get("minted_here")


def test_a_door_entry_whose_submission_names_another_tool_use_is_not_fired(tmp_path, monkeypatch):
    _route(monkeypatch, native_route.HEADLESS)
    _spool_door(tmp_path, tuid="tuD")
    _minted_two_ask(tmp_path, tuid="other")
    fires = _Fires()
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), fire=fires)
    assert RUN_A not in [run for run, _ in fires.calls]
