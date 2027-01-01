"""dag's git-history cache builders spawn git only through run_git, and a timed-out result is bounded."""

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core import dag
from coordinator_core.git.run import GitResult

TIMED_OUT = GitResult(-1, "", "", True)


@pytest.fixture
def tmp_repo(tmp_path):
    (tmp_path / ".git").mkdir()
    return str(tmp_path)


@pytest.fixture
def no_raw_subprocess(monkeypatch):
    """Patch the subprocess module itself; dag may drop its own import."""
    reached = []

    def _boom(*args, **kwargs):
        reached.append(args)
        raise AssertionError("subprocess.run reached")

    monkeypatch.setattr(subprocess, "run", _boom)
    return reached


def _install_recorder(monkeypatch, responder):
    calls = []

    def _recorder(args, **kwargs):
        calls.append(list(args))
        return responder(list(args))

    monkeypatch.setattr(dag, "run_git", _recorder, raising=False)
    return calls


def test_timed_out_run_git_yields_none_without_raw_subprocess(
    monkeypatch, tmp_repo, no_raw_subprocess
):
    calls = _install_recorder(monkeypatch, lambda args: TIMED_OUT)

    assert dag.build_git_history_cache(tmp_repo) is None
    assert dag.build_persisted_git_history_cache(tmp_repo) is None
    assert calls, "no history spawn went through dag.run_git"
    assert no_raw_subprocess == []


def _healthy(args):
    if "log" in args and "--name-only" in args:
        return GitResult(0, "a/one.md\nb/two.md\n\na/one.md\n", "", False)
    if "--is-shallow-repository" in args:
        return GitResult(0, "false\n", "", False)
    if "config" in args:
        return GitResult(1, "", "", False)
    return GitResult(1, "", "", False)


def test_run_git_stdout_builds_paths_and_complete(monkeypatch, tmp_repo, no_raw_subprocess):
    calls = _install_recorder(monkeypatch, _healthy)

    cache = dag.build_git_history_cache(tmp_repo)

    assert cache is not None
    assert set(cache) == {"a/one.md", "b/two.md"}
    assert cache.complete is True
    assert calls
    assert no_raw_subprocess == []


def test_shallow_history_is_not_complete(monkeypatch, tmp_repo, no_raw_subprocess):
    def responder(args):
        if "--is-shallow-repository" in args:
            return GitResult(0, "true\n", "", False)
        return _healthy(args)

    _install_recorder(monkeypatch, responder)

    cache = dag.build_git_history_cache(tmp_repo)

    assert cache is not None
    assert set(cache) == {"a/one.md", "b/two.md"}
    assert cache.complete is False
    assert no_raw_subprocess == []


def test_persisted_build_matches_paths_and_complete(monkeypatch, tmp_repo, no_raw_subprocess):
    def responder(args):
        if "rev-parse" in args and "HEAD" in args:
            return GitResult(0, "deadbeef\n", "", False)
        return _healthy(args)

    _install_recorder(monkeypatch, responder)

    cache = dag.build_persisted_git_history_cache(tmp_repo)

    assert cache is not None
    assert set(cache) == {"a/one.md", "b/two.md"}
    assert cache.complete is True
    assert no_raw_subprocess == []


def test_timed_out_ever_tracked_is_false_without_raw_subprocess(
    monkeypatch, tmp_repo, no_raw_subprocess
):
    dag.invalidate_git_history_cache()
    calls = _install_recorder(monkeypatch, lambda args: TIMED_OUT)

    assert dag._git_path_ever_tracked("a/one.md", tmp_repo) is False
    assert calls
    assert no_raw_subprocess == []

    dag.invalidate_git_history_cache()
    _install_recorder(
        monkeypatch, lambda args: GitResult(0, "abc123\n", "", False)
    )
    assert dag._git_path_ever_tracked("a/one.md", tmp_repo) is True
    dag.invalidate_git_history_cache()


@pytest.mark.parametrize("timed_out_flag", ["--is-shallow-repository", "config"])
def test_timed_out_completeness_probe_is_incomplete(
    monkeypatch, tmp_repo, no_raw_subprocess, timed_out_flag
):
    def responder(args):
        if timed_out_flag in args:
            return TIMED_OUT
        return _healthy(args)

    _install_recorder(monkeypatch, responder)

    assert dag._git_history_is_complete(tmp_repo) is False
    assert no_raw_subprocess == []


def test_nonzero_log_exit_yields_none(monkeypatch, tmp_repo, no_raw_subprocess):
    calls = _install_recorder(monkeypatch, lambda args: GitResult(128, "", "fatal", False))

    assert dag.build_git_history_cache(tmp_repo) is None
    assert calls
    assert no_raw_subprocess == []


@pytest.mark.parametrize("delta_answers", [True, False])
def test_orphaned_tip_with_unfinished_rebuild(monkeypatch, tmp_repo, no_raw_subprocess, delta_answers):
    cache_file = Path(tmp_repo) / ".git" / "agent-klabauter-history-paths.json"
    cache_file.write_text(
        json.dumps({"tips": ["old"], "complete": True, "paths": ["kept.md", "orphaned.md"]}), encoding="utf-8"
    )

    def responder(args):
        if "rev-parse" in args:
            return GitResult(0, "new\n", "", False)
        if "rev-list" in args:
            return GitResult(0, "old\n", "", False)
        if "--not" not in args or not delta_answers:
            return TIMED_OUT
        dropped = args[-2:] == ["--not", "--all"]
        return GitResult(0, "orphaned.md\n" if dropped else "added.md\n", "", False)

    _install_recorder(monkeypatch, responder)

    cache = dag.build_persisted_git_history_cache(tmp_repo)

    stored = json.loads(cache_file.read_text(encoding="utf-8"))
    if delta_answers:
        assert set(cache) == {"kept.md", "added.md"}
        assert cache.complete is False
        assert stored["tips"] == ["new"]
    else:
        assert cache is None
        assert stored["tips"] == ["old"]
    assert no_raw_subprocess == []
