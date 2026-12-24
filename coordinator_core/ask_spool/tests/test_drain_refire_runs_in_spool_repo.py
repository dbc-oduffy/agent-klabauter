"""An engine-written refire with no recorded cwd is judged from the spool's repo, not the engine process's directory."""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.hooks import submit_engine_ask
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing.git_template import git_template_session, init_repo_from_template  # noqa: F401


@pytest.fixture
def repos(tmp_path, monkeypatch):
    made = []
    for name in ("spool-repo", "engine-cwd"):
        path = tmp_path / name
        path.mkdir()
        init_repo_from_template(path)
        made.append(path)
    monkeypatch.chdir(made[1])
    return made


def _payload(root) -> dict:
    return {"session_id": "pending-oracle", "tool_input": {"args": {"resume_run_id": "ask-x", "repo": str(root)}}}


def test_the_refire_resolves_its_own_repo_from_another_directory(repos) -> None:
    root, elsewhere = repos
    header = {"session_id": next(iter(drain._REFIRE_SESSIONS))}
    before = submit_engine_ask._repo_root(None, _payload(root))
    assert before is not None and before.resolve() == elsewhere.resolve()
    sent = drain._as_run_owner(root, header, _payload(root))
    own = submit_engine_ask._repo_root(None, sent)
    assert own is not None and own.resolve() == root.resolve()
    assert submit_engine_ask._cross_repo_refusal(root, own, False, False) is None


def test_a_real_submitters_payload_keeps_its_missing_cwd(repos) -> None:
    payload = _payload(repos[0])
    assert "cwd" not in drain._as_run_owner(repos[0], {"session_id": "019e-real"}, payload)
