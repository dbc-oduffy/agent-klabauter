"""A run the peer-liveness reaper halts `wall_timeout` stops its launcher: the launcher's run token no
longer admits, the commit guard refuses a commit carrying it, a further stage stamp raises
`RunHalted`, and only the halted run's record-only commit (`halt_admits`) still passes."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.bash_guards import block_subagent_commit as guard
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RunHalted, record_dir, stamp_run_stage_at, write_run_stage_at
from coordinator_core.session import core as session_core

SELF = "5e1f0000-0000-4000-8000-0000000000a1"
PEER = "5e1f0000-0000-4000-8000-0000000000b2"
RUN = "run-peer"
SCRIPT = "peer.mjs"
OVER = wrd.RUN_WALL_TIMEOUT_SECONDS + 600
COMMIT_AGENT = "coordinator:git-commit-agent"


def _stamp(age_seconds: float) -> str:
    return datetime.fromtimestamp(time.time() - age_seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_PID", raising=False)
    session_core.init(SELF, cwd=str(root))
    session_core.init(PEER, cwd=str(root))
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(root))
    monkeypatch.setattr(guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123")
    monkeypatch.setattr(guard, "_read_backpointer_subagent_type", lambda r, agent_id: "")
    monkeypatch.setattr(guard, "_git_commit_agent_may_commit", lambda *a, **k: (False, ""))
    return root


def _launched_run(repo: Path) -> tuple[Path, str]:
    """A launcher's run alive past the wall bound and still active; returns its record dir and token."""
    peer = record_dir(repo, RUN)
    peer.mkdir(parents=True)
    (peer / "manifest.json").write_text(json.dumps({"rows": [], "doc_writes": []}), encoding="utf-8")
    token = run_token.mint(repo, RUN, SCRIPT, session_id=PEER)
    write_run_stage_at(peer, "staged", now=_stamp(OVER), session_id=PEER)
    data = json.loads((peer / "run-stage.json").read_text(encoding="utf-8"))
    data["last_activity_at"] = _stamp(0)
    (peer / "run-stage.json").write_text(json.dumps(data), encoding="utf-8")
    (peer / "resume.json").write_text("{}", encoding="utf-8")
    return peer, token


def _commit_check(token: str):
    params = {"script_path": SCRIPT, "incomplete_chunks": [], "run_id": RUN, "run_token": token}
    return envelope_of(
        guard.check(
            {
                "tool_name": "Bash",
                "tool_input": {"command": f"coordinator-invoke dispatch.terminal_commit '{json.dumps(params)}'"},
                "session_id": "s",
                "cwd": None,
                "agent_id": "deadbeef0123",
                "agent_type": COMMIT_AGENT,
            }
        )
    )


def _reap(repo: Path) -> None:
    assert wrd._live_peer_tail(repo, RUN, PEER, str(repo)) is False


def test_before_the_reaper_halts_the_launchers_token_and_commit_pass_and_stage_stamps_land(repo) -> None:
    peer, token = _launched_run(repo)
    assert run_token.admits(repo, RUN, token, SCRIPT)
    assert _commit_check(token) is None
    write_run_stage_at(peer, "staged", session_id=PEER)


def test_the_launchers_token_no_longer_admits_after_the_wall_timeout_halt(repo) -> None:
    peer, token = _launched_run(repo)
    _reap(repo)
    assert json.loads((peer / "halted.json").read_text(encoding="utf-8"))["halted"] == wrd.WALL_TIMEOUT
    assert run_token.admits(repo, RUN, token, SCRIPT) is False


def test_the_commit_guard_refuses_a_commit_carrying_the_halted_launchers_token(repo) -> None:
    _peer, token = _launched_run(repo)
    assert _commit_check(token) is None
    _reap(repo)
    assert _commit_check(token) is not None


@pytest.mark.parametrize("stage", ["minted", "staged", "executing"])
def test_a_further_stage_stamp_after_the_halt_raises_run_halted(repo, stage) -> None:
    peer, _token = _launched_run(repo)
    _reap(repo)
    with pytest.raises(RunHalted):
        write_run_stage_at(peer, stage)
    with pytest.raises(RunHalted):
        stamp_run_stage_at(peer, stage)


def test_the_halted_runs_record_only_commit_is_still_admitted(repo) -> None:
    peer, token = _launched_run(repo)
    _reap(repo)
    assert run_token.halt_admits(repo, RUN, token, SCRIPT) is True
    assert run_token.halt_admits(repo, RUN, "f" * 32, SCRIPT) is False
    write_run_stage_at(peer, "halted")
