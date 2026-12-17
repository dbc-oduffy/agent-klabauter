"""A resumed run's land_run params are rebound to the newest launcher script when the run's token is
bound there, and a token never bound to that script stays refused."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.bash_guards import block_subagent_commit as guard
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.ops.dispatch_emit import ask_contract, run_token
from coordinator_core.ops.dispatch_emit.run_script import RESUME_SCRIPT_FILE
from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan

_COMMIT_AGENT = "coordinator:git-commit-agent"
_RUN = "ask-1"
_SCRIPT = "scratch/warp/ask-1.workflow.mjs"


def _resume_script(repo: Path) -> str:
    return (ask_contract.record_dir(repo, _RUN) / RESUME_SCRIPT_FILE).as_posix()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
    monkeypatch.setattr(guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123")
    monkeypatch.setattr(guard, "_read_backpointer_subagent_type", lambda root, agent_id: "")
    monkeypatch.setattr(guard, "_git_commit_agent_may_commit", lambda *a, **k: (False, ""))
    return tmp_path


def _transcript(tmp_path: Path, params: dict) -> str:
    d = tmp_path / "proj" / "subagents" / "workflows" / "wf_x"
    d.mkdir(parents=True, exist_ok=True)
    block = chan.render_params_block(params)
    prompt = "\n".join("  " + ln for ln in ["Commit.", *block.split("\n")])
    f = d / "agent-a.jsonl"
    f.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n", encoding="utf-8")
    return str(f)


def _no_block_transcript(tmp_path: Path) -> str:
    d = tmp_path / "proj2" / "subagents" / "workflows" / "wf_y"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "agent-a.jsonl"
    f.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "Commit."}}) + "\n", encoding="utf-8")
    return str(f)


def _land_run_argv(repo: Path) -> str:
    path = chan.params_path(repo, _RUN).as_posix()
    return f"coordinator-invoke dispatch.land_run --params-file {path} --repo {repo.as_posix()}"


def _check(cmd: str, transcript: str):
    return envelope_of(
        guard.check(
            {
                "tool_name": "Bash",
                "tool_input": {"command": cmd},
                "session_id": "s",
                "cwd": None,
                "agent_id": "deadbeef0123",
                "agent_type": _COMMIT_AGENT,
                "transcript_path": transcript,
            }
        )
    )


def _record_launcher(repo: Path, script: str) -> None:
    rd = repo / "state" / "warp" / _RUN
    rd.mkdir(parents=True, exist_ok=True)
    with open(rd / "refire-launches.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"script_path": script, "launched_at": 1.0, "kind": "resume"}) + "\n")


def _resumed(repo: Path) -> str:
    run_token.mint(repo, _RUN, _SCRIPT)
    token = run_token.bind_resume_token(repo, _RUN, _resume_script(repo))
    assert token
    _record_launcher(repo, _resume_script(repo))
    return token


def _written(repo: Path) -> dict:
    return json.loads(chan.params_path(repo, _RUN).read_text(encoding="utf-8"))


def test_a_prompt_naming_the_old_script_is_rebound_to_the_resume_script_and_admitted(repo) -> None:
    token = _resumed(repo)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token}
    assert _check(_land_run_argv(repo), _transcript(repo, params)) is None
    written = _written(repo)
    assert written["script_path"] == _resume_script(repo)
    assert run_token.admits(repo, _RUN, token, written["script_path"])


def test_an_existing_file_naming_the_old_script_is_rebound_and_admitted(repo) -> None:
    token = _resumed(repo)
    assert chan.materialize(chan.params_path(repo, _RUN), {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token})
    assert _check(_land_run_argv(repo), _no_block_transcript(repo)) is None
    written = _written(repo)
    assert written["script_path"] == _resume_script(repo)
    assert run_token.admits(repo, _RUN, token, written["script_path"])


def test_a_prompt_already_naming_the_resume_script_is_admitted_unchanged(repo) -> None:
    token = _resumed(repo)
    params = {"script_path": _resume_script(repo), "run_id": _RUN, "run_token": token}
    assert _check(_land_run_argv(repo), _transcript(repo, params)) is None
    assert _written(repo)["script_path"] == _resume_script(repo)


@pytest.mark.parametrize("via_file", [False, True], ids=["prompt", "existing-file"])
def test_a_token_never_bound_to_the_launcher_script_is_still_refused(repo, via_file) -> None:
    _resumed(repo)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": "0" * 32}
    chan.params_path(repo, _RUN).parent.mkdir(parents=True, exist_ok=True)
    if via_file:
        assert chan.materialize(chan.params_path(repo, _RUN), params)
        transcript = _no_block_transcript(repo)
    else:
        transcript = _transcript(repo, params)
    verdict = _check(_land_run_argv(repo), transcript)
    assert verdict is not None
    assert _resume_script(repo) in verdict["hookSpecificOutput"]["permissionDecisionReason"]
    if not via_file:
        assert not chan.params_path(repo, _RUN).exists()
    else:
        assert _written(repo)["script_path"] == _SCRIPT


def test_no_launcher_record_leaves_params_unchanged(repo) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT)
    params = {"script_path": _SCRIPT, "run_id": _RUN, "run_token": token}
    assert chan.rebound_params(repo, params) is params
    assert chan.rebound_params(repo, {**params, "run_token": "0" * 32}) is None
