"""Unit tests for percolate-round.py::_push_dest enclosing git root resolution.

Verifies that when `dest` is a subdirectory of a git repository (such as
`<repo>/coordinator_core`), `_push_dest` resolves the enclosing repository root
before calling `head_sha` and `_verified_manifest_push_head`.

Run: python -m pytest coordinator/bin/tests/test_percolate_round_push_dest_subdir.py -q
"""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_percolate_round() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "percolate_round_push_dest_subdir", _BIN_DIR / "percolate-round.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_mod = _load_percolate_round()


def test_push_dest_resolves_enclosing_git_root_for_subdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import coordinator_core.git.git_state as git_state

    repo_root = tmp_path / "mirror"
    (repo_root / ".git").mkdir(parents=True)
    dest = repo_root / "coordinator_core"
    dest.mkdir()

    expected_root = repo_root.resolve()
    expected_sha = "a" * 40
    calls: list[tuple[str, Any]] = []

    def fake_head_sha(repo: Path, *, fresh: bool = False) -> str:
        calls.append(("head_sha", (repo, fresh)))
        return expected_sha

    def fake_verified(root: Path, commit_sha: str) -> str:
        calls.append(("_verified_manifest_push_head", (root, commit_sha)))
        return commit_sha

    def fake_run(cmd: list[str], *, timeout: float, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "for-each-ref" in cmd:
            calls.append(("for-each-ref", cmd))
            return subprocess.CompletedProcess(
                cmd, 0, "*\torigin\trefs/heads/candidate\torigin\trefs/heads/candidate\n", ""
            )
        calls.append(("push", cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(git_state, "head_sha", fake_head_sha)
    monkeypatch.setattr(
        _mod,
        "_sibling_cli",
        lambda path: SimpleNamespace(_verified_manifest_push_head=fake_verified),
    )
    monkeypatch.setattr(_mod, "_run", fake_run)

    result = _mod._push_dest(str(dest))

    assert result.returncode == 0, result.stderr
    assert [name for name, _ in calls] == [
        "head_sha",
        "_verified_manifest_push_head",
        "for-each-ref",
        "push",
    ]
    assert calls[0][1] == (expected_root, True)
    assert calls[1][1] == (expected_root, expected_sha)
    assert calls[3][1] == [
        "git",
        "-C",
        str(expected_root),
        "-c",
        "credential.interactive=never",
        "push",
        "--",
        "origin",
        f"{expected_sha}:refs/heads/candidate",
    ]


def test_push_dest_resolves_enclosing_git_file_for_nested_subdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import coordinator_core.git.git_state as git_state

    repo_root = tmp_path / "worktree-mirror"
    repo_root.mkdir()
    (repo_root / ".git").write_text("gitdir: ../real.git\n", encoding="utf-8")
    dest = repo_root / "coordinator_core" / "nested" / "leaf"
    dest.mkdir(parents=True)

    expected_root = repo_root.resolve()
    expected_sha = "b" * 40
    seen_roots: list[Path] = []
    push_cmds: list[list[str]] = []

    def fake_head_sha(repo: Path, *, fresh: bool = False) -> str:
        seen_roots.append(repo)
        return expected_sha

    def fake_verified(root: Path, commit_sha: str) -> None:
        seen_roots.append(root)
        return None

    def fake_run(cmd: list[str], *, timeout: float, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        push_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(git_state, "head_sha", fake_head_sha)
    monkeypatch.setattr(
        _mod,
        "_sibling_cli",
        lambda path: SimpleNamespace(_verified_manifest_push_head=fake_verified),
    )
    monkeypatch.setattr(_mod, "_run", fake_run)

    result = _mod._push_dest(str(dest))

    assert result.returncode == 0, result.stderr
    assert seen_roots == [expected_root, expected_root]
    assert push_cmds == [
        ["git", "-C", str(expected_root), "-c", "credential.interactive=never", "push"]
    ]


def test_push_dest_refuses_subdir_without_enclosing_git_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "not-a-repo" / "coordinator_core"
    dest.mkdir(parents=True)
    if any((p / ".git").exists() for p in (dest.resolve(), *dest.resolve().parents)):
        pytest.skip("tmp_path resides inside a git repository")

    invoked: list[str] = []
    monkeypatch.setattr(
        _mod,
        "_sibling_cli",
        lambda path: SimpleNamespace(
            _verified_manifest_push_head=lambda root, sha: invoked.append("verify")
        ),
    )
    monkeypatch.setattr(
        _mod,
        "_run",
        lambda cmd, **kwargs: invoked.append("run"),
    )

    result = _mod._push_dest(str(dest))

    assert result.returncode == 1
    assert "final publish tree refused:" in result.stderr
    assert "cannot resolve destination HEAD" in result.stderr
    assert invoked == []
