"""Every stranded run state has one working exit: `dispatch.minted_run` abandon or `dispatch.resume_paused` succeeds,
or every refusal names `run_exit.working_exit(...)["command"]`."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import abandoned_runs, halt_pauses, halt_resume_build, halted_run, minted_run, run_exit
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests import _stranded_run_fixture as fixture


@pytest.fixture(autouse=True)
def _stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: False)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": []})

    def compose(root, run_id):
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": False, "no_native_path": "headless"})


def _seeded(tmp_path: Path, name: str, shape: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / name
    root.mkdir()
    fixture.seed(root, shape)
    monkeypatch.chdir(root)
    return root


@pytest.mark.parametrize("shape", fixture.SHAPES)
def test_a_stranded_state_has_one_working_exit(shape, tmp_path, monkeypatch):
    abandon_root = _seeded(tmp_path, f"a-{shape}", shape, monkeypatch)
    resume_root = _seeded(tmp_path, f"r-{shape}", shape, monkeypatch)
    exit_ = run_exit.working_exit(abandon_root, fixture.RUN)
    assert exit_["call"] in (run_exit.CALL_RESUME, run_exit.CALL_ABANDON) and exit_["command"]

    abandoned = minted_run._handler({"run_id": fixture.RUN, "action": "abandon"}, abandon_root)
    resumed = halt_pauses.resume_paused({"run_id": fixture.RUN}, resume_root)
    abandon_ok = abandoned.get("refusal") is None and abandoned.get("ok") is True
    resume_ok = resumed.get("exit_code") == 0

    if not (abandon_ok or resume_ok):
        assert exit_["command"] in (abandoned.get("refusal") or ""), (exit_, abandoned)
        assert exit_["command"] in (resumed.get("error") or ""), (exit_, resumed)


def test_an_executing_run_has_no_exit(tmp_path, monkeypatch):
    root = _seeded(tmp_path, "r", "resumed-stale-owner", monkeypatch)
    monkeypatch.setattr(halted_run, "fire_live", lambda r, run_id: True)
    assert run_exit.working_exit(root, fixture.RUN) == {"call": "none", "command": ""}


def test_a_landed_run_has_no_exit(tmp_path, monkeypatch):
    root = _seeded(tmp_path, "r", "resumed-stale-owner", monkeypatch)
    assert halted_run.mark_landed(record_dir(root, fixture.RUN), "b" * 40)
    assert run_exit.working_exit(root, fixture.RUN)["call"] == "none"


def test_a_halted_run_with_a_sizing_resumes_and_an_unreadable_one_abandons(tmp_path, monkeypatch):
    root = _seeded(tmp_path, "r", "status-absent-run-failed", monkeypatch)
    assert run_exit.working_exit(root, fixture.RUN)["call"] == "resume"
    (record_dir(root, fixture.RUN) / halted_run.HALTED_FILE).unlink()
    out = run_exit.working_exit(root, fixture.RUN)
    assert out["call"] == "abandon" and "dispatch.minted_run" in out["command"] and '"action":"abandon"' in out["command"]


def test_a_marker_with_a_sizing_but_no_halt_kind_abandons_and_one_with_it_resumes(tmp_path, monkeypatch):
    root = _seeded(tmp_path, "r", "status-absent-run-failed", monkeypatch)
    assert run_exit.working_exit(root, fixture.RUN)["call"] == "resume"
    fixture._rewrite(record_dir(root, fixture.RUN), lambda m: m.pop("halted", None))
    out = run_exit.working_exit(root, fixture.RUN)
    assert out["call"] == "abandon" and "dispatch.minted_run" in out["command"]
