"""The slow-remote probe's outcome branches, driven with the sweep and the job file stubbed."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

PROBE = Path(__file__).resolve().parents[1] / "push-cadence-slow-remote-probe.py"


def _load():
    spec = importlib.util.spec_from_file_location("push_cadence_slow_remote_probe", PROBE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(monkeypatch: pytest.MonkeyPatch, capsys, job: dict) -> dict:
    from coordinator_core.warm import push_cadence

    probe = _load()
    monkeypatch.setattr(push_cadence, "sweep_repos", lambda roots: None)
    monkeypatch.setattr(probe, "_read_job", lambda work: dict(job))
    assert probe.main(["--remote-sleep", "0", "--poll-secs", "0.2"]) == 0
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


@pytest.mark.parametrize("state", ["queued", "failed", "pushed"])
def test_a_terminal_job_state_is_the_outcome(monkeypatch, capsys, state: str) -> None:
    out = _run(monkeypatch, capsys, {"state": state, "last_stderr": "timed out"})
    assert out["outcome"] == state
    assert out["last_stderr_recorded"] is True
    assert out["remote_sha_matches"] is False


def test_a_job_that_never_settles_is_unconfirmed_not_green(monkeypatch, capsys) -> None:
    out = _run(monkeypatch, capsys, {"state": "running"})
    assert out["outcome"] == "unconfirmed"
    assert out["remote_sha_matches"] is False


def test_no_job_file_and_no_landed_push_is_failed(monkeypatch, capsys) -> None:
    out = _run(monkeypatch, capsys, {})
    assert out["outcome"] == "failed"
