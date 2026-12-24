"""`ceremony.commit_v2` forwards `prefer_deliberate_stage` to `commit_paths`.

The SEMANTICS of that flag are `commit_paths`' and are pinned there
(`git/tests/test_action_guard_default_path.py`, legs (a) and (b)). What
commit_v2 added is plumbing, so that is what these assert -- re-running the
three-blob fixture here would pay a real `git init` to re-prove someone else's
contract.

Reported by example-game-repo-em 2026-09-01 (memo
`example-game-repo-em-close-ceremony-engine-defects-seven`, defect 6): the mechanism
existed and `safe_commit_offer` passed it, but callers of the OP had
`prefer_staged` -- which needs the diverging paths up front -- or nothing.
"""

from __future__ import annotations

import pytest

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.testing import git_setup
from pathlib import Path


def _spy(monkeypatch):
    seen: dict = {}

    def fake_commit_paths(*args, **kwargs):
        seen.update(kwargs)
        raise AssertionError("stop-after-capture")

    monkeypatch.setattr(commit_v2, "commit_paths", fake_commit_paths)
    return seen


def _call(repo_root, params):
    return commit_v2._handler(params, repo_root=repo_root)


def test_the_flag_reaches_commit_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen = _spy(monkeypatch)
    with pytest.raises(AssertionError, match="stop-after-capture"):
        _call(tmp_path / ".git", {
            "paths": ["a.md"],
            "message": "m",
            "prefer_deliberate_stage": True,
        })
    assert seen["prefer_deliberate_stage"] is True


def test_the_default_is_false_when_undeclared(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen = _spy(monkeypatch)
    with pytest.raises(AssertionError, match="stop-after-capture"):
        _call(tmp_path / ".git", {"paths": ["a.md"], "message": "m"})
    assert seen["prefer_deliberate_stage"] is False


def test_both_declarations_travel_together(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen = _spy(monkeypatch)
    with pytest.raises(AssertionError, match="stop-after-capture"):
        _call(tmp_path / ".git", {
            "paths": ["a.md", "b.md"],
            "message": "m",
            "prefer_staged": ["a.md"],
            "prefer_deliberate_stage": True,
        })
    assert seen["prefer_staged"] == ["a.md"]
    assert seen["prefer_deliberate_stage"] is True


def test_a_non_boolean_flag_is_refused_not_coerced(tmp_path: Path) -> None:
    """`"false"` is truthy. A flag deciding whose bytes land must refuse the
    string rather than read it as True. `isinstance(1, bool)` is False, so a
    JSON-RPC-delivered int is refused here too."""
    result = _call(tmp_path / ".git", {
        "paths": ["a.md"],
        "message": "m",
        "prefer_deliberate_stage": "false",
    })
    assert result["committed"] is False
    assert "prefer_deliberate_stage" in result["error"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_divergence_warning_names_the_shared_branch_remedy(tmp_path: Path) -> None:
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    def git(*args) -> None:
        git_setup.run(["git", *args], cwd=str(repo), check=True,
                       capture_output=True, **no_console_creationflags())

    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-q")
    git("config", "user.email", "t@t.example")
    git("config", "user.name", "t")
    (repo / "peer.md").write_bytes(b"seed\n")
    git("add", "--", "peer.md")
    git("commit", "-qm", "seed")

    (repo / "peer.md").write_bytes(b"peer staged this\n")
    git("add", "--", "peer.md")
    (repo / "peer.md").write_bytes(b"and then the worktree moved on\n")

    result = commit_v2._handler(
        {"paths": ["peer.md"], "message": "undeclared call"},
        repo_root=repo / ".git",
    )

    assert result["committed"] is True, result
    assert result["worktree_over_staged"] == ["peer.md"]
    warning = "\n".join(result["warnings"])
    assert "prefer_deliberate_stage" in warning
    assert "peer.md" in warning
