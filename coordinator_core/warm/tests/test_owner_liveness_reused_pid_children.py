"""A reused pid's own children never make the ended owner read live."""

from __future__ import annotations

import pytest

from coordinator_core.bash_guards import _host_probe
from coordinator_core.bash_guards._heavy_admission_contract import ProcRow
from coordinator_core.warm import owner_liveness

PID = 73628


def _verdict(monkeypatch, rows, *, running: bool):
    monkeypatch.setattr(_host_probe, "snapshot", lambda: rows)
    monkeypatch.setattr(owner_liveness, "_pid_state", lambda pid: running)
    monkeypatch.setattr(owner_liveness, "_pid_birth", lambda pid: 5000.0 if running else None)
    return owner_liveness.owner_alive(pid=PID, pid_birth=1000.0)


@pytest.mark.parametrize("child_ctime, state", [(60, "dead"), (20, "live")])
def test_only_a_child_older_than_the_reusing_process_counts(monkeypatch, child_ctime, state) -> None:
    rows = [ProcRow(PID, 1, 50, "python.exe"), ProcRow(9, PID, child_ctime, "python.exe")]
    assert _verdict(monkeypatch, rows, running=True).state == state


def test_a_child_of_an_exited_pid_still_counts(monkeypatch) -> None:
    assert _verdict(monkeypatch, [ProcRow(9, PID, 60, "python.exe")], running=False).state == "live"
