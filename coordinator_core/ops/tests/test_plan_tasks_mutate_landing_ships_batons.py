"""plan.tasks.mutate resolve ships the plan's per-plan and roadmap batons once the landed stamp is ok."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from coordinator_core.ops import plan_landing_batons
from coordinator_core.ops.plan_tasks_mutate import _handler
from coordinator_core.ops.tests.test_handoff_correct_body import _AUTHOR_SESSION
from coordinator_core.ops.tests.test_plan_landing_batons import _baton
from coordinator_core.ops.tests.test_plan_tasks_mutate import (
    _PLAN_WITH_CODED_PREFIX_AND_OPEN_TAIL,
    _make_git_repo,
    _seed_plan,
)

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SHA = "0123456789abcdef0123456789abcdef01234567"
PLAN_NAME = "resolve-ships-batons.md"
PLAN_REL = f"docs/plans/{PLAN_NAME}"
PER_PLAN = "state/handoffs/2026-12/resolve-ships-batons.md"
ROADMAP = "state/handoffs/2026-12-02T0000_roadmap-resolve-ships-batons.md"


@pytest.fixture(autouse=True)
def session_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SESSION_ID", _AUTHOR_SESSION)


def _resolve_c3(repo: Path, plan: Path) -> dict:
    return asyncio.run(
        _handler(
            {
                "verb": "resolve",
                "plan_path": str(plan),
                "id": "C3",
                "disposition": "coded",
                "disposition_ref": SHA,
                "disposition_detail": "shipped in this session",
            },
            repo_root=repo / ".git",
        )
    )


def _seeded(tmp_path: Path) -> tuple[Path, Path]:
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, PLAN_NAME, _PLAN_WITH_CODED_PREFIX_AND_OPEN_TAIL)
    _baton(repo, PER_PLAN, plan=PLAN_REL)
    _baton(repo, ROADMAP, plan=PLAN_REL)
    return repo, plan


def test_resolve_that_lands_the_plan_ships_both_batons_at_the_landing_sha(tmp_path: Path) -> None:
    repo, plan = _seeded(tmp_path)

    result = _resolve_c3(repo, plan)

    assert result["exit_code"] == 0, result
    assert result["landed_stamp"] == "ok", result
    assert result["batons_shipped"]["status"] == "ran", result
    assert result["batons_shipped"]["batons"] == sorted([PER_PLAN, ROADMAP])
    for rel in (PER_PLAN, ROADMAP):
        text = (repo / rel).read_text(encoding="utf-8")
        assert "deployment_state: shipped" in text
        assert f"shipped_in: '{SHA[:8]}'" in text


def test_resolve_that_leaves_a_row_open_ships_nothing(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    open_c1 = _PLAN_WITH_CODED_PREFIX_AND_OPEN_TAIL.replace(
        '  disposition: coded\n  disposition_ref: abc1111\n  disposition_detail: "shipped in an earlier session"\n',
        "",
        1,
    )
    assert open_c1 != _PLAN_WITH_CODED_PREFIX_AND_OPEN_TAIL
    plan = _seed_plan(repo, PLAN_NAME, open_c1)
    _baton(repo, PER_PLAN, plan=PLAN_REL)
    before = (repo / PER_PLAN).read_bytes()

    result = asyncio.run(
        _handler(
            {
                "verb": "resolve",
                "plan_path": str(plan),
                "id": "C3",
                "disposition": "coded",
                "disposition_ref": SHA,
                "disposition_detail": "shipped in this session",
            },
            repo_root=repo / ".git",
        )
    )

    assert "batons_shipped" not in result, result
    assert (repo / PER_PLAN).read_bytes() == before


def test_baton_ship_failure_never_fails_the_resolve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, plan = _seeded(tmp_path)

    def _boom(*_a, **_k):
        raise RuntimeError("simulated ship failure")

    monkeypatch.setattr(plan_landing_batons, "ship_landed_plan_batons", _boom)

    result = _resolve_c3(repo, plan)

    assert result["exit_code"] == 0, result
    assert result["landed_stamp"] == "ok", result
    assert result["batons_shipped"]["status"] == "failed", result
    assert "simulated ship failure" in result["batons_shipped"]["detail"]
    assert "deployment_state: shipped" not in (repo / PER_PLAN).read_text(encoding="utf-8")


def test_normalise_depends_on_wraps_strings_and_refuses_other_shapes() -> None:
    from coordinator_core.ops.plan_tasks_mutate import _normalise_depends_on

    task, err = _normalise_depends_on({"depends_on": ["C1", {"chunk": "C2", "gate_kind": "epistemic-premise"}]})
    assert err is None
    assert task["depends_on"] == [
        {"chunk": "C1", "gate_kind": "output-consumption-runtime"},
        {"chunk": "C2", "gate_kind": "epistemic-premise"},
    ]
    for bad in ("", 3, {"note": "no chunk"}):
        _task, err = _normalise_depends_on({"depends_on": [bad]})
        assert err is not None and err["applied"] is False and "depends_on entries" in err["error"]
    assert _normalise_depends_on({"depends_on": "C1"}) == ({"depends_on": "C1"}, None)


def test_live_peer_claims_refuses_live_claimant_and_admits_terminal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
    from coordinator_core.ops.dispatch_emit import path_holders
    from coordinator_core.ops.plan_tasks_mutate import _live_peer_claims

    writes = ["a.py", "b.py"]
    monkeypatch.setattr(path_holders, "held_by", lambda *_a, **_k: {"a.py": ("run-x",), "b.py": ("run-y",)})
    monkeypatch.setattr(
        hrc, "claimant_runs",
        lambda _wt, _own, _w: {"a.py": {"run-x": "executing"}, "b.py": {"run-y": "landed"}},
    )
    assert _live_peer_claims(tmp_path, "run-me", writes) == {"a.py": {"run-x": "executing"}}
    monkeypatch.setattr(hrc, "claimant_runs", lambda _wt, _own, _w: {"b.py": {"run-y": "halted"}})
    assert _live_peer_claims(tmp_path, "run-me", writes) == {}
