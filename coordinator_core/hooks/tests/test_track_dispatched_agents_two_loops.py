"""Two hook calls of one session on two event loops in two threads.

Module under test: coordinator_core/hooks/track_dispatched_agents.py
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest

import coordinator_core.hooks.track_dispatched_agents as tda
from coordinator_core.session_hub_path import session_dir_for

SESSION_ID = "em-session-two-loops-1"
AGENT_IDS = ("aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb")
HOLD_SECS = 0.5
JOIN_SECS = 20.0


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    # A bare `.git` directory satisfies `git_common_dir` without a git process.
    (tmp_path / ".git").mkdir()
    return tmp_path


def _run_two_overlapping_calls(monkeypatch, repo: Path, held_name: str) -> int:
    """Run two `_handler` calls, the second starting while the first is inside `held_name`.

    Returns the largest number of calls that were inside `held_name` at once.
    """
    real = getattr(tda, held_name)
    first_inside = threading.Event()
    counter = threading.Lock()
    active = 0
    peak = 0

    def held(*args, **kwargs):
        nonlocal active, peak
        with counter:
            active += 1
            peak = max(peak, active)
            is_first = not first_inside.is_set()
            first_inside.set()
        try:
            if is_first:
                time.sleep(HOLD_SECS)
            return real(*args, **kwargs)
        finally:
            with counter:
                active -= 1

    monkeypatch.setattr(tda, held_name, held)
    errors: list[BaseException] = []

    def call(agent_id: str) -> None:
        params = {
            "session_id": SESSION_ID,
            "dispatched_agent_id": agent_id,
            "dispatched_model": "sonnet",
            "subagent_type": "coordinator:executor",
        }
        try:
            asyncio.run(tda._handler(params, repo_root=str(repo)))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=call, args=(a,), daemon=True) for a in AGENT_IDS]
    threads[0].start()
    assert first_inside.wait(JOIN_SECS)
    threads[1].start()
    for thread in threads:
        thread.join(JOIN_SECS)

    assert not any(thread.is_alive() for thread in threads), "a call never returned"
    assert errors == []
    return peak


def _recorded_agents(repo: Path) -> list[str]:
    dispatched = session_dir_for(repo / ".git", SESSION_ID) / "dispatched-agents.txt"
    return sorted(
        line.split("\t")[0] for line in dispatched.read_text(encoding="utf-8").splitlines()
    )


def test_two_loops_both_record_and_neither_hangs(monkeypatch, git_repo):
    _run_two_overlapping_calls(monkeypatch, git_repo, "_process_dispatched_locked")

    assert _recorded_agents(git_repo) == sorted(AGENT_IDS)


def test_two_loops_unlocked_fallback_is_still_serialized(monkeypatch, git_repo):
    def _raise(*args, **kwargs):
        raise OSError("no file lock")

    monkeypatch.setattr(tda, "locked_rmw", _raise)

    peak = _run_two_overlapping_calls(monkeypatch, git_repo, "_process_dispatched_sync")

    assert peak == 1
    assert _recorded_agents(git_repo) == sorted(AGENT_IDS)
