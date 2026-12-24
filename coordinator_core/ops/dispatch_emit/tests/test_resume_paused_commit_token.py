"""The runToken dispatch.resume_paused returns is the one the resumed run's commit leg presents, and
block_subagent_commit admits that leg's terminal_commit params."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.bash_guards import block_subagent_commit as guard
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.ops.dispatch_emit import ask_compose, halt_pauses, halt_resume_build, halted_run, run_token
from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir

pytestmark = pytest.mark.complete

REL = "state/sizings/2026-10-16-refire-c2.yaml"
RUN = "warp-2026-10-16-refire-c2-20260101T000000-aaaaaa"
BASE = "a" * 40
_COMMIT_AGENT = "coordinator:git-commit-agent"
_ORIGINAL = f"{RUN_DIR_ROOT}/{RUN}.workflow.mjs"
_RESUME = f"state/warp/{RUN}/{halt_resume_build.COMPOSED_SCRIPT_FILE}"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: "return { ready: [] };\n")
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-refire-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-16", "mode": "pm"}},
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    def compose(root, run_id):
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda script, args, run_id: {"native": False})
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
    monkeypatch.setattr(guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123")
    monkeypatch.setattr(guard, "_read_backpointer_subagent_type", lambda root, agent_id: "")
    monkeypatch.setattr(guard, "_git_commit_agent_may_commit", lambda *a, **k: (False, ""))
    return tmp_path


def _halt(repo: Path) -> None:
    halted_run.write_halt_marker(record_dir(repo, RUN), halted="criterion_not_met", sizing_rel=REL, run_base_sha=BASE)


def _resume(repo: Path) -> str:
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 0, reply
    return reply["fire_args"]["runToken"]


def _transcript(tmp_path: Path, params: dict) -> str:
    d = tmp_path / "proj" / "subagents" / "workflows" / "wf_x"
    d.mkdir(parents=True, exist_ok=True)
    block = chan.render_params_block(params)
    prompt = "\n".join("  " + ln for ln in ["Commit.", *block.split("\n")])
    f = d / "agent-a.jsonl"
    f.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n", encoding="utf-8")
    return str(f)


def _commit_leg(repo: Path, token: str, script: str):
    params = {"script_path": script, "run_id": RUN, "run_token": token, "incomplete_chunks": []}
    argv = f"coordinator-invoke dispatch.terminal_commit --params-file {chan.params_path(repo, RUN).as_posix()}"
    return envelope_of(
        guard.check(
            {
                "tool_name": "Bash", "tool_input": {"command": argv}, "session_id": "s", "cwd": None,
                "agent_id": "deadbeef0123", "agent_type": _COMMIT_AGENT,
                "transcript_path": _transcript(repo, params),
            }
        )
    )


def _reason(verdict) -> str:
    return verdict["hookSpecificOutput"]["permissionDecisionReason"]


def test_tokenless_paused_run_resumes_and_its_commit_leg_is_admitted(repo: Path) -> None:
    _halt(repo)
    token = _resume(repo)
    verdict = _commit_leg(repo, token, _RESUME)
    assert verdict is None, _reason(verdict) if verdict else ""
    assert chan.params_path(repo, RUN).exists()


def test_run_holding_a_token_for_its_original_script_resumes_and_commits_from_the_resume_script(repo: Path) -> None:
    original = run_token.mint(repo, RUN, _ORIGINAL, sizing_rel=REL)
    assert run_token.escrow(repo, RUN, original)
    _halt(repo)
    token = _resume(repo)
    verdict = _commit_leg(repo, token, _RESUME)
    assert verdict is None, _reason(verdict) if verdict else ""


def test_an_escrow_minted_before_the_halt_marker_is_reminted_for_the_resume_script(repo: Path) -> None:
    original = run_token.mint(repo, RUN, _ORIGINAL, sizing_rel=REL)
    assert run_token.escrow(repo, RUN, original)
    _halt(repo)
    token = _resume(repo)
    assert token != original
    assert run_token.escrowed(repo, RUN) == token
    # The guard still admits a run's own halted token (the halt-record commit); the product-commit gate does not.
    assert not run_token.admits(repo, RUN, original, _RESUME)


def test_the_resume_token_presented_with_a_script_it_was_not_minted_for_is_refused(repo: Path) -> None:
    _halt(repo)
    token = _resume(repo)
    # The guard also admits the run's own scratch-script spelling (`halt_own_token`); the product-commit gate does not.
    assert not run_token.admits(repo, RUN, token, _ORIGINAL)
    assert _commit_leg(repo, token, f"{RUN_DIR_ROOT}/another-run.workflow.mjs") is not None
    assert _commit_leg(repo, "f" * 32, _RESUME) is not None


def test_a_held_token_already_bound_to_the_resume_script_is_kept(repo: Path) -> None:
    _halt(repo)
    held = run_token.mint(repo, RUN, _RESUME, sizing_rel=REL)
    assert run_token.escrow(repo, RUN, held)
    assert _resume(repo) == held


def test_a_resume_with_no_bindable_token_is_refused_naming_the_token_and_resumes_nothing(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _halt(repo)
    monkeypatch.setattr(run_token, "bind_resume_token", lambda *a, **k: None)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1
    assert "runToken" not in reply.get("fire_args", {})
    assert "no run token could be bound" in reply["error"]
    assert not (record_dir(repo, RUN) / halted_run.RESUME_REQUESTED_FILE).exists()
    assert (halted_run.read_strict(record_dir(repo, RUN)) or {}).get("status") == "halted"


def test_every_exit_zero_resume_reply_carries_the_run_token(repo: Path) -> None:
    _halt(repo)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 0 and reply["fire_args"]["runToken"]


def test_workflow_fire_default_executor_forwards_args_to_fire_workflow(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.workflow_fire import authority, fire, op

    seen: list = []
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("verified-test-em", "em", {}))
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: repo)
    monkeypatch.setattr(fire, "fire_workflow", lambda *a, **kw: seen.append(kw) or {"fire_id": "f1", "state": "running"})
    for given, expected in (({"runToken": "t"}, {"runToken": "t"}), ("not-a-dict", None), (None, None)):
        params = {"script_path": "run.mjs", "executor": "claude", "backend": "claude"}
        if given is not None:
            params["args"] = given
        op._workflow_fire(params, repo)
        assert seen[-1]["args"] == expected
