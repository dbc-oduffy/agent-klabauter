"""A raw ask submitted with a foreign `repo=` never reports a run id that `dispatch.minted_run` cannot find."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask_real_emit import _payload, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit import minted_run, op, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

pytestmark = pytest.mark.spawns_process


@pytest.fixture(autouse=True)
def _roomy_record_dir_deadline(monkeypatch):
    """A loaded suite can stall a real mkdir past the production IO deadline; these tests pin routing, not that deadline."""
    real = op.run_bounded

    def _roomy(label, fn, *args, **kwargs):
        kwargs["deadline"] = 30.0
        return real(label, fn, *args, **kwargs)

    monkeypatch.setattr(op, "run_bounded", _roomy)


def _git_repo(base: Path, name: str) -> Path:
    root = base / name
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs").mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return root


def _foreign_premint(repo: Path, foreign: Path) -> "tuple[str, dict]":  # noqa: F811
    """A run id minted in the foreign repo ahead of its emit, and the params the emit runs with."""
    run_id = run_token.new_ask_run_id()
    run_token.mint(foreign, run_id, f"scratch/warp/{run_id}.workflow.mjs", session_id="sess-real-emit", marker=True)
    params = {
        "ask": "add the widget", "ask_source": "relayed", "session_id": "sess-real-emit",
        "target_root": foreign.as_posix(), "preminted_run_id": run_id,
    }
    assert run_token._record_path(foreign, run_id).is_file()
    return run_id, params


def test_a_foreign_repo_mint_leaves_its_record_dir_where_minted_run_start_reads(repo, tmp_path):  # noqa: F811
    foreign = _git_repo(tmp_path, "foreign")
    run_id, params = _foreign_premint(repo, foreign)
    assert mod._default_emit(params, None)["run_id"] == run_id
    assert record_dir(foreign, run_id).is_dir()
    assert minted_run._handler({"run_id": run_id, "action": "start"}, foreign).get("refusal") is None


def test_a_foreign_repo_emit_that_fails_leaves_the_reported_run_answerable(repo, tmp_path, monkeypatch):  # noqa: F811
    foreign = _git_repo(tmp_path, "foreign")
    run_id, params = _foreign_premint(repo, foreign)
    monkeypatch.setattr(minted_run, "SCRIPT_WAIT_SECS", 0.0)

    def _cross_drive(*_a, **_kw):
        raise ValueError("path is on mount 'E:', start on mount 'C:'")

    monkeypatch.setattr(op, "_start_requirements", _cross_drive)
    with pytest.raises(ValueError, match="mount"):
        mod._default_emit(params, None)

    started = minted_run._handler({"run_id": run_id, "action": "start"}, foreign)
    assert started["ok"] is False
    assert not started["refusal"].startswith(minted_run.REFUSAL_NOT_FOUND), started
    assert "ValueError" in (record_dir(foreign, run_id) / "halted.json").read_text(encoding="utf-8")
    assert minted_run._handler({"run_id": run_id, "action": "abandon", "dry_run": True}, foreign)["ok"] is True


def test_a_handover_pending_emit_rolls_the_id_back_and_returns_its_reply(repo, tmp_path, monkeypatch):  # noqa: F811
    from coordinator_core.ops.dispatch_emit.requirements_ledger import HandoverPending

    foreign = _git_repo(tmp_path, "foreign")
    run_id, params = _foreign_premint(repo, foreign)
    pending = HandoverPending(5)

    def _held(*_a, **_kw):
        raise pending

    monkeypatch.setattr(op, "_start_requirements", _held)
    assert mod._default_emit(params, None) == pending.reply
    assert not (record_dir(foreign, run_id) / "halted.json").exists()
    assert not run_token._record_path(foreign, run_id).exists()


def test_a_staged_prompt_indeterminate_emit_rolls_the_id_back_and_returns_its_reply(repo, tmp_path, monkeypatch):  # noqa: F811
    foreign = _git_repo(tmp_path, "foreign")
    run_id, params = _foreign_premint(repo, foreign)
    indeterminate = op.StagedPromptWriteIndeterminate(foreign / "p.md")

    def _refused(*_a, **_kw):
        raise indeterminate

    monkeypatch.setattr(op, "_start_requirements", _refused)
    assert mod._default_emit(params, None) == indeterminate.reply
    assert not (record_dir(foreign, run_id) / "halted.json").exists()
    assert not run_token._record_path(foreign, run_id).exists()


def _halted(monkeypatch, **extra):
    from coordinator_core.ops.dispatch_emit import halted_run

    marker = {"status": halted_run.STATUS_HALTED, "halted": "criterion_not_met", "sizing_rel": "state/sizings/x.yaml", **extra}
    monkeypatch.setattr(halted_run, "read_strict", lambda _rd: marker)
    monkeypatch.setattr(halted_run, "_read", lambda _rd: marker)
    return marker


def _resume_reply(**extra):
    return {"exit_code": 0, "script_path": "/x/resume-script.workflow.mjs", "fire_args": {"repoRoot": "/x"}, **extra}


def test_direct_start_resumes_a_halted_run_through_resume_paused(tmp_path, monkeypatch):
    import time

    from coordinator_core.ops.dispatch_emit import halt_pauses

    _halted(monkeypatch)
    monkeypatch.setattr(halt_pauses, "resume_paused", lambda p, root: _resume_reply())
    env = mod._direct_start(tmp_path, "run-1", time.monotonic() + 5)
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert hso["updatedInput"] == {"scriptPath": "/x/resume-script.workflow.mjs", "args": {"repoRoot": "/x"}}
    assert "halted run run-1 resumed" in hso["permissionDecisionReason"]


def test_direct_start_refuses_a_revised_halted_run_whose_revision_was_not_applied(tmp_path, monkeypatch):
    import time

    from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run

    _halted(monkeypatch, **{halted_run.REVISED_AT_FIELD: "2026-12-05T00:00:00Z"})
    monkeypatch.setattr(halt_pauses, "resume_paused", lambda p, root: _resume_reply())
    assert mod._direct_start(tmp_path, "run-1", time.monotonic() + 5) is None
    monkeypatch.setattr(halt_pauses, "resume_paused", lambda p, root: _resume_reply(revision_applied=True))
    assert mod._direct_start(tmp_path, "run-1", time.monotonic() + 5) is not None


def test_direct_start_refuses_when_resume_paused_refuses(tmp_path, monkeypatch):
    import time

    from coordinator_core.ops.dispatch_emit import halt_pauses

    _halted(monkeypatch)
    monkeypatch.setattr(halt_pauses, "resume_paused", lambda p, root: {"exit_code": 1, "error": "no"})
    assert mod._direct_start(tmp_path, "run-1", time.monotonic() + 5) is None


def test_minted_run_start_on_a_halted_run_names_the_resume_command(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halt_pauses, run_exit

    _halted(monkeypatch)
    exit_ = run_exit.working_exit(tmp_path, "run-1")
    assert exit_["call"] == run_exit.CALL_RESUME
    assert exit_["command"] == halt_pauses.resume_command_for("run-1")


def test_minted_run_working_exit_names_no_resume_for_an_unhalted_run(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_run, run_exit

    monkeypatch.setattr(halted_run, "_read", lambda _rd: None)
    assert run_exit.working_exit(tmp_path, "run-1")["call"] != run_exit.CALL_RESUME
    monkeypatch.setattr(halted_run, "_read", lambda _rd: {"status": halted_run.STATUS_LANDED})
    assert run_exit.working_exit(tmp_path, "run-1") == {"call": run_exit.CALL_NONE, "command": ""}
