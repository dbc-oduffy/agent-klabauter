"""The staged not_landed halt replay exits 0 with every case ok."""
from __future__ import annotations

import pytest

from coordinator_core.benchmarks import staged_not_landed_halt_replay as replay

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def test_replay_main_exits_zero_and_prints_every_case_ok(capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_INVOCATION_ORIGIN", "pytest")
    assert replay.main() == 0
    assert capsys.readouterr().out.splitlines() == [f"{name} ok" for name in replay.CASES]
