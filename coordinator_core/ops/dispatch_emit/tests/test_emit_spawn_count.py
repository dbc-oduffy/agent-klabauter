"""Exact-equality spawn count for `dispatch.emit`'s plan route.

The ignore check over the run's declared writes is answered in process, and the host
commit-trailer read parses the git config files; neither starts a process. The figure is read
from the budget manifest, never chosen here.
"""

from __future__ import annotations

import pytest

from coordinator_core.benchmarks.budget import load_manifest
from coordinator_core.benchmarks.spawn_counter import _count_spawns_attributed
from coordinator_core.ops.dispatch_emit.op import _dispatch_emit
from coordinator_core.ops.dispatch_emit.tests.test_op import _write_fixture_plan
from pathlib import Path

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


def _budget() -> dict:
    return load_manifest()["overrides"]["dispatch.emit"]["spawn_count_budget"]


def test_plan_route_spawns_exactly_the_budgeted_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "out" / "emitted.mjs"
    output_path.parent.mkdir()

    with _count_spawns_attributed(monkeypatch) as spawns:
        result = _dispatch_emit({"plan_path": str(plan_path), "output_path": str(output_path)})

    assert result["ok"] is True, result
    assert len(spawns) == _budget()["plan_route_gitignore_filter"], [s.argv for s in spawns]


def test_review_only_route_spawns_exactly_the_budgeted_terminal_pin(tmp_path: Path, tmp_path_factory, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit.emit import emit_script
    from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
    from coordinator_core.ops.dispatch_emit.tests.test_review_only_emit import _real_repo

    repo, base, _ = _real_repo(tmp_path, tmp_path_factory)

    with _count_spawns_attributed(monkeypatch) as spawns:
        emit_script(
            repo / "p.md",
            repo_root=repo,
            review_only_rows=frozenset({"C1"}),
            run_base_sha=base,
            review_roster_fragment=REVIEW_KW["review_roster_fragment"],
            review_stage_schemas=REVIEW_KW["review_stage_schemas"],
        )

    pin = [s for s in spawns if "check-ignore" not in s.argv]
    assert len(pin) == _budget()["review_only_terminal_pin"], [s.argv for s in spawns]
    assert len(spawns) - len(pin) == _budget()["plan_route_gitignore_filter"]
    assert all(s.origin == "run_git" for s in spawns)
    assert [s.argv[1:3] for s in pin] == [("-c", "gc.auto=0")] * 2, [s.argv for s in pin]
    assert [s.argv[3] for s in pin] == ["rev-parse", "merge-base"], [s.argv for s in pin]
