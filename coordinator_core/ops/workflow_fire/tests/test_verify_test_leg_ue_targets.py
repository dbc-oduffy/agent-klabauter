"""verify.host_test_leg routes a ``ue:`` target to the headless leg and merges it into test-leg.json."""

import json

import pytest

from coordinator_core.ops.workflow_fire import headless
from coordinator_core.ue_automation import headless_leg

UE = "ue:P.uproject::Game.Foo"


def _leg(status="pass", failed=0, failing=(), fixable=True, summary="s"):
    return {"status": status, "tests_run": 2, "tests_failed": failed, "failing": list(failing), "rhi": "null",
            "log_path": "ue.log", "exit_code": 0, "uproject": "P.uproject", "filter": "Game.Foo",
            "fixable": fixable, "summary": summary}


def _setup(tmp_path, monkeypatch, targets, leg):
    run_dir = tmp_path / "state/warp/r1"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(json.dumps({"test_targets": targets}), encoding="utf-8")
    calls = {"ue": [], "pytest": []}

    def fake_ue(run_dir_, uproject, flt, timeout, **kw):
        calls["ue"].append((uproject, flt, kw["run"]))
        return leg

    def fake_pytest(repo, output, artifacts, ts, base, timeout, baseline_output=None, **_pin):
        calls["pytest"].append(ts)
        measured = {"status": "pass", "tests_run": 3, "tests_failed": 0}
        output.write_text(json.dumps(measured), encoding="utf-8")
        return 0, dict(measured)

    monkeypatch.setattr(headless_leg, "run_headless_leg", fake_ue)
    monkeypatch.setattr(headless, "_run_pinned_test_leg", fake_pytest)
    monkeypatch.setattr(headless, "_record_measured_rev", lambda *_a, **_k: (None, None))
    return run_dir, calls


def _verify(tmp_path, targets):
    params = {"targets": targets, "out_path": "state/warp/r1/test-leg.json"}
    return headless._verify_test_leg(params, str(tmp_path), tmp_path / "art", 60, run_id="r1")


def test_ue_only_manifest_runs_headless_leg_and_spawns_no_pytest(tmp_path, monkeypatch):
    run_dir, calls = _setup(tmp_path, monkeypatch, [UE], _leg())
    result = _verify(tmp_path, [UE])
    assert calls["pytest"] == [] and calls["ue"] == [("P.uproject", "Game.Foo", "r1")]
    assert result["status"] == "pass" and result["rhi"] == "null" and result["tests_run"] == 2
    assert result["sidecar_path"] == "state/warp/r1/test-leg.json"
    assert json.loads((run_dir / "test-leg.json").read_text())["rhi"] == "null"


def test_red_ue_test_is_fail_with_failing_merged_into_both_records(tmp_path, monkeypatch):
    run_dir, _calls = _setup(tmp_path, monkeypatch, [UE], _leg("fail", 1, ["Game.Foo.B"]))
    result = _verify(tmp_path, [UE])
    saved = json.loads((run_dir / "test-leg.json").read_text())
    for record in (result, saved):
        assert record["status"] == "fail" and record["failing"] == ["Game.Foo.B"] and record["tests_failed"] == 1


def test_infra_failure_is_error_with_typed_record_never_fail(tmp_path, monkeypatch):
    run_dir, _calls = _setup(tmp_path, monkeypatch, [UE], _leg("test_infra_failure", fixable=False, summary="guard refused"))
    result = _verify(tmp_path, [UE])
    assert result["status"] == "error" and result["status"] != "fail"
    assert result["test_infra_failure"] == {"kind": "test_infra_failure", "fixable": False, "summary": "guard refused"}
    assert json.loads((run_dir / "test-leg.json").read_text())["test_infra_failure"]["fixable"] is False


def test_mixed_targets_run_pytest_on_the_pytest_selectors_only_and_add_counts(tmp_path, monkeypatch):
    _run_dir, calls = _setup(tmp_path, monkeypatch, ["tests/test_a.py", UE], _leg())
    result = _verify(tmp_path, ["tests/test_a.py", UE])
    assert calls["pytest"] == [["tests/test_a.py"]] and len(calls["ue"]) == 1
    assert result["tests_run"] == 5 and result["status"] == "pass"


@pytest.mark.parametrize("target", ["ue:/abs/P.uproject::F", "ue:../P.uproject::F", "ue:P.uproject", "ue:::F"])
def test_a_bad_ue_target_is_refused_before_anything_runs(tmp_path, monkeypatch, target):
    _run_dir, calls = _setup(tmp_path, monkeypatch, [target], _leg())
    with pytest.raises(ValueError):
        _verify(tmp_path, [target])
    assert calls["ue"] == [] and calls["pytest"] == []
