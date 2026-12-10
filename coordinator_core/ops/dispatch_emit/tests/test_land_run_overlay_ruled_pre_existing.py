"""A red clean-overlay whose every failing id is ruled pre_existing on the run lands advisory; any unruled id refuses."""

from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import measured_rev as mr
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_resume_e2e import RUN2, halted  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _no_spawn
from coordinator_core.ops.dispatch_emit.tests.test_land_run_foreign_dirt_in_reach_e2e import (
    FIXTURE,
    LANDING,
    _VERDICT,
    _track_fixture,
)
from coordinator_core.ops.dispatch_emit.tests.test_ledger_remaining_leg_footprint_fence import _terminal_with
from coordinator_core.ops.dispatch_emit.tests.test_reverify_measures_landing_tree_e2e import _stage

FAILED = "t/test_a.py::test_one"
ERRORED = "t/test_b.py::test_two"
UNRULED = "t/test_c.py::test_three"


def _rule(root, *nodeids) -> None:
    run_dir = rl.run_dir(root, RUN2)
    run_dir.mkdir(parents=True, exist_ok=True)
    rows = [json.dumps({"nodeid": n, "reason": "red at clean HEAD", "at": "2026-12-10T00:00:00Z"}) for n in nodeids]
    (run_dir / "pre_existing_ruled.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")


def _land_red(halted, failing, ruled):  # noqa: F811
    _track_fixture(halted)
    resume, token = _stage(halted)
    measured = mr.measured_rev(RUN2, LANDING, repo_root=halted)
    cov.write_verdict(
        halted, RUN2, measured,
        cov.OverlayVerdict("red", "boom", ("t/x.py",), failing=tuple(failing), argv=("pytest t/x.py",)),
    )
    _rule(halted, *ruled)
    _write(halted, FIXTURE, '{"a": 9, "dirty": true}\n')
    return _terminal_with(halted, token, resume, _VERDICT)


def test_a_red_overlay_whose_every_failing_id_including_an_error_is_ruled_lands_with_the_trailer(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)

    result = _land_red(halted, [FAILED, ERRORED], [FAILED, ERRORED])

    assert result["committed"] is True, result
    assert result.get("refused") != "verify-overlay-red", result
    assert "ruled pre_existing" in result["clean_overlay_verify"]["advisory"]
    assert "Overlay: pre_existing" in _git(halted, "log", "-1", "--format=%B")


def test_one_unruled_failing_id_keeps_the_red_refusal(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)

    result = _land_red(halted, [FAILED, UNRULED], [FAILED])

    assert result["committed"] is False
    assert result["refused"] == "verify-overlay-red", result
    assert "Overlay: pre_existing" not in _git(halted, "log", "-1", "--format=%B")
    assert "dirty" not in _git(halted, "show", f"HEAD:{FIXTURE}")


def test_a_red_overlay_naming_no_failing_id_keeps_the_red_refusal(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)

    result = _land_red(halted, [], [FAILED])

    assert result["committed"] is False
    assert result["refused"] == "verify-overlay-red", result
