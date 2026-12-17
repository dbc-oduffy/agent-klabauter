"""`ask_script_bytes_probe --compose-only --repo-root`: the repo root is threaded through and a compose refusal is reported as JSON."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.benchmarks import ask_script_bytes_probe as probe
from coordinator_core.ops.dispatch_emit import halt_resume_build
from coordinator_core.ops.dispatch_emit.ask_compose import _OverCap


def test_over_cap_refusal_is_reported_as_json_and_the_given_root_is_used(tmp_path, monkeypatch) -> None:
    seen: list = []

    def refuse(root, run_id, out_dir):
        seen.append(Path(root))
        raise _OverCap("composed ask script is over the cap: 688207 bytes")

    monkeypatch.setattr(halt_resume_build, "compose_only", refuse)
    result = probe.compose_only_arm("run-x", tmp_path / "out", tmp_path)
    assert seen == [tmp_path]
    assert result["under_cap"] is False
    assert "688207" in result["over_cap_refusal"]
    assert result["cap"] == probe.COMPOSE_ONLY_CAP
    assert result["run_id"] == "run-x"
    json.dumps(result)


def test_success_threads_repo_root_to_compose_and_has_no_refusal_key(tmp_path, monkeypatch) -> None:
    seen: list = []

    def ok(root, run_id, out_dir):
        seen.append(Path(root))
        return {"bytes": 1000, "staged": 0, "worker_scope": {"rows": ["C1"], "agents": []}}

    monkeypatch.setattr(halt_resume_build, "compose_only", ok)
    result = probe.compose_only_arm("run-x", tmp_path / "out", tmp_path)
    assert seen == [tmp_path]
    assert result["bytes"] == 1000
    assert result["under_cap"] is True
    assert "over_cap_refusal" not in result


def test_children_are_reported_and_an_over_ceiling_child_makes_the_run_not_under_cap(tmp_path, monkeypatch) -> None:
    def composed(children):
        return lambda root, run_id, out_dir: {"bytes": 1000, "staged": 0, "children": children, "worker_scope": {"rows": [], "agents": []}}

    fits = [{"name": "phases/a.phase-x.workflow.mjs", "bytes": 10, "under_cap": True}]
    monkeypatch.setattr(halt_resume_build, "compose_only", composed(fits))
    result = probe.compose_only_arm("run-x", tmp_path / "out", tmp_path)
    assert (result["children"], result["under_cap"]) == (fits, True)
    monkeypatch.setattr(halt_resume_build, "compose_only", composed(fits + [{"name": "b", "bytes": 10**9, "under_cap": False}]))
    assert probe.compose_only_arm("run-x", tmp_path / "out", tmp_path)["under_cap"] is False
    monkeypatch.setattr(halt_resume_build, "compose_only", composed([]))
    assert probe.compose_only_arm("run-x", tmp_path / "out", tmp_path)["children"] == []


def test_a_non_compose_error_still_propagates(tmp_path, monkeypatch) -> None:
    def boom(root, run_id, out_dir):
        raise ValueError("no halted marker")

    monkeypatch.setattr(halt_resume_build, "compose_only", boom)
    with pytest.raises(ValueError):
        probe.compose_only_arm("run-x", tmp_path / "out", tmp_path)


def test_main_reads_repo_root_flag(tmp_path, monkeypatch, capsys) -> None:
    seen: dict = {}

    def fake(run_id, out, repo_root=probe._REPO_ROOT):
        seen["root"] = repo_root
        return {"run_id": run_id}

    monkeypatch.setattr(probe, "compose_only_arm", fake)
    probe.main(["--compose-only", "--resume-run", "r", "--out", str(tmp_path), "--repo-root", str(tmp_path / "h")])
    assert seen["root"] == tmp_path / "h"
    probe.main(["--compose-only", "--resume-run", "r", "--out", str(tmp_path)])
    assert seen["root"] == probe._REPO_ROOT
    capsys.readouterr()
