"""dispatch.fire_next_sibling: the split continuation fires the next unfired released sibling."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c
from coordinator_core.ops.dispatch_emit import fire_next_sibling as fns
from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused
from coordinator_core.ops.dispatch_emit.tests.test_sibling_status import PARENT, _run, _seed
import pytest

from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401

IDENT = {"session_id": "11111111-2222-3333-4444-555555555555", "caller": "codex-em", "backend": "codex"}


class _Recorder:
    """Fake submit/fire legs: capture every call, answer like the real doors."""

    def __init__(self):
        self.submit_calls = []
        self.fire_calls = []

    def submit(self, **kwargs):
        self.submit_calls.append(kwargs)
        return {"script_path": "/repo/scratch/warp/s.js", "sha256": "a" * 64, "run_id": "B"}

    def fire(self, fire_params, cwd):
        self.fire_calls.append((fire_params, cwd))
        return {"fire_id": "fire-1", "run_id": "B"}


def test_fires_exactly_the_ready_sibling_and_returns_its_ids(tmp_path, monkeypatch):
    _seed(tmp_path, [_run("A"), _run("B", ["A"], c.STATUS_AFTER)], {"A": c.STATUS_LANDED})
    rec = _Recorder()
    monkeypatch.setattr(fns, "_submit_leg", rec.submit)
    monkeypatch.setattr(fns, "_fire_leg", rec.fire)
    out = fns._handler({**IDENT, "parent_id": PARENT}, tmp_path)
    assert out["exit_code"] == 0 and out["applied"] is True
    assert out["run_id"] == "B" and out["fire_id"] == "fire-1"
    assert out["sizing"] == "state/sizings/B.yaml"
    assert [c["sizing"] for c in rec.submit_calls] == ["state/sizings/B.yaml"]
    assert rec.submit_calls[0]["session_id"] == IDENT["session_id"]
    assert rec.fire_calls and rec.fire_calls[0][0]["script_path"] == "/repo/scratch/warp/s.js"
    assert rec.fire_calls[0][0]["caller_session_id"] == IDENT["session_id"]


def test_run_id_resolves_the_parent_and_fires_the_same_sibling(tmp_path, monkeypatch):
    _seed(tmp_path, [_run("A"), _run("B", ["A"], c.STATUS_AFTER)], {"A": c.STATUS_LANDED})
    rec = _Recorder()
    monkeypatch.setattr(fns, "_submit_leg", rec.submit)
    monkeypatch.setattr(fns, "_fire_leg", rec.fire)
    out = fns._handler({**IDENT, "run_id": "B"}, tmp_path)
    assert out["exit_code"] == 0 and out["applied"] is True and out["run_id"] == "B"


def test_all_siblings_landed_applies_nothing(tmp_path, monkeypatch):
    _seed(tmp_path, [_run("A"), _run("B", ["A"], c.STATUS_AFTER)], {"A": c.STATUS_LANDED, "B": c.STATUS_LANDED})
    monkeypatch.setattr(fns, "_submit_leg", lambda **kw: pytest.fail("nothing must be submitted"))
    monkeypatch.setattr(fns, "_fire_leg", lambda *a: pytest.fail("nothing must be fired"))
    out = fns._handler({**IDENT, "parent_id": PARENT}, tmp_path)
    assert out["exit_code"] == 0 and out["applied"] is False
    assert out["reason"] == "no released sibling to fire"
    assert out["siblings"] == [
        {"run_id": "A", "label": "A", "status": "landed"},
        {"run_id": "B", "label": "B", "status": "landed"},
    ]
    assert out["blocked"] == []


def test_blocked_sibling_returns_the_blocked_view(tmp_path, monkeypatch):
    runs = [_run("A"), _run("C", ["A"], c.STATUS_AFTER)]
    _seed(tmp_path, runs, {"A": "halted"})
    monkeypatch.setattr(fns, "_submit_leg", lambda **kw: pytest.fail("nothing must be submitted"))
    out = fns._handler({**IDENT, "parent_id": PARENT}, tmp_path)
    assert out["exit_code"] == 0 and out["applied"] is False
    assert out["reason"] == "no released sibling to fire"
    assert out["blocked"] == [{"run_id": "C", "slice_sizing": "state/sizings/C.yaml"}]


def test_submit_refusal_and_fire_without_a_handle_are_reported(tmp_path, monkeypatch):
    _seed(tmp_path, [_run("A"), _run("B", ["A"], c.STATUS_AFTER)], {"A": c.STATUS_LANDED})
    monkeypatch.setattr(
        fns, "_submit_leg",
        lambda **kw: {"refused": "SizingFireRefused", "reason": "split: the bundle resolves to sibling runs, not one"},
    )
    out = fns._handler({**IDENT, "parent_id": PARENT}, tmp_path)
    assert out["exit_code"] == 1 and out["applied"] is False
    assert "SizingFireRefused" in out["error"] and "sibling runs" in out["error"]

    monkeypatch.setattr(
        fns, "_submit_leg",
        lambda **kw: {"script_path": "/repo/scratch/warp/s.js", "sha256": "a" * 64, "run_id": "B"},
    )
    monkeypatch.setattr(fns, "_fire_leg", lambda fire_params, cwd: {"run_id": "B"})
    out = fns._handler({**IDENT, "parent_id": PARENT}, tmp_path)
    assert out["exit_code"] == 1 and out["applied"] is False
    assert "no fire_id" in out["error"]


def test_unknown_and_unsafe_ids_refuse(tmp_path):
    _seed(tmp_path, [_run("A"), _run("B", ["A"])], {"A": "landed"})
    for bad in ({}, {"parent_id": "nope"}, {"run_id": "nope"}, {"run_id": "../x"}, {**IDENT, "parent_id": PARENT, "run_id": "A"}):
        assert fns.fire_next_sibling(bad, tmp_path)["exit_code"] == 1


def test_missing_identity_refuses_naming_every_missing_field(tmp_path, monkeypatch):
    from coordinator_core.session import caller_env

    monkeypatch.setattr(caller_env, "effective_caller_env", lambda: {})
    _seed(tmp_path, [_run("A"), _run("B", ["A"], c.STATUS_AFTER)], {"A": c.STATUS_LANDED})
    monkeypatch.setattr(fns, "_submit_leg", lambda **kw: pytest.fail("nothing must be submitted"))
    out = fns._handler({"parent_id": PARENT}, tmp_path)
    assert out["exit_code"] == 1 and out["applied"] is False
    for field in ("session_id", "caller", "backend"):
        assert field in out["error"]


def test_split_halt_refusal_names_the_continuation_route(repo):  # noqa: F811
    from coordinator_core.ops.dispatch_emit.ask_gate import gate
    from coordinator_core.ops.dispatch_emit.op import _gate_sizing_at_emit

    _put(repo, tshirt="XL", route="pm-decision", mode="ceo", xl_exit="split")
    verdict = gate(repo, REL)
    assert verdict.arm is None and verdict.halt["kind"] == "split"
    with pytest.raises(SizingFireRefused) as exc:
        _gate_sizing_at_emit(repo, REL, ["docs/fixture.md"])
    assert any("dispatch.fire_next_sibling" in field for field in exc.value.fields)
    assert "dispatch.fire_next_sibling" in str(exc.value)
