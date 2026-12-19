"""A fire whose engine op hits the warm-dispatch timeout (through the real `_invoke_source`) leaves its staged run with a halt record a refire resumes."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
from coordinator_core.ops.workflow_fire import headless
from coordinator_core.ops.workflow_fire.tests.test_headless import record

WARM_TIMEOUT = {"code": -32004, "message": "probe.slow outran its deadline: WARM_DISPATCH_INDETERMINATE"}
SIZING = "state/sizings/2026-12/warm-timeout-fixture.yaml"
RUN = "warp-2026-12-19-warm-timeout-fixture-aaaaaa-20261219T000000-bbbbbb"
OTHER_RUN = "ask-20261219T000000-cccccc"


@pytest.fixture(autouse=True)
def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(halted_run, "_schedule_resume_build", lambda *_a, **_k: None)
    monkeypatch.setattr(halted_run, "find_split_trees", lambda *_a, **_k: [])
    monkeypatch.setattr(failed_fire_halt, "_commit", lambda *a, **k: {"committed": True, "sha": "abc"})
    monkeypatch.setattr(failed_fire_halt, "_token_sizing", lambda _root, _run: SIZING)

    monkeypatch.setattr(
        headless, "_warm_reply", lambda *_a, **_k: {"jsonrpc": "2.0", "id": 1, "error": WARM_TIMEOUT})


def _stage(root: Path, run_id: str) -> Path:
    rd = record_dir(root, run_id)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run-stage.json").write_text(
        json.dumps({"stage": "staged", "last_activity_at": "2020-01-01T00:00:00Z"}), encoding="utf-8")
    return rd


def _fire(tmp_path: Path, run_id: str, script_name: str | None, **patch) -> Path:
    path = record(tmp_path, "return await engineOp('probe.slow', {});")
    data = json.loads(path.read_text(encoding="utf-8"))
    if script_name:
        script = tmp_path / script_name
        script.write_bytes(Path(data["script_path"]).read_bytes())
        data["script_path"] = str(script)
        import hashlib

        data["script_sha256"] = hashlib.sha256(script.read_bytes()).hexdigest()
    data["run_id"] = run_id
    data.update(patch)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _assert_halted_and_resumable(root: Path, run_id: str) -> None:
    rd = record_dir(root, run_id)
    marker = halted_run._read(rd)
    assert marker and marker["status"] == "halted"
    assert "-32004" in marker["reason"] and "probe.slow" in marker["reason"]
    assert read_run_stage(root, run_id)["stage"] == "halted"
    assert SIZING in json.dumps(marker["next_action"])
    assert halted_run.halted_run_to_resume(root, SIZING, run_id=run_id) == run_id


def test_a_warp_named_script_that_times_out_halts_its_run(tmp_path: Path) -> None:
    _stage(tmp_path, RUN)
    out = headless.execute(_fire(tmp_path, RUN, f"{RUN}.workflow.mjs"))
    assert out["exit_code"] == 1 and out["outcome"] == "failed"
    _assert_halted_and_resumable(tmp_path, RUN)


def test_a_script_with_another_name_halts_the_run_the_fire_record_names(tmp_path: Path) -> None:
    _stage(tmp_path, OTHER_RUN)
    out = headless.execute(_fire(tmp_path, OTHER_RUN, None))
    assert out["exit_code"] == 1 and out["outcome"] == "failed"
    _assert_halted_and_resumable(tmp_path, OTHER_RUN)


def test_a_preflight_failure_halts_the_run_the_fire_record_names(tmp_path: Path) -> None:
    _stage(tmp_path, OTHER_RUN)
    path = _fire(tmp_path, OTHER_RUN, None, timeout_s=0)
    (tmp_path / "artifacts" / "start").unlink()
    out = headless.execute(path)
    assert out["exit_code"] == 1 and out["outcome"] == "failed" and "TimeoutError" in out["error"]
    marker = halted_run._read(record_dir(tmp_path, OTHER_RUN))
    assert marker and marker["status"] == "halted" and "TimeoutError" in marker["reason"]
    assert halted_run.halted_run_to_resume(tmp_path, SIZING, run_id=OTHER_RUN) == OTHER_RUN


def test_a_fan_launcher_child_id_is_not_joined_by_the_parent_run(tmp_path: Path) -> None:
    child = "warp-2026-12-19-child-fixture-aaaaaa-20261219T000000-bbbbbb"
    _stage(tmp_path, child)
    _stage(tmp_path, OTHER_RUN)
    record_ = {"run_id": OTHER_RUN, "repo_root": str(tmp_path), "script_path": str(tmp_path / "x.mjs")}
    headless._halt_failed_fire(record_, {"runs": [{"run_id": child, "status": "failed"}]}, "boom")
    assert halted_run._read(record_dir(tmp_path, child))["status"] == "halted"
    assert halted_run._read(record_dir(tmp_path, OTHER_RUN)) is None
