"""dispatch.minted_run abandon names `accepted` or `deferred`; a deferred id is refused for reuse until reconciled; the detached emit child logs a typed priority event."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core import tenant_priority
from coordinator_core.ops.dispatch_emit import abandoned_runs, detached_emit, minted_run

RUN = "ask-20261102T120000-abcdef"
SIZING = "state/sizings/2026-11-02-x.yaml"


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    rdir = tmp_path / "state" / "warp" / RUN
    rdir.mkdir(parents=True)
    (rdir / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    return rdir


def _abandon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, skipped: list) -> dict:
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": skipped})
    return minted_run._handler({"run_id": RUN, "action": "abandon"}, tmp_path)


def test_a_reap_skipped_on_a_live_workflow_is_deferred_with_its_remedy(tmp_path, monkeypatch):
    _repo(tmp_path)
    out = _abandon(tmp_path, monkeypatch, [{"run_id": RUN, "reason": "live-workflow", "positive_liveness": True}])
    assert out["ok"] is True
    assert out["abandonment"] == "deferred"
    assert out["skip_reason"] == "live-workflow"
    assert "action\":\"abandon" in out["remedy"] and "refused for reuse" in out["remedy"]


def test_a_reap_skipped_on_the_recency_window_alone_is_accepted(tmp_path, monkeypatch):
    _repo(tmp_path)
    out = _abandon(tmp_path, monkeypatch, [{"run_id": RUN, "reason": "live-or-recent", "positive_liveness": False}])
    assert out["abandonment"] == "accepted"
    assert minted_run.read_deferred_abandon(tmp_path, RUN) is None


def test_a_recorded_emit_pid_that_is_gone_is_a_death_verdict_and_accepted(tmp_path, monkeypatch):
    _repo(tmp_path)
    monkeypatch.setattr(minted_run, "_read_emit_record", lambda path: {"pid": 99999999})
    monkeypatch.setattr(minted_run, "_holder_live", lambda record: False)
    out = _abandon(tmp_path, monkeypatch, [{"run_id": RUN, "reason": "live-or-recent"}])
    assert out["abandonment"] == "accepted"


def test_a_live_emit_holder_defers_the_abandon(tmp_path, monkeypatch):
    _repo(tmp_path)
    monkeypatch.setattr(minted_run, "_read_emit_record", lambda path: {"pid": os.getpid()})
    monkeypatch.setattr(minted_run, "_holder_live", lambda record: True)
    out = _abandon(tmp_path, monkeypatch, [{"run_id": RUN, "reason": "live-or-recent"}])
    assert out["abandonment"] == "deferred" and out["skip_reason"] == "live-emit-holder"


def test_a_deferred_id_blocks_reuse_until_reconciled(tmp_path, monkeypatch):
    rdir = _repo(tmp_path)
    (rdir / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    monkeypatch.setattr(minted_run, "_stage_live", lambda root, run_id: True)
    out = _abandon(tmp_path, monkeypatch, [{"run_id": RUN, "reason": "live-workflow"}])
    assert out["abandonment"] == "deferred"

    held = minted_run.unreconciled_deferred_abandon_of_sizing(tmp_path, SIZING)
    assert held is not None and held["run_id"] == RUN and "remedy" in held

    monkeypatch.setattr(minted_run, "_stage_live", lambda root, run_id: False)
    assert minted_run.unreconciled_deferred_abandon_of_sizing(tmp_path, SIZING) is None
    assert minted_run.read_deferred_abandon(tmp_path, RUN) is None


def test_a_repeat_abandon_once_the_witness_ends_clears_the_deferral(tmp_path, monkeypatch):
    _repo(tmp_path)
    monkeypatch.setattr(minted_run, "_stage_live", lambda root, run_id: True)
    assert _abandon(tmp_path, monkeypatch, [{"run_id": RUN, "reason": "live-workflow"}])["abandonment"] == "deferred"
    assert minted_run.read_deferred_abandon(tmp_path, RUN) is not None
    out = _abandon(tmp_path, monkeypatch, [])
    assert out["abandonment"] == "accepted"
    assert minted_run.read_deferred_abandon(tmp_path, RUN) is None


def test_the_detached_child_logs_a_typed_event_when_it_stays_unlowered(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(
        tenant_priority, "lowering_failure", lambda: {"errno": 1, "strerror": "Operation not permitted", "nice": 0}
    )
    lines: list = []
    from coordinator_core.ops.dispatch_emit import emit_failure

    monkeypatch.setattr(emit_failure, "log_housekeeping", lambda root, script, text: lines.append(text))
    event = detached_emit.record_priority_failure(tmp_path, RUN, 4242, 0.0)
    assert event is not None
    assert event["event"] == "emit-priority-lower-failed"
    assert event["errno"] == 1 and event["emit_pid"] == 4242 and event["child_pid"] == os.getpid()
    assert event["run_id"] == RUN and isinstance(event["elapsed_s"], float)
    assert lines and lines[0].startswith("emit-priority-lower-failed ") and '"errno": 1' in lines[0]


def test_the_detached_child_logs_nothing_when_the_priority_is_lowered(tmp_path, monkeypatch):
    monkeypatch.setattr(tenant_priority, "lowering_failure", lambda: None)
    assert detached_emit.record_priority_failure(tmp_path, RUN, 1, 0.0) is None


def test_lowering_failure_reports_the_errno_of_a_refused_retry(monkeypatch):
    monkeypatch.setattr(tenant_priority, "is_prime_tenant", lambda: True)
    monkeypatch.setattr(tenant_priority.sys, "platform", "darwin")
    monkeypatch.setattr(tenant_priority.sys, "argv", ["x.py"])
    monkeypatch.setattr(tenant_priority.os, "getpriority", lambda which, who: 0)

    def refuse(which, who, nice):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(tenant_priority.os, "setpriority", refuse)
    assert tenant_priority.lowering_failure() == {"errno": 1, "strerror": "Operation not permitted", "nice": 0}
    monkeypatch.setattr(tenant_priority.os, "getpriority", lambda which, who: tenant_priority.PRIME_TENANT_NICE)
    assert tenant_priority.lowering_failure() is None
    monkeypatch.setattr(tenant_priority, "is_prime_tenant", lambda: False)
    monkeypatch.setattr(tenant_priority.os, "getpriority", lambda which, who: 0)
    assert tenant_priority.lowering_failure() is None
