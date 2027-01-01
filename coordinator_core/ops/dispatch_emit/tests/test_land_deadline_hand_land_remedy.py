"""A run's second consecutive land-budget-defect halt names `ceremony.hand_land {run_id, paths, message}`."""

from __future__ import annotations

import json
import time
import types
from pathlib import Path

import pytest

from coordinator_core import dispatch_abandon
from coordinator_core.ops.dispatch_emit import land_deadline, land_leg_record

RUN_ID = "ask-20261217T000000-abc123"
GATE = "land_run._integrity.landing_test_gate"
PATHS = ["coordinator_core/a.py", "docs/b.md"]


class FakeClock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock(1000.0)
    monkeypatch.setattr(land_deadline, "_now", fake)
    monkeypatch.setattr(dispatch_abandon, "time", types.SimpleNamespace(monotonic=fake))
    return fake


def _defect_halt(clock: FakeClock) -> land_deadline.LandDeadlineExceeded:
    with pytest.raises(land_deadline.LandDeadlineExceeded) as raised:
        with land_deadline.scope(budget_secs=10.0):
            land_deadline.check("land_run.script_read")
            with land_deadline.step(GATE, cap_secs=3.0):
                clock.now += 3.5
                land_deadline.step_check()
    return raised.value


def _record(root: Path, *, halted: bool, gate: str | None = GATE) -> None:
    rel = land_leg_record.write(
        root, RUN_ID,
        outcome=land_leg_record.OUTCOME_HALT if halted else land_leg_record.OUTCOME_LANDED,
        leg="land_run.commit" if halted else None, bound_by="budget" if halted else None, legs=[],
        budget_defect_gate=gate if halted else None,
    )
    assert rel
    time.sleep(0.03)  # attempt ids are time-ordered; keep two writes apart


def _reply(clock: FakeClock, root: Path, paths=PATHS) -> dict:
    return land_deadline.halt_reply(_defect_halt(clock), root, RUN_ID, paths)


def test_the_first_defect_halt_still_says_refire(clock, tmp_path: Path) -> None:
    reply = _reply(clock, tmp_path)
    assert reply["error"].endswith("Re-fire the landing.")
    assert "remedy" not in reply and "budget_defect" in reply
    assert reply["refused"] == land_deadline.REFUSED


def test_the_second_consecutive_defect_halt_names_hand_land(clock, tmp_path: Path) -> None:
    _record(tmp_path, halted=True)
    reply = _reply(clock, tmp_path)
    assert "ceremony.hand_land" in reply["error"] and "Re-fire the landing." not in reply["error"]
    assert reply["error"].startswith("land-budget-defect:")
    remedy = reply["remedy"]
    assert remedy["op"] == "ceremony.hand_land"
    assert remedy["params"]["run_id"] == RUN_ID
    assert remedy["params"]["paths"] == PATHS
    assert remedy["params"]["message"].strip()
    assert reply["refused"] == land_deadline.REFUSED


def test_a_landed_attempt_between_two_defect_halts_resets_the_count(clock, tmp_path: Path) -> None:
    _record(tmp_path, halted=True)
    _record(tmp_path, halted=False)
    assert land_leg_record.prior_budget_defect_halts(tmp_path, RUN_ID) == 0
    assert "remedy" not in _reply(clock, tmp_path)


def test_a_non_defect_halt_between_resets_the_count(clock, tmp_path: Path) -> None:
    _record(tmp_path, halted=True)
    _record(tmp_path, halted=True, gate=None)
    assert land_leg_record.prior_budget_defect_halts(tmp_path, RUN_ID) == 0
    assert "remedy" not in _reply(clock, tmp_path)


def test_consecutive_defect_halts_are_counted_from_the_newest(tmp_path: Path) -> None:
    _record(tmp_path, halted=False)
    _record(tmp_path, halted=True)
    _record(tmp_path, halted=True)
    assert land_leg_record.prior_budget_defect_halts(tmp_path, RUN_ID) == 2


def test_no_paths_or_no_run_keeps_the_default_reply(clock, tmp_path: Path) -> None:
    _record(tmp_path, halted=True)
    assert "remedy" not in _reply(clock, tmp_path, paths=[])
    bare = land_deadline.halt_reply(_defect_halt(clock))
    assert "remedy" not in bare and bare["error"].endswith("Re-fire the landing.")


def test_a_halt_that_is_not_a_budget_defect_never_names_hand_land(clock, tmp_path: Path) -> None:
    _record(tmp_path, halted=True)
    with pytest.raises(land_deadline.LandDeadlineExceeded) as raised:
        with land_deadline.scope(budget_secs=1.0):
            land_deadline.check("land_run.dirty_scan")
            clock.now += 5.0
            land_deadline.check("land_run.later")
    reply = land_deadline.halt_reply(raised.value, tmp_path, RUN_ID, PATHS)
    assert "budget_defect" not in reply and "remedy" not in reply
    assert reply["error"].endswith("Re-fire the landing.")


def test_deadline_halt_records_the_gate_and_names_the_manifest_paths_on_the_second_halt(clock, tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import land_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    manifest = record_dir(tmp_path, RUN_ID) / "manifest.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"rows": [{"id": "C0", "writes": ["pkg/b.py", "pkg/a.py"]}]}), encoding="utf-8")
    params = {"run_id": RUN_ID}
    first = land_run._deadline_halt(tmp_path, params, _defect_halt(clock))
    assert "remedy" not in first and first["error"].endswith("Re-fire the landing.")
    time.sleep(0.03)
    second = land_run._deadline_halt(tmp_path, params, _defect_halt(clock))
    assert second["remedy"]["params"]["paths"] == ["pkg/a.py", "pkg/b.py"]
    assert second["remedy"]["op"] == "ceremony.hand_land" and "ceremony.hand_land" in second["error"]
    assert land_leg_record.prior_budget_defect_halts(tmp_path, RUN_ID) == 2


def test_the_held_land_record_names_its_blobs_and_unlanded_product_over_the_manifest(
    clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.ops.dispatch_emit import land_intent, land_run
    from coordinator_core.warm import dispatch_fence

    monkeypatch.setattr(dispatch_fence, "current_dispatch", lambda: (tmp_path, "key"))
    body = {"expected_blobs": {"pkg/z.py": "sha1", "pkg/y.py": "sha2"}, "unlanded_product": ["pkg/x.py"]}
    monkeypatch.setattr(land_intent, "_held", ("journal", "key", body))
    assert land_run._halt_landing_paths(tmp_path, {"run_id": RUN_ID}) == ["pkg/x.py", "pkg/y.py", "pkg/z.py"]
    # Another dispatch's held record is not this one's: nothing is named from it.
    monkeypatch.setattr(dispatch_fence, "current_dispatch", lambda: (tmp_path, "other"))
    assert land_run._halt_landing_paths(tmp_path, {"run_id": RUN_ID}) == []
