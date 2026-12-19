"""`_ahead_behind` retries a transient rev-list failure (bounded) and a persistent failure's
reason names the git command, exit code and stderr."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.git.run import GitResult  # noqa: E402
from percolate import dest_refresh  # noqa: E402


def _drive(monkeypatch, results):
    calls = []
    slept = []

    def fake_git(repo_root, args, *, remote=False):
        calls.append(list(args))
        return results[min(len(calls), len(results)) - 1]

    monkeypatch.setattr(dest_refresh, "_git", fake_git)
    monkeypatch.setattr(dest_refresh.time, "sleep", slept.append)
    return calls, slept


def test_transient_failure_is_retried_then_counts(monkeypatch, tmp_path):
    calls, slept = _drive(
        monkeypatch,
        [GitResult(1, "", "fatal: Unable to create index.lock", False), GitResult(0, "2\t5\n", "", False)],
    )
    assert dest_refresh._ahead_behind(tmp_path, "origin/candidate") == (2, 5, None)
    assert len(calls) == 2 and len(slept) == 1


def test_timeout_then_success_is_retried(monkeypatch, tmp_path):
    calls, _ = _drive(monkeypatch, [GitResult(-1, "", "", True), GitResult(0, "0\t0\n", "", False)])
    assert dest_refresh._ahead_behind(tmp_path, "origin/candidate") == (0, 0, None)
    assert len(calls) == 2


def test_persistent_failure_is_bounded_and_names_command_exit_and_stderr(monkeypatch, tmp_path):
    calls, slept = _drive(monkeypatch, [GitResult(128, "", "fatal: bad revision\nfatal: ambiguous", False)])
    ahead, behind, reason = dest_refresh._ahead_behind(tmp_path, "origin/candidate")
    assert (ahead, behind) == (None, None)
    assert len(calls) == dest_refresh._AHEAD_BEHIND_ATTEMPTS
    assert len(slept) == dest_refresh._AHEAD_BEHIND_ATTEMPTS - 1
    assert reason.startswith("could not compare HEAD with origin/candidate")
    assert "rev-list --left-right --count HEAD...origin/candidate" in reason
    assert "exit 128" in reason
    assert "fatal: bad revision | fatal: ambiguous" in reason
    assert "3 attempt(s)" in reason


def test_timeout_reason_says_timed_out(monkeypatch, tmp_path):
    _drive(monkeypatch, [GitResult(-1, "", "", True)])
    _, _, reason = dest_refresh._ahead_behind(tmp_path, "origin/candidate")
    assert "exit -1 (timed out)" in reason and "stderr: <empty>" in reason


def test_first_success_does_not_retry_or_sleep(monkeypatch, tmp_path):
    calls, slept = _drive(monkeypatch, [GitResult(0, "1\t0\n", "", False)])
    assert dest_refresh._ahead_behind(tmp_path, "origin/candidate") == (1, 0, None)
    assert len(calls) == 1 and slept == []


def test_unparseable_output_is_not_retried(monkeypatch, tmp_path):
    calls, _ = _drive(monkeypatch, [GitResult(0, "garbage", "", False)])
    _, _, reason = dest_refresh._ahead_behind(tmp_path, "origin/candidate")
    assert reason.startswith("unparseable rev-list output") and len(calls) == 1
