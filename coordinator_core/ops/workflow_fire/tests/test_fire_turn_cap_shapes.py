"""Turn-cap scaling for every emitted script shape and the one-shot refire on a pre-phase error_max_turns exit."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops.workflow_fire import fire, notify
from coordinator_core.ops.workflow_fire.tests.test_fire import (
    _FakePopen,
    _exited_record,
    _patch_plugin_dir,
    _reset_fake_popen,  # noqa: F401 - autouse fixture
    _stage_run,
    repo,  # noqa: F401 - fixture
)

_LAUNCHER = """\
export default async function main({ workflow }) {
  const first = await workflow({ scriptPath: "scratch/warp/run-a/a.mjs" });
  const second = await workflow({ scriptPath: "scratch/warp/run-a/b.mjs" });
  return [first, second];
}
"""

_RESUME_LOOP = """\
for (const path of stagePaths) {
  const result = path.endsWith(".json")
    ? await readStage(path)
    : await workflow({ scriptPath: path, args: callArgs });
  results.push(result);
}
"""

_STAGED = """\
await phase("exec", async () => { await agent("a"); });
await phase("review", async () => { await agent("b"); });
await phase("land", async () => { await agent("c"); });
"""

_MAX_TURNS_ENVELOPE = json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True}) + "\n"
_RUN = "run-cap"


def test_launcher_shape_with_no_phase_call_scales_above_the_floor():
    assert "phase(" not in _LAUNCHER
    assert fire._count_phases(_LAUNCHER) == 2
    assert fire._scaled_max_turns(_LAUNCHER) > fire.DEFAULT_MAX_TURNS
    assert fire._scaled_max_turns(_LAUNCHER) == 2 * fire._TURNS_PER_PHASE + fire.DEFAULT_MAX_TURNS


def test_resume_loop_shape_counts_its_nested_workflow_start():
    assert "phase(" not in _RESUME_LOOP
    assert fire._count_phases(_RESUME_LOOP) == 1
    assert fire._scaled_max_turns(_RESUME_LOOP) > fire.DEFAULT_MAX_TURNS


def test_staged_shape_phase_count_is_unchanged():
    assert fire._count_phases(_STAGED) == 3
    assert fire._scaled_max_turns(_STAGED) == 3 * fire._TURNS_PER_PHASE + fire.DEFAULT_MAX_TURNS


def test_a_script_with_neither_start_keeps_the_floor():
    assert fire._scaled_max_turns("// nothing\n") == fire.DEFAULT_MAX_TURNS


def test_fire_workflow_gives_a_launcher_script_a_cap_above_the_floor(repo, monkeypatch):
    script = Path(repo) / "launcher.mjs"
    script.write_text(_LAUNCHER, encoding="utf-8")
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    record = fire.fire_workflow(str(script), cwd=str(repo))

    assert record["max_turns"] > fire.DEFAULT_MAX_TURNS


def _fake_claude_spawns(monkeypatch):
    """Trap: `fire.subprocess` is the shared module, and a settled fire's halt-commit thread runs git through it,
    so only a claude command may count as a fire."""
    real = fire.subprocess.Popen

    def popen(command, *a, **k):
        return (_FakePopen if command[0] == "claude" else real)(command, *a, **k)

    monkeypatch.setattr(fire.subprocess, "Popen", popen)


def _failed_fire(repo, monkeypatch, *, stage=None, manifest_rows=None, fire_id="a" * 32, **extra):
    """A dead-pid running fire whose log is an error_max_turns envelope, with a launcher script on disk."""
    _patch_plugin_dir(monkeypatch)
    _fake_claude_spawns(monkeypatch)
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: False)
    script = Path(repo) / "launcher.mjs"
    script.write_text(_LAUNCHER, encoding="utf-8")
    if stage is not None:
        _stage_run(repo, _RUN, stage)
    if manifest_rows is not None:
        run_dir = Path(repo) / "state" / "warp" / _RUN
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "manifest.json").write_text(json.dumps({"rows": list(range(manifest_rows))}), encoding="utf-8")
        monkeypatch.setattr(
            "coordinator_core.ops.dispatch_emit.ask_contract.StageManifest.from_json",
            classmethod(lambda cls, data: SimpleNamespace(rows=tuple(data["rows"]))),
        )
    log = Path(repo) / "fire.log"
    log.write_text(_MAX_TURNS_ENVELOPE, encoding="utf-8")
    record = _exited_record(
        repo, log_text=_MAX_TURNS_ENVELOPE, fire_id=fire_id, state="running", pid=999999, execution_started=True,
        repo_root=str(repo), run_id=_RUN, script_path=str(script), sha256="x", reserved_at=1.0, max_turns=4,
        **extra,
    )
    fire._write_record(fire._record_path(fire._registry_dir(str(repo)), fire_id), record)
    return record


def _all_records(repo):
    return {
        p.stem: json.loads(p.read_text(encoding="utf-8"))
        for p in fire._registry_dir(str(repo)).glob("*.json")
    }


def _spawned_max_turns():
    return [i.args[i.args.index("--max-turns") + 1] for i in _FakePopen._instances]


def test_pre_phase_error_max_turns_refires_once_with_a_manifest_scaled_cap(repo, monkeypatch):
    record = _failed_fire(repo, monkeypatch, manifest_rows=3)

    first = fire.fire_status(record["fire_id"], cwd=str(repo))

    expected = max(4 + 1, fire.DEFAULT_MAX_TURNS + 3 * fire._TURNS_PER_PHASE)
    assert first["outcome"] == "failed" and first["failure_subtype"] == "error_max_turns"
    assert len(_FakePopen._instances) == 1
    assert _spawned_max_turns() == [str(expected)]
    new_id = first["refired_as"]
    assert new_id and new_id != "pending"
    records = _all_records(repo)
    assert records[new_id]["max_turns"] == expected
    assert records[new_id]["refire_of"] == record["fire_id"]
    assert records[new_id]["run_id"] == _RUN


def test_a_second_fire_status_does_not_refire_again(repo, monkeypatch):
    record = _failed_fire(repo, monkeypatch, manifest_rows=3)

    first = fire.fire_status(record["fire_id"], cwd=str(repo))
    second = fire.fire_status(record["fire_id"], cwd=str(repo))

    assert len(_FakePopen._instances) == 1
    assert second["refired_as"] == first["refired_as"]
    assert len(_all_records(repo)) == 2


def test_the_refired_record_failing_again_is_not_refired(repo, monkeypatch):
    record = _failed_fire(repo, monkeypatch, manifest_rows=3)
    first = fire.fire_status(record["fire_id"], cwd=str(repo))
    child_id = first["refired_as"]
    child = _all_records(repo)[child_id]
    Path(child["log_path"]).write_text(_MAX_TURNS_ENVELOPE, encoding="utf-8")

    after = fire.fire_status(child_id, cwd=str(repo))

    assert after["outcome"] == "failed"
    assert len(_FakePopen._instances) == 1
    assert "refired_as" not in after


def test_two_refreshes_racing_on_one_record_refire_exactly_once(repo, monkeypatch):
    record = _failed_fire(repo, monkeypatch, manifest_rows=3)
    barrier = threading.Barrier(2)
    errors: list = []

    def refresh():
        try:
            barrier.wait(timeout=10)
            fire.fire_status(record["fire_id"], cwd=str(repo))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=refresh) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert not errors
    assert len(_FakePopen._instances) == 1


@pytest.mark.parametrize("stage", ["landed", "phase-1-exec", "staged-with-phase"])
def test_error_max_turns_after_a_phase_ran_is_not_refired(repo, monkeypatch, stage):
    record = _failed_fire(repo, monkeypatch, manifest_rows=3)
    run_stage = Path(repo) / "state" / "warp" / _RUN / "run-stage.json"
    run_stage.write_text(
        json.dumps({"stage": "staged", "phase": stage} if stage == "staged-with-phase" else {"stage": stage}),
        encoding="utf-8",
    )

    status = fire.fire_status(record["fire_id"], cwd=str(repo))

    assert status["outcome"] == "failed" and status["failure_subtype"] == "error_max_turns"
    assert "refired_as" not in status
    assert _FakePopen._instances == []


def test_a_minted_run_with_no_phase_still_refires(repo, monkeypatch):
    record = _failed_fire(repo, monkeypatch, stage="minted", manifest_rows=2)

    status = fire.fire_status(record["fire_id"], cwd=str(repo))

    assert status["refired_as"] not in (None, "pending")
    assert len(_FakePopen._instances) == 1


def test_an_absent_manifest_doubles_the_failed_cap(repo, monkeypatch):
    record = _failed_fire(repo, monkeypatch)

    status = fire.fire_status(record["fire_id"], cwd=str(repo))

    assert _spawned_max_turns() == ["8"]
    assert _all_records(repo)[status["refired_as"]]["max_turns"] == 8


def test_a_corrupt_manifest_doubles_the_failed_cap(repo, monkeypatch):
    record = _failed_fire(repo, monkeypatch)
    manifest = Path(repo) / "state" / "warp" / _RUN / "manifest.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("{not json", encoding="utf-8")

    fire.fire_status(record["fire_id"], cwd=str(repo))

    assert _spawned_max_turns() == ["8"]


def test_the_refire_cap_never_drops_below_one_more_than_the_failed_cap(repo, monkeypatch):
    record = _failed_fire(repo, monkeypatch, manifest_rows=0)
    path = fire._record_path(fire._registry_dir(str(repo)), record["fire_id"])
    fire._write_record(path, {**json.loads(path.read_text(encoding="utf-8")), "max_turns": 40})

    fire.fire_status(record["fire_id"], cwd=str(repo))

    assert _spawned_max_turns() == ["41"]


def test_another_failure_subtype_is_not_refired(repo, monkeypatch):
    record = _failed_fire(repo, monkeypatch, manifest_rows=3)
    Path(record["log_path"]).write_text(
        json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True}) + "\n", encoding="utf-8")

    status = fire.fire_status(record["fire_id"], cwd=str(repo))

    assert status["outcome"] == "failed"
    assert "refired_as" not in status
    assert _FakePopen._instances == []


def test_a_refire_spawn_failure_is_recorded_and_not_retried(repo, monkeypatch):
    record = _failed_fire(repo, monkeypatch, manifest_rows=3)

    def boom(*_a, **_k):
        raise OSError("spawn denied")

    monkeypatch.setattr(fire, "fire_workflow", boom)
    first = fire.fire_status(record["fire_id"], cwd=str(repo))
    second = fire.fire_status(record["fire_id"], cwd=str(repo))

    assert "spawn denied" in first["refire_error"]
    assert "refired_as" not in first
    assert second["refire_error"] == first["refire_error"]
    assert notify._refire_owed(second) is False
