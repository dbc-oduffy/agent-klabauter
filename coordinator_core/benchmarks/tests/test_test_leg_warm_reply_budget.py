"""The warm test-leg reply bench: bar both sides, typed refusal on a missing scratch key, manifest shape."""

from __future__ import annotations

import json

import pytest

from coordinator_core.benchmarks import test_leg_warm_reply_budget as bench


@pytest.fixture(autouse=True)
def _origin_declared(monkeypatch):
    from coordinator_core.telemetry import op_latency

    monkeypatch.setenv(op_latency.ORIGIN_ENV, op_latency.BENCHMARK)


def test_bar_met_only_for_started_status_under_budget():
    assert bench.within_bar({"status": "test-leg-started", "process_ms": 120.0}) is True
    assert bench.within_bar({"status": "test-leg-started", "process_ms": bench.BAR_MS}) is False
    assert bench.within_bar({"status": "APPROVED", "process_ms": 1.0}) is False
    assert bench.within_bar({"status": "error: boom", "process_ms": 1.0}) is False


def test_missing_scratch_key_is_a_typed_refusal_naming_the_key(monkeypatch):
    from coordinator_core import machine_resolver

    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, **_kw: None)
    with pytest.raises(bench.ScratchKeyMissing, match="paths.scratch_root"):
        bench.measure()
    assert bench.main([]) == 2


def test_measure_reports_started_reply_and_removes_scratch(tmp_path):
    seen = {}

    def fake(root, params):
        manifest = json.loads(open(params["plan_path"], encoding="utf-8").read())
        seen["targets"] = manifest["declared_test_targets"]
        seen["root"] = root
        return {"result": {"status": "test-leg-started", "receipt_path": "r/test-leg.receipt.json"}}

    out = bench.measure(scratch=tmp_path, dispatch=fake)
    assert out["status"] == "test-leg-started"
    assert out["receipt"] == "r/test-leg.receipt.json"
    assert out["process_ms"] >= 0.0 and bench.within_bar(out)
    assert seen["targets"] == [bench.TARGET] and (seen["root"] / bench.TARGET).is_file()
    assert list(tmp_path.iterdir()) == []


def test_await_job_reads_the_pid_from_the_receipt_file_the_reply_names(tmp_path, monkeypatch):
    from coordinator_core.ops import test_leg_remote

    receipt = tmp_path / "test-leg.receipt.json"
    receipt.write_text(json.dumps({"pid": 4242}), encoding="utf-8")
    probed = []
    monkeypatch.setattr(test_leg_remote, "_alive", lambda pid: probed.append(pid) and False)
    bench._await_job({"status": "test-leg-started", "receipt_path": str(receipt)})
    assert probed == [4242]
    probed.clear()
    bench._await_job({"status": "test-leg-started", "receipt_path": str(tmp_path / "absent.json")})
    assert probed == []


def test_synchronous_verdict_reply_is_not_met(tmp_path):
    out = bench.measure(scratch=tmp_path, dispatch=lambda root, params: {"result": {"verdict": "APPROVED"}})
    assert out["status"] == "APPROVED"
    assert bench.within_bar(out) is False


def test_error_envelope_is_reported_not_raised(tmp_path):
    out = bench.measure(scratch=tmp_path, dispatch=lambda root, params: {"error": {"code": -32000, "message": "refused"}})
    assert out["status"].startswith("error: refused")
    assert bench.within_bar(out) is False
