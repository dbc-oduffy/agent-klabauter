"""A landing whose earlier gate legs spent about 2 s of the land budget still gets its overlay verdict inside
the reverify step: `reverify_on_mismatch` polls the verdict file the detached child writes and returns it, so
`dispatch.land_run` lands with no `land-budget-defect` and no `queued_for_resume`. A child that never writes
still parks. Driven through the op registry's `dispatch.land_run` handler over a mismatch-keyed verdict on a
fake land_deadline clock; the detached spawn is replaced by a seam that counts spawns."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import detached_spawn
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import land_deadline, land_resume
from coordinator_core.ops.dispatch_emit import measured_rev as mr
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_resume_e2e import RUN2, halted  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_foreign_dirt_in_reach_e2e import (
    FIXTURE,
    LANDING,
    _VERDICT,
    _track_fixture,
)
from coordinator_core.ops.dispatch_emit.tests.test_ledger_remaining_leg_footprint_fence import _terminal_with
from coordinator_core.ops.dispatch_emit.tests.test_reverify_measures_landing_tree_e2e import _stage

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

#: (leg, seconds) the earlier gates spend before reverify: about 2.2 s of the 10 s budget.
EARLIER_GATES = (
    ("land_run.script_read", 0.40),
    ("landing_test_gate", 0.12),
    ("landing_test_gate", 0.78),
    ("peer_hunk_gate.sibling_spine", 0.92),
)


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _arm(root: Path, monkeypatch, tmp_path: Path, *, child_writes: bool) -> dict:
    """Fake land_deadline clock; gate spend charged just before `reverify_on_mismatch`; the detached spawn
    replaced by a seam that, when `child_writes`, writes the green verdict on the first poll sleep."""
    import time

    probe: dict = {"spawns": 0, "sleeps": 0, "checks": 0}
    monkeypatch.setattr(land_resume, "queue_dir", lambda root=None: tmp_path / "land-resume")
    clock = _Clock(time.monotonic())
    monkeypatch.setattr(land_deadline, "_now", clock)
    monkeypatch.setattr(land_deadline, "_cpu", lambda: clock.now)
    pending: list = []

    def spawn(repo_root, script_path, args=None, env_extra=None, site_free=False):
        probe["spawns"] += 1
        run = args[args.index("--run-id") + 1]
        at = Path(args[args.index("--repo-root") + 1])
        record = json.loads(measured_rev_record_path(at, run).read_text(encoding="utf-8"))
        pending.append((at, run, record))
        return True

    def sleep(secs: float) -> None:
        clock.now += secs
        if not probe.get("in_step"):
            return
        probe["sleeps"] += 1
        if child_writes and pending and probe["sleeps"] == 1:
            at, run, record = pending[0]
            seeds = tuple(record.get("paths") or ())
            cov.write_verdict(at, run, record, cov.OverlayVerdict("green", "seam", seeds, argv=("pytest -q t/x.py",)))
            cov._release_inflight(at, run)

    monkeypatch.setattr(detached_spawn, "spawn_detached", spawn)
    monkeypatch.setattr(land_deadline, "_sleep", sleep)

    real_check = cov.check_verdict

    def counted_check(*a, **kw):
        if probe.get("in_step"):
            probe["checks"] += 1
        return real_check(*a, **kw)

    monkeypatch.setattr(cov, "check_verdict", counted_check)
    real = cov.reverify_on_mismatch

    def metered(root_, run, measured, stale, **kw):
        for leg, secs in EARLIER_GATES:
            land_deadline.mark(leg)
            clock.now += secs
        probe["spent_before"] = round(sum(e["elapsed_secs"] for e in land_deadline.leg_costs()), 3)
        probe["in_step"] = True
        try:
            return real(root_, run, measured, stale, **kw)
        finally:
            probe["in_step"] = False

    monkeypatch.setattr(cov, "reverify_on_mismatch", metered)
    return probe


def _drive(root: Path, monkeypatch, tmp_path: Path, *, child_writes: bool) -> tuple[dict, dict]:
    probe = _arm(root, monkeypatch, tmp_path, child_writes=child_writes)
    _track_fixture(root)
    resume, token = _stage(root)
    measured = mr.measured_rev(RUN2, LANDING, repo_root=root)
    cov.write_verdict(
        root, RUN2, {**measured, "blobs": {"x": "0" * 40}}, cov.OverlayVerdict("green", "stale", ("t/x.py",))
    )
    assert cov.check_verdict(root, RUN2, measured).verdict == "mismatch"
    _write(root, FIXTURE, '{"a": 9, "dirty": true}\n')
    probe["head"] = _git(root, "rev-parse", "HEAD").strip()
    return _terminal_with(root, token, resume, _VERDICT), probe


def test_a_landing_that_spent_two_seconds_in_gates_lands_on_the_first_send(halted, monkeypatch, tmp_path) -> None:  # noqa: F811
    reply, probe = _drive(halted, monkeypatch, tmp_path, child_writes=True)

    assert probe["spent_before"] >= 2.2, probe
    assert reply.get("committed") is True, reply
    assert not str(reply.get("error") or "").startswith("land-budget-defect"), reply
    assert not reply.get("queued_for_resume") and not reply.get("parked"), reply
    assert reply.get("refused") is None, reply
    assert _git(halted, "rev-parse", "HEAD").strip() != probe["head"]


def test_polls_cost_one_spawn_and_one_verdict_read_per_changed_file(halted, monkeypatch, tmp_path) -> None:  # noqa: F811
    _, probe = _drive(halted, monkeypatch, tmp_path, child_writes=True)

    assert probe["spawns"] == 1, probe
    assert probe["sleeps"] == 1, probe
    # the step's initial read plus the one poll that saw the changed file; unchanged polls only stat
    assert probe["checks"] == 2, probe


def test_a_child_that_never_writes_still_parks_for_the_designed_resend(halted, monkeypatch, tmp_path) -> None:  # noqa: F811
    reply, probe = _drive(halted, monkeypatch, tmp_path, child_writes=False)

    assert reply.get("parked") is True and reply.get("queued_for_resume") is True, reply
    assert reply.get("bound_by") == "step", reply
    assert probe["spawns"] == 1, probe
    assert probe["sleeps"] > 1, probe
    assert probe["checks"] >= 1, probe
    assert _git(halted, "rev-parse", "HEAD").strip() == probe["head"]
