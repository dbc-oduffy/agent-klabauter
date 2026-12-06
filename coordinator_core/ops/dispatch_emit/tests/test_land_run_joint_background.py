"""Joint mode of dispatch.land_run: replies at once with a receipt; the detached worker lands and settles it."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import joint_land_background as bg
from coordinator_core.ops.dispatch_emit import joint_land_receipt as jlr
from coordinator_core.ops.dispatch_emit import joint_leg_verdict as jlv
from coordinator_core.ops.dispatch_emit import land_run_joint as joint

A = "ask-20261121T100000-aaaaaa"
B = "ask-20261121T101000-bbbbbb"
SHA = "a" * 40


class Spawns:
    def __init__(self, ok: bool = True) -> None:
        self.calls: list = []
        self.ok = ok

    def __call__(self, root: Path, ids: list) -> bool:
        self.calls.append(list(ids))
        return self.ok


@pytest.fixture
def spawns(monkeypatch):
    spawn = Spawns()
    monkeypatch.setattr(jlr, "_default_spawn", spawn)
    monkeypatch.setattr(joint, "confirm_cycle", lambda root, ids: True)
    return spawn


def _land(root: Path, ids: list) -> dict:
    return joint.land(root, root, {"joint": ids})


def _worker(monkeypatch, replies: list) -> list:
    asked: list = []

    def fake_now(worktree_root, repo_root, params):
        asked.append(list(params["joint"]))
        return replies[min(len(asked), len(replies)) - 1]

    monkeypatch.setattr(joint, "land_now", fake_now)
    monkeypatch.setattr(jlv, "inflight_held", lambda root, ids: False)
    monkeypatch.setattr(joint, "current_leg_key", lambda root, ids: ("key-1", None))
    return asked


def test_the_call_replies_at_once_with_a_receipt_and_spawns_one_worker(tmp_path, spawns):
    reply = _land(tmp_path, [B, A])
    assert reply["status"] == "joint-land-started" and reply["committed"] is False and reply["joint"] == [A, B]
    assert Path(reply["receipt"]) == jlr.receipt_path(tmp_path, [A, B])
    assert A in reply["remedy"] and "dispatch.land_run" in reply["remedy"]
    assert spawns.calls == [[A, B]]


def test_an_identical_second_call_returns_the_receipt_and_spawns_nothing(tmp_path, spawns):
    first = _land(tmp_path, [A, B])
    again = _land(tmp_path, [B, A])
    assert again["receipt"] == first["receipt"] and again["status"] == "joint-land-started"
    assert len(spawns.calls) == 1


def test_malformed_ids_and_a_non_cycle_refuse_typed_with_no_receipt_and_no_spawn(tmp_path, spawns, monkeypatch):
    for ids in (None, [A], [A, "../x"]):
        reply = joint.land(tmp_path, tmp_path, {"joint": ids})
        assert reply["refused"] == joint.REFUSED_IDS and reply["committed"] is False
    monkeypatch.setattr(joint, "confirm_cycle", lambda root, ids: False)
    reply = _land(tmp_path, [A, B])
    assert reply["refused"] == joint.REFUSED_NOT_CYCLE and reply["committed"] is False
    assert spawns.calls == [] and jlr.read(tmp_path, [A, B]) is None


def test_the_worker_lands_writes_the_receipt_and_the_next_call_replies_landed_without_a_spawn(tmp_path, spawns, monkeypatch):
    _land(tmp_path, [A, B])
    asked = _worker(monkeypatch, [{"committed": True, "sha": SHA, "joint": [A, B], "landed": [A, B], "paths": ["a.py"]}])
    receipt = bg.run(tmp_path, [B, A])
    assert receipt["status"] == jlr.LANDED and receipt["sha"] == SHA and asked == [[A, B]]
    assert not jlr.held(tmp_path, [A, B])
    reply = _land(tmp_path, [A, B])
    assert reply["status"] == "landed" and reply["committed"] is True and reply["sha"] == SHA
    assert len(spawns.calls) == 1


def test_an_awaiting_reply_is_waited_out_and_the_landing_asked_again_never_terminal(tmp_path, spawns, monkeypatch):
    _land(tmp_path, [A, B])
    asked = _worker(monkeypatch, [{"committed": False, "awaiting": "joint-test-leg"}, {"committed": True, "sha": SHA}])
    receipt = bg.run(tmp_path, [A, B], sleep=lambda s: None)
    assert asked == [[A, B], [A, B]] and receipt["status"] == jlr.LANDED and receipt["sha"] == SHA


def test_a_leg_that_never_settles_refuses_inconclusive_after_the_bounded_rounds(tmp_path, spawns, monkeypatch):
    _land(tmp_path, [A, B])
    asked = _worker(monkeypatch, [{"committed": False, "awaiting": "joint-test-leg"}])
    receipt = bg.run(tmp_path, [A, B], sleep=lambda s: None)
    assert len(asked) == bg.MAX_ROUNDS
    assert receipt["status"] == jlr.REFUSED and receipt["refused"] == joint.REFUSED_LEG_INCONCLUSIVE


def test_a_held_leg_past_the_deadline_refuses_without_asking_again(tmp_path, spawns, monkeypatch):
    _land(tmp_path, [A, B])
    asked = _worker(monkeypatch, [{"committed": False, "awaiting": "joint-test-leg"}])
    monkeypatch.setattr(jlv, "inflight_held", lambda root, ids: True)
    ticks = iter(range(0, 100000, 4000))
    receipt = bg.run(tmp_path, [A, B], sleep=lambda s: None, clock=lambda: next(ticks))
    assert len(asked) == 1 and receipt["status"] == jlr.REFUSED


def test_a_refused_landing_leaves_a_refused_receipt_with_the_reason_and_the_halt_stays_open(tmp_path, spawns, monkeypatch):
    _land(tmp_path, [A, B])
    _worker(monkeypatch, [{"committed": False, "sha": None, "error": "joint test leg red: boom", "refused": joint.REFUSED_LEG_RED}])
    receipt = bg.run(tmp_path, [A, B])
    assert receipt["status"] == jlr.REFUSED and receipt["reason"] == "joint test leg red: boom"
    assert receipt["refused"] == joint.REFUSED_LEG_RED and receipt["leg_key"] == "key-1"
    reply = _land(tmp_path, [A, B])
    assert reply["status"] == "refused" and reply["committed"] is False and reply["refused"] == joint.REFUSED_LEG_RED
    assert "boom" in reply["error"]


def test_a_refused_receipt_is_retried_only_once_the_leg_key_changed(tmp_path, spawns, monkeypatch):
    _land(tmp_path, [A, B])
    _worker(monkeypatch, [{"committed": False, "error": "red", "refused": joint.REFUSED_LEG_RED}])
    bg.run(tmp_path, [A, B])
    assert _land(tmp_path, [A, B])["status"] == "refused" and len(spawns.calls) == 1
    monkeypatch.setattr(joint, "current_leg_key", lambda root, ids: ("key-2", None))
    reply = _land(tmp_path, [A, B])
    assert reply["status"] == "joint-land-started" and len(spawns.calls) == 2


def test_a_worker_that_raises_still_writes_a_refused_receipt_and_releases_the_marker(tmp_path, spawns, monkeypatch):
    _land(tmp_path, [A, B])

    def boom(*args, **kwargs):
        raise RuntimeError("kaput")

    monkeypatch.setattr(joint, "land_now", boom)
    monkeypatch.setattr(jlv, "inflight_held", lambda root, ids: False)
    receipt = bg.run(tmp_path, [A, B])
    assert receipt["status"] == jlr.REFUSED and "kaput" in receipt["reason"]
    assert not jlr._marker_path(tmp_path, [A, B]).exists()


def test_a_commit_with_nothing_to_commit_lands_the_receipt_with_no_sha(tmp_path, spawns, monkeypatch):
    _land(tmp_path, [A, B])
    _worker(monkeypatch, [{"committed": False, "sha": None, "nothing_to_commit": True, "joint": [A, B]}])
    receipt = bg.run(tmp_path, [A, B])
    assert receipt["status"] == jlr.LANDED and receipt["sha"] is None
    reply = _land(tmp_path, [A, B])
    assert reply["status"] == "landed" and reply["committed"] is False
