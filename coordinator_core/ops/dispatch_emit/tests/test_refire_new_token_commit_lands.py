"""A refire that mints a new run token: the commit stage's params are written and read under it.

The refire mints against the run's scratch script and records the resume script it launched in
`refire-launches.jsonl`; the commit prompt names that launched script. The writer
(`materialize_from_prompt`) and the commit guard's read of an existing params file
(`block_subagent_commit`) admit the same tokens through `chan.token_admitted`, and refuse every other."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.bash_guards import block_subagent_commit as guard
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir

pytestmark = pytest.mark.complete

RUN = "warp-2026-12-10-refire-commit-20261210T130728-83e8c2"
OTHER_RUN = "warp-2026-12-10-refire-commit-20261210T130729-aaaaaa"
RUN_SCRIPT = f"{RUN_DIR_ROOT}/{RUN}.workflow.mjs"
RESUME_SCRIPT = f"state/warp/{RUN}/resume-script.workflow.mjs"
_COMMIT_AGENT = "coordinator:git-commit-agent"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
    monkeypatch.setattr(guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123")
    monkeypatch.setattr(guard, "_read_backpointer_subagent_type", lambda root, agent_id: "")
    monkeypatch.setattr(guard, "_git_commit_agent_may_commit", lambda *a, **k: (False, ""))
    return tmp_path


def _refire(repo: Path, run_id: str = RUN) -> str:
    """The first launcher's halt, then a refire: a new token minted for the run script and the resume script logged."""
    run_token.mint(repo, run_id, f"{RUN_DIR_ROOT}/{run_id}.workflow.mjs")
    token = run_token.mint(repo, run_id, f"{RUN_DIR_ROOT}/{run_id}.workflow.mjs", carry_prior=True)
    rd = record_dir(repo, run_id)
    rd.mkdir(parents=True, exist_ok=True)
    hrr.write_refire_record(rd, repo / f"state/warp/{run_id}/resume-script.workflow.mjs", "stored", None, 1.0)
    return token


def _transcript(repo: Path, params: dict) -> str:
    d = repo / "proj" / "subagents" / "workflows" / "wf_x"
    d.mkdir(parents=True, exist_ok=True)
    block = chan.render_params_block(params)
    prompt = "\n".join("  " + ln for ln in ["Commit.", *block.split("\n")])
    f = d / "agent-a.jsonl"
    f.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n", encoding="utf-8")
    return str(f)


def _no_block_transcript(repo: Path) -> str:
    d = repo / "proj" / "subagents" / "workflows" / "wf_y"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "agent-b.jsonl"
    f.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "Commit."}}) + "\n", encoding="utf-8")
    return str(f)


def _argv(repo: Path) -> str:
    return f"coordinator-invoke dispatch.terminal_commit --params-file {chan.params_path(repo, RUN).as_posix()}"


def _commit(repo: Path, transcript: str):
    return envelope_of(
        guard.check(
            {
                "tool_name": "Bash",
                "tool_input": {"command": _argv(repo)},
                "session_id": "s",
                "cwd": None,
                "agent_id": "deadbeef0123",
                "agent_type": _COMMIT_AGENT,
                "transcript_path": transcript,
            }
        )
    )


def _params(token: str, script: str = RESUME_SCRIPT, run_id: str = RUN) -> dict:
    return {"script_path": script, "run_id": run_id, "run_token": token}


def test_a_refire_commit_is_admitted_and_its_params_are_written_under_the_new_token(repo: Path) -> None:
    token = _refire(repo)
    params = _params(token)
    assert _commit(repo, _transcript(repo, params)) is None
    assert json.loads(chan.params_path(repo, RUN).read_text(encoding="utf-8")) == params


def test_a_refire_commit_reads_an_existing_params_file_under_the_new_token(repo: Path) -> None:
    token = _refire(repo)
    path = chan.params_path(repo, RUN)
    assert chan.materialize(path, _params(token))
    assert _commit(repo, _no_block_transcript(repo)) is None


def test_the_guard_read_and_the_channel_writer_agree_on_every_token(repo: Path) -> None:
    token = _refire(repo)
    other = _refire(repo, OTHER_RUN)
    cases = [
        (token, RESUME_SCRIPT, RUN, True),
        (token, RUN_SCRIPT, RUN, True),
        (token, "scratch/warp/elsewhere.workflow.mjs", RUN, False),
        ("f" * 32, RESUME_SCRIPT, RUN, False),
        (other, RESUME_SCRIPT, RUN, False),
    ]
    for tok, script, run_id, admitted in cases:
        path = chan.params_path(repo, run_id)
        if path.exists():
            path.unlink()
        written = chan.materialize_from_prompt(repo, chan.render_params_block(_params(tok, script, run_id)))[1] is None
        if path.exists():
            path.unlink()
        assert chan.materialize(path, _params(tok, script, run_id))
        read = guard._prompt_sourced_params_admit_leg(path.as_posix(), str(repo), _no_block_transcript(repo)) is None
        assert (written, read) == (admitted, admitted), (tok, script)


@pytest.mark.parametrize(
    "token, script",
    [("f" * 32, RESUME_SCRIPT), ("a" * 32, "scratch/warp/other.workflow.mjs")],
    ids=["forged-token", "other-script"],
)
def test_a_token_the_refire_never_minted_is_refused_and_writes_nothing(repo: Path, token: str, script: str) -> None:
    _refire(repo)
    assert _commit(repo, _transcript(repo, _params(token, script))) is not None
    assert not chan.params_path(repo, RUN).exists()


def test_another_runs_refire_token_is_refused_for_this_run(repo: Path) -> None:
    _refire(repo)
    other = _refire(repo, OTHER_RUN)
    assert _commit(repo, _transcript(repo, _params(other))) is not None
    path = chan.params_path(repo, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    assert chan.materialize(path, _params(other))
    assert _commit(repo, _no_block_transcript(repo)) is not None


def test_a_run_with_no_refire_record_refuses_the_resume_script_spelling(repo: Path) -> None:
    token = run_token.mint(repo, RUN, RUN_SCRIPT)
    path = chan.params_path(repo, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    assert chan.materialize(path, _params(token))
    assert _commit(repo, _no_block_transcript(repo)) is not None


def test_the_ops_token_redeem_claims_the_refire_token_under_the_resume_script(repo: Path) -> None:
    token = _refire(repo)
    identity = run_token.redeem_claim(repo, RUN, token, RESUME_SCRIPT)
    assert identity is not None
    assert run_token.claim_pending(repo, RUN, token, RESUME_SCRIPT)
    assert run_token.holds_claim(repo, RUN, token, RESUME_SCRIPT, identity)
    assert run_token.release(repo, RUN, token, RESUME_SCRIPT)
    assert run_token.redeem(repo, RUN, token, RESUME_SCRIPT)
    assert not run_token.redeem(repo, RUN, token, RESUME_SCRIPT)


@pytest.mark.parametrize(
    "token, script",
    [("f" * 32, RESUME_SCRIPT), ("a" * 32, "scratch/warp/other.workflow.mjs"), (None, "scratch/warp/other.workflow.mjs")],
    ids=["forged-token", "other-script", "real-token-other-script"],
)
def test_the_ops_token_redeem_refuses_what_a_refire_never_minted(repo: Path, token: str | None, script: str) -> None:
    real = _refire(repo)
    assert not run_token.redeem(repo, RUN, token or real, script)
    assert run_token.is_live(repo, RUN)


def test_the_ops_token_redeem_refuses_another_runs_refire_token(repo: Path) -> None:
    _refire(repo)
    other = _refire(repo, OTHER_RUN)
    assert not run_token.redeem(repo, RUN, other, RESUME_SCRIPT)
