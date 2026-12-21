"""The host's token check and the landing claim agree for a run whose token was re-bound between its two
engine scripts, and neither opens to another run, token or script."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract, run_token
from coordinator_core.ops.dispatch_emit.run_script import RESUME_SCRIPT_FILE
from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import render_params_block
from coordinator_core.ops.workflow_fire import finalizer

pytestmark = pytest.mark.complete

_RUN = "ask-20261220T120000-6cc4c2"
_SCRIPT = f"scratch/warp/{_RUN}.workflow.mjs"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    script = tmp_path / _SCRIPT
    script.parent.mkdir(parents=True)
    script.write_text("export const meta = {}\n", encoding="utf-8")
    ask_contract.record_dir(tmp_path, _RUN).mkdir(parents=True)
    return tmp_path


def _resume(repo: Path) -> str:
    return (ask_contract.record_dir(repo, _RUN) / RESUME_SCRIPT_FILE).as_posix()


def _agree(repo: Path, token: str, script: str) -> bool:
    admitted = run_token.claim_admits(repo, _RUN, token, script)
    assert (run_token.redeem_claim(repo, _RUN, token, script) is not None) is admitted
    return admitted


def test_resume_bound_token_is_admitted_under_the_runs_scratch_script(repo: Path) -> None:
    run_token.mint(repo, _RUN, _SCRIPT)
    token = run_token.bind_resume_token(repo, _RUN, _resume(repo))
    assert _agree(repo, token, _SCRIPT)


@pytest.mark.parametrize("carried_remints", [0, 1])
def test_the_launched_token_still_claims_after_a_rebind(repo: Path, carried_remints: int) -> None:
    launched = run_token.mint(repo, _RUN, _SCRIPT)
    run_token.bind_resume_token(repo, _RUN, _resume(repo))
    for _ in range(carried_remints):
        run_token.mint(repo, _RUN, _resume(repo), carry_prior=True)
    assert _agree(repo, launched, _SCRIPT)


@pytest.mark.parametrize("token,script", [("0" * 32, _SCRIPT), (None, "scratch/warp/other.workflow.mjs")])
def test_a_forged_token_or_foreign_script_is_refused(repo: Path, token, script: str) -> None:
    run_token.mint(repo, _RUN, _SCRIPT)
    bound = run_token.bind_resume_token(repo, _RUN, _resume(repo))
    assert not _agree(repo, token or bound, script)


def _landing(repo: Path, monkeypatch: pytest.MonkeyPatch, token: str):
    monkeypatch.setattr(finalizer, "durable_landing_contract", lambda root, contract, emitted: contract)
    monkeypatch.setattr(finalizer, "_position", lambda root: None)
    params = {"run_id": _RUN, "run_token": token, "script_path": _SCRIPT, "session_id": "parent",
              "repo_root": repo.as_posix(), "inline_review": {}}
    event = {"id": "r1", "prompt": render_params_block(params),
             "options": {"phase": "commit", "label": "commit", "agentType": "coordinator:git-commit-agent"}}
    record = {"repo_root": str(repo), "fire_id": "f1", "caller_session_id": "parent",
              "emitted_root": {"run_id": _RUN, "script_path": str((repo / _SCRIPT).resolve())}}
    return finalizer.ObservedLanding(event, record, {}, Path("reply.jsonl"))


def test_host_landing_accepts_a_resume_bound_token_for_its_scratch_root(repo: Path, monkeypatch) -> None:
    run_token.mint(repo, _RUN, _SCRIPT)
    token = run_token.bind_resume_token(repo, _RUN, _resume(repo))
    assert _landing(repo, monkeypatch, token).params["run_token"] == token


def test_host_landing_refuses_a_forged_token(repo: Path, monkeypatch) -> None:
    run_token.mint(repo, _RUN, _SCRIPT)
    with pytest.raises(finalizer.FinalizerRefused, match="commit assignment differs"):
        _landing(repo, monkeypatch, "0" * 32)
