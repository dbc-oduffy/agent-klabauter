"""A halted run of a multi-repo submission gets its halt marker in its own repo, and no other run gets one.

The result is the real output of a combined script run under node (C1's helpers), fed to the recorder."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core import workflow_watch
from coordinator_core.ops.dispatch_emit import ask_contract, halted_run
from coordinator_core.ops.dispatch_emit.returned_halt import land_returned_halt
from coordinator_core.hooks.tests.test_multi_repo_ask_nesting_depth_incident import _run, _submit  # noqa: F401
from coordinator_core.hooks.tests.test_submit_engine_ask_multi_ask_repo import _env, repos  # noqa: F401  (fixtures)

_HALT = "return { halted_by: { halted: 'stopped', exit_code: 1, committed: false } };"


def _marker(root: Path, run_id: str) -> Path:
    return ask_contract.record_dir(root, run_id) / halted_run.HALTED_FILE


def _result(repos, tmp_path, halting: dict):
    """(entry script, repo a, repo b, run ids by repo, script result) with the named runs returning a halt."""
    entry, a, b, ids = _submit(repos, {run_id: _HALT for run_id in halting})
    got = _run(entry, tmp_path)
    assert "error" not in got, got
    return entry, a, b, ids, got["out"]


def _markers(*roots_and_ids) -> list[str]:
    return sorted(run_id for root, run_id in roots_and_ids if _marker(root, run_id).is_file())


@pytest.mark.spawns_process
def test_a_halt_in_the_first_repo_lands_there_only(repos, tmp_path):
    entry, a, b, _ids, out = _result(repos, tmp_path, {"r0x0": 1})
    land_returned_halt(ask_contract.record_dir(a, "r0x0"), out, launched_at=time.time() - 60)
    assert _markers((a, "r0x0"), (b, "r1x0")) == ["r0x0"]


@pytest.mark.spawns_process
def test_a_halt_in_the_second_repo_lands_there_and_the_selected_run_gets_none(repos, tmp_path):
    entry, a, b, _ids, out = _result(repos, tmp_path, {"r1x0": 1})
    marker = land_returned_halt(ask_contract.record_dir(a, "r0x0"), out, launched_at=time.time() - 60)
    assert marker is None
    assert _markers((a, "r0x0"), (b, "r1x0")) == ["r1x0"]


@pytest.mark.spawns_process
def test_a_halt_in_both_repos_lands_in_each_and_returns_the_selected_marker(repos, tmp_path):
    entry, a, b, _ids, out = _result(repos, tmp_path, {"r0x0": 1, "r1x0": 1})
    marker = land_returned_halt(ask_contract.record_dir(a, "r0x0"), out, launched_at=time.time() - 60)
    assert marker == _marker(a, "r0x0")
    assert _markers((a, "r0x0"), (b, "r1x0")) == ["r0x0", "r1x0"]


@pytest.mark.spawns_process
def test_no_halt_marker_lands_when_no_run_halted(repos, tmp_path):
    entry, a, b, _ids, out = _result(repos, tmp_path, {})
    assert land_returned_halt(ask_contract.record_dir(a, "r0x0"), out, launched_at=time.time() - 60) is None
    assert _markers((a, "r0x0"), (b, "r1x0")) == []


@pytest.mark.spawns_process
def test_an_entry_naming_a_repo_with_no_matching_submission_writes_nothing_there(repos, tmp_path):
    entry, a, b, _ids, out = _result(repos, tmp_path, {"r0x0": 1})
    stranger = tmp_path / "stranger"
    stranger.mkdir()
    out["launchers"].append(
        {"repo": str(stranger), "result": {"parent_id": "p", "runs": [
            {"run_id": "r9x0", "status": "halted", "result": json.loads(json.dumps({"halted_by": {"halted": "stopped"}}))},
        ]}}
    )
    out["launchers"].insert(0, {"repo": None, "result": "not a dict"})
    land_returned_halt(ask_contract.record_dir(a, "r0x0"), out, launched_at=time.time() - 60)
    assert not (stranger / "state").exists()
    assert _markers((a, "r0x0")) == ["r0x0"]


@pytest.mark.spawns_process
def test_a_run_of_a_repo_the_submission_did_not_reach_gets_no_marker(repos, tmp_path):
    entry, a, b, _ids, out = _result(repos, tmp_path, {"r1x0": 1})
    from coordinator_core import warp_live

    submission = warp_live._submission_path(b, "r1x0")
    record = json.loads(submission.read_text(encoding="utf-8"))
    record["script_path"] = str(tmp_path / "another.workflow.mjs")
    submission.write_text(json.dumps(record), encoding="utf-8")
    land_returned_halt(ask_contract.record_dir(a, "r0x0"), out, launched_at=time.time() - 60)
    assert _markers((a, "r0x0"), (b, "r1x0")) == []


@pytest.mark.spawns_process
@pytest.mark.parametrize("halting, expected", [({"r0x0": 1}, ["r0x0"]), ({"r1x0": 1}, ["r1x0"]), ({"r0x0": 1, "r1x0": 1}, ["r0x0", "r1x0"])])
def test_the_watcher_lands_each_halt_from_a_third_repo_cwd(repos, tmp_path, monkeypatch, halting, expected):
    entry, a, b, _ids, out = _result(repos, tmp_path, halting)
    c = repos[2]
    parked = []
    monkeypatch.setattr(workflow_watch, "_park_halt_writes", lambda base, run_id, marker, script: parked.append((Path(base), run_id, marker)))
    monkeypatch.chdir(c)
    workflow_watch._write_returned_halt(json.dumps(out), str(entry))
    assert _markers((a, "r0x0"), (b, "r1x0")) == expected
    assert not (c / "state" / "warp").exists()
    assert [(base.resolve(), run_id) for base, run_id, _m in parked] == [(a.resolve(), "r0x0")]
