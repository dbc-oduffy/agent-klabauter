"""halted_record_commit admits a run's own expired token when every fire is terminal and its owner pid is dead."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
from coordinator_core.ops.dispatch_emit import run_token, staged_stall
from coordinator_core.ops.workflow_fire import fire

RUN = "run-x"
ARGS = (Path("."), RUN, "tok", "script.mjs")


def _setup(monkeypatch, records, own=True, alive=False):
    monkeypatch.setattr(run_token, "halt_own_token", lambda *a: own)
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda *a: [(Path("f.json"), r) for r in records])
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: alive)


def test_dead_owner_and_terminal_fire_admits(monkeypatch):
    _setup(monkeypatch, [{"state": "exited", "exit_code": 1, "pid": 47192}])
    assert hrc._dead_owner_terminal_admits(*ARGS) is True


def test_live_owner_still_refuses(monkeypatch):
    _setup(monkeypatch, [{"state": "exited", "exit_code": 1, "pid": 47192}], alive=True)
    assert hrc._dead_owner_terminal_admits(*ARGS) is False


def test_non_terminal_fire_refuses(monkeypatch):
    _setup(monkeypatch, [{"state": "running", "exit_code": None, "pid": 47192}])
    assert hrc._dead_owner_terminal_admits(*ARGS) is False


def test_foreign_token_refuses(monkeypatch):
    _setup(monkeypatch, [{"state": "exited", "exit_code": 1, "pid": 1}], own=False)
    assert hrc._dead_owner_terminal_admits(*ARGS) is False


def test_no_fire_record_refuses(monkeypatch):
    _setup(monkeypatch, [])
    assert hrc._dead_owner_terminal_admits(*ARGS) is False


def test_one_live_fire_among_terminal_refuses(monkeypatch):
    _setup(monkeypatch, [{"state": "exited", "exit_code": 1, "pid": 1}, {"state": "running", "pid": 2}])
    assert hrc._dead_owner_terminal_admits(*ARGS) is False
