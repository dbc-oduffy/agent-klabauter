"""One Edit check asks each session-wide question once; the next check asks them all again."""

from __future__ import annotations

import collections
import json
import sys
from pathlib import Path

import pytest

from coordinator_core import warp_live
from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import _em_write_budget as leaf
from coordinator_core.hooks import flag_em_poll_in_flight as fl
from coordinator_core.hooks import nudge_em_code_dispatch as mod
from coordinator_core.session import engine_route_state
from coordinator_core.write_guards import nudge_em_code_dispatch as guard

SID = "sess-shared-lookups"
OWNED = "pkg/mod.py"


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "state" / "handoffs").mkdir(parents=True)
    for target in (mod, leaf):
        monkeypatch.setattr(target, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: True)
    monkeypatch.setattr(fl, "session_workflow_run_ids", lambda sid: [])
    return repo


def _payload(root: Path) -> dict:
    return {"tool_name": "Edit", "session_id": SID, "cwd": str(root),
            "tool_input": {"file_path": str(root / OWNED), "old_string": "a = 1\n", "new_string": "a = f(1, b=2)\n"}}


def _count(monkeypatch, counts, owner, name, caller=None, key=lambda args: None):
    real = getattr(owner, name)

    def counted(*args, **kwargs):
        if caller is None or sys._getframe(1).f_code.co_name == caller:
            counts[(name, key(args))] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, counted)


def _computations(counts, name) -> list:
    return [n for (counted, _key), n in counts.items() if counted == name]


def test_one_check_computes_each_session_lookup_once_and_the_next_check_again(root, monkeypatch) -> None:
    counts: collections.Counter = collections.Counter()
    _count(monkeypatch, counts, engine_route_state, "_prove_non_em_worker")
    # One `session_records` read per `live_run_for_session` computation.
    _count(monkeypatch, counts, warp_live._run_token, "session_records", "live_run_for_session",
           key=lambda args: (str(args[0]), args[1]))
    _count(monkeypatch, counts, fl, "session_workflow_run_ids", "_live_launches")
    names = ("_prove_non_em_worker", "session_records", "session_workflow_run_ids")

    guard.check(_payload(root))
    first = {name: _computations(counts, name) for name in names}
    assert first["_prove_non_em_worker"] == [1]
    assert first["session_records"] and set(first["session_records"]) == {1}
    assert first["session_workflow_run_ids"] == [1]

    guard.check(_payload(root))
    assert {name: _computations(counts, name) for name in names} == {
        name: [2 * n for n in first[name]] for name in names}


def test_a_run_started_between_two_checks_is_seen(root, monkeypatch) -> None:
    before = guard.check(_payload(root))
    assert "workflow.revise" not in json.dumps(before)

    run_dir = root / "state" / "warp" / "run-1"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C1", "writes": [OWNED]}], "doc_writes": []}), encoding="utf-8")
    monkeypatch.setattr(fl, "session_workflow_run_ids", lambda sid: ["run-1"])

    after = guard.check(_payload(root))
    assert "workflow.revise" in json.dumps(after)


def test_scoped_live_launches_returns_copies(root, monkeypatch) -> None:
    run_dir = root / "state" / "warp" / "run-1"
    run_dir.mkdir(parents=True)
    monkeypatch.setattr(fl, "session_workflow_run_ids", lambda sid: ["run-1"])
    with warp_live.listing_scope():
        live, carries = _em_post_fire._live_launches(SID, str(root))
        assert live == ["run-1"]
        live.clear()
        carries.append("x")
        assert _em_post_fire._live_launches(SID, str(root)) == (["run-1"], [])


@pytest.mark.parametrize("failing", ["native_live_run_ids", "native_session_route_phase"])
def test_a_swallowed_lookup_error_is_not_shared(root, monkeypatch, failing) -> None:
    calls = []

    def boom(*args, **kwargs):
        calls.append(1)
        raise OSError("transient")

    monkeypatch.setattr(engine_route_state, failing, boom)
    with warp_live.listing_scope():
        _em_post_fire._live_launches(SID, str(root))
        _em_post_fire._live_launches(SID, str(root))
    assert len(calls) == 2


def test_a_scan_past_its_deadline_is_not_shared(root, monkeypatch) -> None:
    asked = []
    monkeypatch.setattr(fl, "session_workflow_run_ids", lambda sid: asked.append(1) or [])
    monkeypatch.setattr(_em_post_fire, "SCAN_BUDGET_S", -1.0)
    with warp_live.listing_scope():
        _em_post_fire._live_launches(SID, str(root))
        _em_post_fire._live_launches(SID, str(root))
    assert len(asked) == 2
