"""Counts, not wall time, for one write-guard evaluation: one discovery listing, one live-run computation, the
same guards in the same order, for an EM edit and a worker edit (`agent_id`, `deny_only`)."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import warp_live
from coordinator_core.host_hooks import tool_policy
from coordinator_core.write_guards import engine

_SESSION = "sess-write-chain-cost"


def _payload(tmp_path: Path, **extra) -> dict:
    payload = {
        "tool_name": "Edit",
        "tool_input": {"file_path": str(tmp_path / "a.py"), "old_string": "x = 1", "new_string": "x = 2"},
        "session_id": _SESSION,
        "cwd": str(tmp_path),
    }
    payload.update(extra)
    return payload


@pytest.fixture
def computed(monkeypatch: pytest.MonkeyPatch) -> list:
    """One entry per underlying `live_run_for_session` computation."""
    calls: list = []
    monkeypatch.setattr(warp_live._run_token, "session_records", lambda root, session_id: calls.append(1) or [])
    monkeypatch.setattr(engine, "_record_advisory_fire", lambda *a, **k: None)
    return calls


def _fake_guards(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list:
    ran: list = []

    def _guard(name: str, cls: str, priority: int, answer=None):
        def _check(payload):
            ran.append(name)
            warp_live.live_run_for_session(tmp_path, _SESSION)
            return answer

        return engine._Guard(name, cls, ["Edit", "Write"], priority, _check)

    advice = {"hookSpecificOutput": {"additionalContext": "advice"}}
    guards = [
        _guard("late-advisory", "advisory", 20, advice),
        _guard("destructive-rm", "hard-deny", 10),
        _guard("unregistered-hard", "hard-deny", 5),
        _guard("early-advisory", "advisory", 1),
    ]
    monkeypatch.setattr(engine, "_discover_guards", lambda: (guards, []))
    return ran


@pytest.mark.parametrize(
    "extra, deny_only, order, verdict",
    [
        ({}, False, ["unregistered-hard", "destructive-rm", "early-advisory", "late-advisory"],
         [{"hookSpecificOutput": {"additionalContext": "advice"}}]),
        ({"agent_id": "a0123456789abcdef"}, True, ["destructive-rm"], []),
    ],
    ids=["em", "worker"],
)
def test_one_live_run_computation_and_the_same_guards_per_evaluate(
    tmp_path, monkeypatch, computed, extra, deny_only, order, verdict
) -> None:
    ran = _fake_guards(monkeypatch, tmp_path)

    out = engine.evaluate(_payload(tmp_path, **extra), aggregate=True, deny_only=deny_only)

    assert ran == order
    assert out == verdict
    assert len(computed) == 1


def test_each_evaluate_computes_afresh(tmp_path, monkeypatch, computed) -> None:
    _fake_guards(monkeypatch, tmp_path)

    engine.evaluate(_payload(tmp_path))
    engine.evaluate(_payload(tmp_path))

    assert len(computed) == 2
    assert warp_live._LISTING_SCOPE.get() is None


def test_apply_patch_shares_one_computation_across_its_events(tmp_path, monkeypatch, computed) -> None:
    ran = _fake_guards(monkeypatch, tmp_path)
    patch = "*** Begin Patch\n*** Add File: a.py\n+x\n*** Add File: b.py\n+y\n*** End Patch\n"

    tool_policy.evaluate({"tool_name": "apply_patch", "tool_input": {"command": patch},
                          "session_id": _SESSION, "cwd": str(tmp_path)})

    assert ran.count("destructive-rm") == 2
    assert len(computed) == 1


@pytest.mark.parametrize(
    "extra, deny_only", [({}, False), ({"agent_id": "a0123456789abcdef"}, True)], ids=["em", "worker"]
)
def test_one_discovery_listing_per_evaluate_over_the_shipped_guards(
    tmp_path, monkeypatch, extra, deny_only
) -> None:
    listings: list = []
    ran: list = []
    real_iter = engine.pkgutil.iter_modules
    monkeypatch.setattr(engine.pkgutil, "iter_modules", lambda path: listings.append(1) or real_iter(path))
    monkeypatch.setattr(engine, "_run_check", lambda guard, payload: ran.append((guard.cls, guard.priority)))

    engine.evaluate(_payload(tmp_path, **extra), aggregate=True, deny_only=deny_only)

    assert len(listings) == 1
    assert ran == sorted(ran, key=lambda pair: (pair[0] != "hard-deny", pair[1]))
    assert ran
