"""A session anchored in repo A that claimed a pickup in repo B can brief a successor in B."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path

import pytest

import coordinator_core.baton_assemble as ba
from coordinator_core.testing import git_setup
from coordinator_core.baton_assemble import TransportFailure
from coordinator_core.ops.session.record_pickup import _handler as record_pickup
from coordinator_core.session import harness_registry as hr
from coordinator_core.test_baton_assemble import _FAKE_OPERATOR_CONFIG, _write_artifact
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SID = "sess-cross-repo-anchor"
PID = 9101


def _git_init(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    # popup-intentional-last-resort: test-only real-git fixture
    git_setup.run(
        ["git", "init", "-q"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        timeout=20,
        **no_console_creationflags(),
    )


def _filetime_ticks(epoch: float) -> int:
    return int((epoch + hr._FILETIME_EPOCH_OFFSET_SEC) * hr._FILETIME_TICKS_PER_SEC)


@pytest.fixture()
def anchored_in_a(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    _git_init(repo_a)
    _git_init(repo_b)

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    (sessions_dir / f"{PID}.json").write_text(
        json.dumps(
            {
                "sessionId": SID,
                "pid": PID,
                "procStart": _filetime_ticks(time.time() - 60),
                "cwd": str(repo_a),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(hr, "registry_dir", lambda: sessions_dir)
    monkeypatch.setattr(
        "coordinator_core.session.core._resolve_claude_pid_from_env",
        lambda: ((PID, 0.0), "env-hit"),
    )
    monkeypatch.setattr(
        "coordinator_core.session.core.stable_pid_alive",
        lambda pid, stored_start_epoch="": True,
    )
    monkeypatch.setattr(ba, "resolve_operator_config", lambda: dict(_FAKE_OPERATOR_CONFIG))
    monkeypatch.setattr(ba, "resolve_repo_root", lambda *a, **k: repo_b)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SID)
    return repo_a, repo_b


def _handoff_in(repo: Path) -> Path:
    return _write_artifact(
        repo / "state" / "handoffs" / "h1.md",
        ["deliverable_id: DEL-XREPO-1", "initiative: init-xrepo"],
    )


def _pickup_in(repo: Path, artifact: Path) -> dict:
    return asyncio.run(
        record_pickup(
            {
                "sid": SID,
                "handoff_relpath": artifact.relative_to(repo).as_posix(),
                "repo_root": str(repo),
            },
            repo_root=None,
        )
    )


def test_brief_in_b_allowed_after_pickup_in_b_from_a_anchored_session(anchored_in_a) -> None:
    _, repo_b = anchored_in_a
    artifact = _handoff_in(repo_b)

    assert _pickup_in(repo_b, artifact)["exit_code"] == 0

    try:
        decision = ba.brief("handoff", str(artifact), repo_root=None).decision_object
    except TransportFailure as exc:
        pytest.fail(f"successor brief refused after a pickup claim in the same repo: {exc}")
    assert decision["gates"]["repo_identity"]["verdict"] != "MISMATCH"


def test_brief_in_b_still_refused_when_session_holds_no_claim_in_b(anchored_in_a) -> None:
    _, repo_b = anchored_in_a
    artifact = _handoff_in(repo_b)

    with pytest.raises(TransportFailure) as excinfo:
        ba.brief("handoff", str(artifact), repo_root=None)
    assert "MISMATCH" in str(excinfo.value)
