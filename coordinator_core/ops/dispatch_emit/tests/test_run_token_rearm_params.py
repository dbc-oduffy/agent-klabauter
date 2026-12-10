"""A run re-armed by a resume or a co-tenant re-mint keeps its first launcher's own token and params
valid, and refuses every token or script that run never held together."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.bash_guards import block_subagent_commit as guard
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan

_COMMIT_AGENT = "coordinator:git-commit-agent"
_RUN = "ask-1"
_SCRIPT_A = "scratch/warp/a.workflow.mjs"
_SCRIPT_B = "scratch/warp/b.workflow.mjs"
_SCRIPT_C = "scratch/warp/c.workflow.mjs"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
    monkeypatch.setattr(guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123")
    monkeypatch.setattr(guard, "_read_backpointer_subagent_type", lambda root, agent_id: "")
    monkeypatch.setattr(guard, "_git_commit_agent_may_commit", lambda *a, **k: (False, ""))
    return tmp_path


def _params(token: str, script: str) -> dict:
    return {"script_path": script, "run_id": _RUN, "run_token": token, "incomplete_chunks": []}


def _transcript(tmp_path: Path, params: dict) -> str:
    d = tmp_path / "proj" / "subagents" / "workflows" / "wf_x"
    d.mkdir(parents=True, exist_ok=True)
    block = chan.render_params_block(params)
    prompt = "\n".join("  " + ln for ln in ["Commit.", *block.split("\n")])
    f = d / "agent-a.jsonl"
    f.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n", encoding="utf-8")
    return str(f)


def _emitted_argv(repo: Path) -> str:
    return f"coordinator-invoke dispatch.terminal_commit --params-file {chan.params_path(repo, _RUN).as_posix()}"


def _check(repo: Path, transcript: str):
    return envelope_of(
        guard.check(
            {
                "tool_name": "Bash",
                "tool_input": {"command": _emitted_argv(repo)},
                "session_id": "s",
                "cwd": None,
                "agent_id": "deadbeef0123",
                "agent_type": _COMMIT_AGENT,
                "transcript_path": transcript,
            }
        )
    )


def _reason(verdict) -> str:
    return verdict["hookSpecificOutput"]["permissionDecisionReason"]


def _rearm(repo: Path, *scripts: str) -> list[str]:
    """Mint the run under each script in order, each a carry_prior re-emit of the same run id."""
    return [run_token.mint(repo, _RUN, s, carry_prior=True) for s in scripts]


@pytest.mark.parametrize(
    "scripts",
    [(_SCRIPT_A, _SCRIPT_B), (_SCRIPT_A, _SCRIPT_B, _SCRIPT_C)],
    ids=["resume", "resume-then-co-tenant"],
)
def test_first_launchers_own_token_stays_own_after_rearm(repo, scripts) -> None:
    token_a, *_ = _rearm(repo, *scripts)
    assert run_token.halt_own_token(repo, _RUN, token_a, _SCRIPT_A)


@pytest.mark.parametrize(
    "scripts",
    [(_SCRIPT_A, _SCRIPT_B), (_SCRIPT_A, _SCRIPT_B, _SCRIPT_C)],
    ids=["resume", "resume-then-co-tenant"],
)
def test_params_block_of_first_launcher_materializes_after_rearm(repo, scripts) -> None:
    token_a, *_ = _rearm(repo, *scripts)
    prompt = chan.render_params_block(_params(token_a, _SCRIPT_A))
    path, leg = chan.materialize_from_prompt(repo, prompt)
    assert leg is None
    assert path == chan.params_path(repo, _RUN)
    assert json.loads(path.read_text(encoding="utf-8"))["run_token"] == token_a


@pytest.mark.parametrize(
    "scripts",
    [(_SCRIPT_A, _SCRIPT_B), (_SCRIPT_A, _SCRIPT_B, _SCRIPT_C)],
    ids=["resume", "resume-then-co-tenant"],
)
def test_guard_admits_first_launchers_commit_leg_after_rearm(repo, scripts) -> None:
    token_a, *_ = _rearm(repo, *scripts)
    verdict = _check(repo, _transcript(repo, _params(token_a, _SCRIPT_A)))
    assert verdict is None, _reason(verdict) if verdict else ""
    assert chan.params_path(repo, _RUN).exists()


def test_latest_launchers_own_commit_leg_is_admitted(repo) -> None:
    *_, token_c = _rearm(repo, _SCRIPT_A, _SCRIPT_B, _SCRIPT_C)
    assert run_token.halt_own_token(repo, _RUN, token_c, _SCRIPT_C)
    assert _check(repo, _transcript(repo, _params(token_c, _SCRIPT_C))) is None


@pytest.mark.parametrize("scripts", [(_SCRIPT_A, _SCRIPT_B), (_SCRIPT_A, _SCRIPT_B, _SCRIPT_C)])
def test_first_token_with_a_script_it_was_not_minted_for_is_refused(repo, scripts) -> None:
    token_a, *_ = _rearm(repo, *scripts)
    assert not run_token.halt_own_token(repo, _RUN, token_a, _SCRIPT_B)
    assert not run_token.halt_own_token(repo, _RUN, token_a, _SCRIPT_C)
    _, leg = chan.materialize_from_prompt(repo, chan.render_params_block(_params(token_a, _SCRIPT_B)))
    assert leg == "params-token"
    assert not chan.params_path(repo, _RUN).exists()
    assert _check(repo, _transcript(repo, _params(token_a, _SCRIPT_B))) is not None


@pytest.mark.parametrize("scripts", [(_SCRIPT_A, _SCRIPT_B), (_SCRIPT_A, _SCRIPT_B, _SCRIPT_C)])
def test_a_token_never_minted_for_the_run_is_refused(repo, scripts) -> None:
    _rearm(repo, *scripts)
    foreign = "f" * 32
    for script in (_SCRIPT_A, *scripts):
        assert not run_token.halt_own_token(repo, _RUN, foreign, script)
    _, leg = chan.materialize_from_prompt(repo, chan.render_params_block(_params(foreign, _SCRIPT_A)))
    assert leg == "params-token"
    verdict = _check(repo, _transcript(repo, _params(foreign, _SCRIPT_A)))
    assert verdict is not None


def test_prior_chain_is_capped_and_the_oldest_token_ages_out(repo) -> None:
    scripts = [f"scratch/warp/s{i}.workflow.mjs" for i in range(run_token.MAX_PRIOR + 3)]
    tokens = _rearm(repo, *scripts)
    assert not run_token.halt_own_token(repo, _RUN, tokens[0], scripts[0])
    assert run_token.halt_own_token(repo, _RUN, tokens[-1], scripts[-1])
    assert run_token.halt_own_token(repo, _RUN, tokens[-1 - run_token.MAX_PRIOR], scripts[-1 - run_token.MAX_PRIOR])
