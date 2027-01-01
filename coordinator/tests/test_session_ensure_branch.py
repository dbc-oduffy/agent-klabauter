from __future__ import annotations

import os
import subprocess
import sys

import pytest
from pathlib import Path
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LIB_DIR = os.path.join(_PLUGIN_ROOT, "lib")
_BIN_LIB_DIR = os.path.join(_PLUGIN_ROOT, "bin", "lib")
for _p in (_LIB_DIR, _BIN_LIB_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import session_ensure_branch as seb  # noqa: E402


def _agent_klabauter_root() -> str:
    try:
        from cc_invoke import _resolve_agent_klabauter_root  # noqa: E402
    except ImportError:
        pytest.skip("cc_invoke not importable — agent-klabauter root resolution unavailable")
    try:
        return _resolve_agent_klabauter_root()
    except RuntimeError:
        pytest.skip("AGENT_KLABAUTER_ROOT unresolvable in this environment")


@pytest.fixture(autouse=True)
def _agent_klabauter_on_path() -> None:
    root = _agent_klabauter_root()
    if root not in sys.path:
        sys.path.insert(0, root)


_NO_CONSOLE = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def _run(cmd, cwd):
    return git_setup.run(cmd, cwd=cwd, capture_output=True, text=True, **_NO_CONSOLE)


@pytest.fixture
def sandbox_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    _run(["git", "init", "--bare", "-q", str(origin)], str(tmp_path))
    _run(["git", "clone", "-q", str(origin), str(work)], str(tmp_path))
    _run(["git", "config", "user.email", "t@t.com"], str(work))
    _run(["git", "config", "user.name", "T"], str(work))
    (work / "f.txt").write_text("x", encoding="utf-8")
    _run(["git", "add", "f.txt"], str(work))
    _run(["git", "commit", "-q", "-m", "init"], str(work))
    _run(["git", "push", "-q", "-u", "origin", "master"], str(work))
    _run(["git", "checkout", "-q", "-b", "main"], str(work))
    _run(["git", "push", "-q", "-u", "origin", "main"], str(work))
    monkeypatch.setenv("COORDINATOR_BRANCH_OWNER", "alice")
    monkeypatch.setenv("COORDINATOR_MACHINE", "testmachine")
    monkeypatch.chdir(work)
    return work


def _branches(work) -> str:
    return _run(["git", "branch"], str(work)).stdout


def test_on_main_zero_ahead_cuts_daily_branch(sandbox_repo) -> None:
    res = seb.session_ensure_branch(
        "testmachine", "2026-07-21", "main", "no", "0",
        env=dict(os.environ), stderr=sys.stderr,
    )
    assert res.result == "FRESH-CUT"
    assert res.new_branch == "alice/testmachine/2026-07-21"
    assert "alice/testmachine/2026-07-21" in _branches(sandbox_repo)


def test_parseable_span_branch_zero_ahead_is_noop(sandbox_repo) -> None:
    seb.session_ensure_branch(
        "testmachine", "2026-07-21", "main", "no", "0",
        env=dict(os.environ), stderr=sys.stderr,
    )
    res = seb.session_ensure_branch(
        "testmachine", "2026-07-21", "alice/testmachine/2026-07-21", "no", "0",
        env=dict(os.environ), stderr=sys.stderr,
    )
    assert res.result == ""
    assert res.new_branch == ""


def test_detached_head_collision_safe_suffix(sandbox_repo) -> None:
    seb.session_ensure_branch(
        "testmachine", "2026-07-21", "main", "no", "0",
        env=dict(os.environ), stderr=sys.stderr,
    )
    _run(["git", "checkout", "-q", "--detach", "HEAD"], str(sandbox_repo))
    res = seb.session_ensure_branch(
        "testmachine", "2026-07-21", "", "yes", "0",
        env=dict(os.environ), stderr=sys.stderr,
    )
    assert res.result == "FRESH-CUT"
    assert res.new_branch == "alice/testmachine/2026-07-21-2"


def test_nonspan_branch_with_commits_ahead_is_noop(sandbox_repo) -> None:
    _run(["git", "checkout", "-q", "-b", "feature/foo"], str(sandbox_repo))
    (sandbox_repo / "g.txt").write_text("y", encoding="utf-8")
    _run(["git", "add", "g.txt"], str(sandbox_repo))
    _run(["git", "commit", "-q", "-m", "wip"], str(sandbox_repo))

    res = seb.session_ensure_branch(
        "testmachine", "2026-07-21", "feature/foo", "no", "1",
        env=dict(os.environ), stderr=sys.stderr,
    )
    assert res.result == ""


def test_nonspan_branch_zero_ahead_cuts_daily_branch(sandbox_repo) -> None:
    _run(["git", "checkout", "-q", "-b", "feature/foo"], str(sandbox_repo))
    res = seb.session_ensure_branch(
        "testmachine", "2026-07-21", "feature/foo", "no", "0",
        env=dict(os.environ), stderr=sys.stderr,
    )
    assert res.result == "FRESH-CUT"
    assert res.new_branch == "alice/testmachine/2026-07-21"


class _FakeVerdict:
    def __init__(self, outcome, reason) -> None:
        self.outcome = outcome
        self.reason = reason


def test_refused_verdict_blocks_cut_and_leaves_branch_untouched(sandbox_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        seb,
        "_branch_mutation_verdict",
        lambda: (lambda **kw: _FakeVerdict("refused", "1 live peer session(s): abc123 (on main)")),
    )
    before = _branches(sandbox_repo)
    res = seb.session_ensure_branch(
        "testmachine", "2026-07-21", "main", "no", "0",
        env=dict(os.environ), stderr=sys.stderr,
    )
    assert res.result == "REFUSED-LIVE-PEERS"
    assert res.new_branch == ""
    assert _branches(sandbox_repo) == before
    assert "alice/testmachine/2026-07-21" not in _branches(sandbox_repo)


def test_unknown_verdict_treated_same_as_refused(sandbox_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        seb,
        "_branch_mutation_verdict",
        lambda: (lambda **kw: _FakeVerdict("unknown", "cannot resolve live-session set")),
    )
    before = _branches(sandbox_repo)
    res = seb.session_ensure_branch(
        "testmachine", "2026-07-21", "main", "no", "0",
        env=dict(os.environ), stderr=sys.stderr,
    )
    assert res.result == "REFUSED-LIVE-PEERS"
    assert res.new_branch == ""
    assert _branches(sandbox_repo) == before


def test_ok_verdict_cuts_as_before(sandbox_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        seb,
        "_branch_mutation_verdict",
        lambda: (lambda **kw: _FakeVerdict("ok", "no live peer sessions")),
    )
    res = seb.session_ensure_branch(
        "testmachine", "2026-07-21", "main", "no", "0",
        env=dict(os.environ), stderr=sys.stderr,
    )
    assert res.result == "FRESH-CUT"
    assert res.new_branch == "alice/testmachine/2026-07-21"
    assert "alice/testmachine/2026-07-21" in _branches(sandbox_repo)


def _commit(work, name: str) -> None:
    (work / name).write_text(name, encoding="utf-8")
    _run(["git", "add", name], str(work))
    _run(["git", "commit", "-q", "-m", name], str(work))


def _sha(work, rev: str) -> str:
    return _run(["git", "rev-parse", rev], str(work)).stdout.strip()


def test_boot_advances_a_day_branch_that_main_has_moved_past(sandbox_repo) -> None:
    work = sandbox_repo
    _run(["git", "checkout", "-q", "-b", "alice/testmachine/2026-07-21"], str(work))
    _commit(work, "on-day-branch.txt")
    _run(["git", "checkout", "-q", "main"], str(work))
    _run(["git", "merge", "-q", "--ff-only", "alice/testmachine/2026-07-21"], str(work))
    _commit(work, "on-main-after-merge.txt")

    head_before = _sha(work, "HEAD")
    res = seb.session_ensure_branch(
        "testmachine", "2026-07-21", "main", "no", "0",
        env=dict(os.environ), stderr=sys.stderr, caller="boot",
    )

    assert res.result == seb.ADVANCED_TO_HEAD
    assert res.new_branch == "alice/testmachine/2026-07-21"
    assert _current_branch(work) == "alice/testmachine/2026-07-21"
    assert _sha(work, "HEAD") == head_before
    assert _sha(work, "alice/testmachine/2026-07-21") == head_before


def test_boot_still_refuses_a_day_branch_carrying_commits_head_lacks(sandbox_repo) -> None:
    work = sandbox_repo
    _run(["git", "checkout", "-q", "-b", "alice/testmachine/2026-07-21"], str(work))
    _commit(work, "unmerged.txt")
    day_sha = _sha(work, "HEAD")
    _run(["git", "checkout", "-q", "main"], str(work))
    _commit(work, "diverged-on-main.txt")

    head_before = _sha(work, "HEAD")
    res = seb.session_ensure_branch(
        "testmachine", "2026-07-21", "main", "no", "0",
        env=dict(os.environ), stderr=sys.stderr, caller="boot",
    )

    assert res.result == "REFUSED-LIVE-PEERS"
    assert _current_branch(work) == "main"
    assert _sha(work, "HEAD") == head_before
    assert _sha(work, "alice/testmachine/2026-07-21") == day_sha


def test_boot_still_adopts_when_head_is_already_at_the_branch_tip(sandbox_repo) -> None:
    """THE UNCHANGED ARM. Equal shas keep taking ADOPTED-EXISTING, not the
    new one -- the repair must not swallow the every-boot routine case.
    """
    work = sandbox_repo
    _run(["git", "branch", "alice/testmachine/2026-07-21"], str(work))
    res = seb.session_ensure_branch(
        "testmachine", "2026-07-21", "main", "no", "0",
        env=dict(os.environ), stderr=sys.stderr, caller="boot",
    )
    assert res.result == seb.ADOPTED_EXISTING


@pytest.mark.parametrize("packed", [False, True])
def test_a_boot_reads_refs_itself_and_starts_git_only_to_switch(sandbox_repo, monkeypatch, packed) -> None:
    work, day = sandbox_repo, "alice/testmachine/2026-07-21"
    started = []
    real = subprocess.Popen

    def _boot() -> str:
        started.clear()
        with monkeypatch.context() as m:
            m.setattr(subprocess, "Popen", lambda argv, *a, **k: started.append(list(argv)) or real(argv, *a, **k))
            return seb.session_ensure_branch(
                "testmachine", "2026-07-21", "main", "no", "0",
                env=dict(os.environ), stderr=sys.stderr, caller="boot",
            ).result

    def _refs() -> None:
        if packed:
            _run(["git", "pack-refs", "--all"], str(work))

    _refs()
    assert _boot() == "FRESH-CUT"
    assert [argv[1:] for argv in started] == [["checkout", "-b", day]]

    _run(["git", "checkout", "-q", "main"], str(work))
    _refs()
    assert _boot() == seb.ADOPTED_EXISTING
    assert [argv[1:] for argv in started] == [["checkout", day]]


def _current_branch(work) -> str:
    return _run(["git", "branch", "--show-current"], str(work)).stdout.strip()
