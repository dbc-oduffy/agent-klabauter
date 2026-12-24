"""The overlay build's own budget: scaled by dirty paths, never drawn from the test leg, and typed as an overlay cause."""
from __future__ import annotations

import json
import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import acceptance_gate as ag
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

_RUN = "overlay-budget-run"
_MANY = [f"scratch/untracked_{i}.py" for i in range(3000)]


class _StubGuard:
    """A guard stand-in that records the overlay budget it was given and never exits the process."""

    instances: list = []

    def __init__(self, root, run_id, deadline_s, parent_pid) -> None:
        self.deadline_s = deadline_s
        self.stopped = False
        _StubGuard.instances.append(self)

    def start(self):
        return self

    def stop(self) -> None:
        self.stopped = True

    def child_started(self, close) -> None:
        pass

    def child_ended(self) -> None:
        pass


@pytest.fixture
def leg(tmp_path: Path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    record = measured_rev_record_path(root, _RUN)
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"paths": []}), encoding="utf-8")
    _StubGuard.instances = []
    monkeypatch.setattr(cov, "_ExportGuard", _StubGuard)
    monkeypatch.setattr(cov, "dirty_path_count", lambda _root: len(_MANY))
    monkeypatch.setattr(cov, "inseparable_peer_hunks", lambda *a, **k: [])
    monkeypatch.delenv(cov.EXPORT_TIMEOUT_ENV, raising=False)
    return root


def _main(root: Path) -> int:
    return cov.main(["--export-run", "--run-id", _RUN, "--repo-root", str(root), "--", "python", "-c", "pass"])


def test_overlay_budget_scales_with_the_dirty_path_count(monkeypatch) -> None:
    monkeypatch.delenv(cov.EXPORT_TIMEOUT_ENV, raising=False)
    assert cov.overlay_budget_s(len(_MANY) * 4) > cov.overlay_budget_s(10) >= cov.TEST_TIMEOUT_S


def test_a_slow_overlay_past_its_budget_prints_the_overlay_line_not_a_zero_test_failure(leg: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cov, "own_delta", lambda root, run_id, paths: (list(_MANY), {}))

    def slow_overlay(*_a, **_k):
        raise cov.ExportError("clean export timed out after 3s in step add (budget is narrowed): slow overlay")

    monkeypatch.setattr(cov, "run_in_export", slow_overlay)
    assert _main(leg) == 2
    err = capsys.readouterr().err
    assert f"{cov.EXPORT_INFRA_LINE} [overlay]:" in err
    assert cov.ZERO_RUN_TEST_INFRA not in err
    assert ag.acceptance_stage({"exit": 2, "tail": err}) == "overlay"


def test_a_non_timeout_export_failure_stays_an_export_stage(leg: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cov, "own_delta", lambda root, run_id, paths: (list(_MANY), {}))

    def broken(*_a, **_k):
        raise cov.ExportError("git read-tree failed")

    monkeypatch.setattr(cov, "run_in_export", broken)
    assert _main(leg) == 2
    assert f"{cov.EXPORT_INFRA_LINE} [export]:" in capsys.readouterr().err


def test_the_pre_child_deadline_is_typed_overlay(tmp_path: Path, monkeypatch) -> None:
    guard = cov._ExportGuard(tmp_path, _RUN, 10.0, 1)
    monkeypatch.setattr("coordinator_core.group_em.session_registry.pid_alive", lambda _pid: True)
    monkeypatch.setattr(guard, "_halted", lambda: False)
    monkeypatch.setattr(cov.time, "monotonic", lambda: guard._started + 11.0)
    tag, detail = guard._reason()
    assert tag == cov.OVERLAY_STAGE and "pre-child deadline" in detail


def test_a_verify_whose_overlay_times_out_carries_an_overlay_cause(tmp_path: Path, monkeypatch) -> None:
    @contextmanager
    def checkout(root, run_id, paths, leg=None, argv=(), overrides=None):
        yield tmp_path

    def timed_out(*_a, **_k):
        raise cov.ExportError("clean export timed out after 3s in step add: slow")

    monkeypatch.setattr(cov, "config_excluded_seeds", lambda root, seeds: (seeds, ()))
    monkeypatch.setattr(cov, "is_foreign", lambda _root: False)
    monkeypatch.setattr(cov, "clean_export", checkout)
    monkeypatch.setattr(cov, "_commit_sha", timed_out)
    outcome = cov._verify_seeds(tmp_path, _RUN, "abc", ("tests/test_a.py",))
    assert outcome.verdict == "inconclusive"
    assert outcome.cause == cov.CAUSE_OVERLAY_BUDGET != cov.ZERO_RUN_TEST_INFRA


def test_a_slow_overlay_inside_budget_leaves_the_test_leg_its_full_cap(leg: Path, monkeypatch) -> None:
    seen: dict = {}

    @contextmanager
    def fake_export(root, run_id, paths, leg=None, argv=(), overrides=None):
        yield Path(root)

    def spy_run(argv, cwd, timeout, env=None, stdin_text=None, stall_s=None):
        seen.update(timeout=timeout, stall_s=stall_s)
        return subprocess.CompletedProcess(argv, 0, "3 passed in 0.1s\n", "")

    def slow_delta(root, run_id, paths):
        import time

        time.sleep(0.2)
        return list(_MANY), {}

    monkeypatch.setattr(cov, "own_delta", slow_delta)
    monkeypatch.setattr(cov, "clean_export", fake_export)
    monkeypatch.setattr(cov, "_mirror_env", lambda env, dest: env)
    monkeypatch.setattr(cov, "_run", spy_run)
    assert _main(leg) == 0
    guard = _StubGuard.instances[0]
    assert guard.deadline_s == cov.overlay_budget_s(len(_MANY)) > cov.overlay_budget_s(0)
    assert seen == {"timeout": None, "stall_s": cov.export_run_stall_s()}


def test_the_gate_classifies_an_overlay_line_as_infra() -> None:
    assert {"overlay", "halted", "orphan"} <= set(ag.INFRA_STAGES)
    tail = f"{cov.EXPORT_INFRA_LINE} [overlay]: clean export pre-child deadline"
    result = {"row_id": "C1", "register_rows": ["R1"], "command": "pytest a.py", "exit": 2, "tail": tail}
    assert ag.acceptance_stage(result) == "overlay"
    verdicts = [{"id": "R1", "status": "met"}]
    out = ag.demote_red(verdicts, [result])
    assert out[0]["status"] == "met" and out[0].get("test_infra") is True
