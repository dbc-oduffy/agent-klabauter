"""distill.refused_repos: a listed repo is never disposed of, and an unreadable list refuses the call."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from coordinator_core.lifecycle import git_common_dir
from coordinator_core.ops import _distill_refused_repos as mod
from coordinator_core.ops import distill_apply_disposal as disposal


def _answers(monkeypatch: pytest.MonkeyPatch, rc: int, out: str = "", err: str = "") -> None:
    monkeypatch.setattr(mod, "resolve_machine_local_cli", lambda: "machine-local")
    monkeypatch.setattr(
        mod.subprocess, "run", lambda argv, **_kw: subprocess.CompletedProcess(argv, rc, out, err)
    )


@pytest.mark.parametrize("words", ["not found in registry", "is declared but not set"])
def test_an_absent_key_lists_nothing(tmp_path: Path, monkeypatch, words: str) -> None:
    _answers(monkeypatch, 1, err=f"machine-local: key 'distill.refused_repos' {words}")
    mod.require_not_refused([tmp_path])


def test_a_box_without_the_cli_lists_nothing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(mod, "resolve_machine_local_cli", lambda: None)
    mod.require_not_refused([tmp_path])


@pytest.mark.parametrize(
    ("rc", "out", "err"),
    [
        (0, "\n", ""),
        (0, "relative/repo\n", ""),
        (0, "/no/such/folder\n", ""),
        (1, "", "Traceback (most recent call last): boom"),
        (2, "", "registry.toml: broken"),
    ],
    ids=["blank", "relative", "missing-folder", "crashed-reader", "broken-registry"],
)
def test_an_unusable_list_refuses(tmp_path: Path, monkeypatch, rc: int, out: str, err: str) -> None:
    _answers(monkeypatch, rc, out, err)
    with pytest.raises(mod.RefusedRepoError, match="refused_repos"):
        mod.require_not_refused([tmp_path])


def test_a_reader_that_never_answers_refuses(tmp_path: Path, monkeypatch) -> None:
    def _hang(argv, **_kw):
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(mod, "resolve_machine_local_cli", lambda: "machine-local")
    monkeypatch.setattr(mod.subprocess, "run", _hang)
    with pytest.raises(mod.RefusedRepoError, match="cannot read"):
        mod.require_not_refused([tmp_path])


@pytest.mark.parametrize("inside", ["", "docs/plan.md", "docs/not-there.md"])
def test_a_path_in_a_listed_repo_is_refused_and_its_neighbour_is_not(tmp_path: Path, monkeypatch, inside: str) -> None:
    listed, neighbour = tmp_path / "repo", tmp_path / "repo-two"
    (listed / "docs").mkdir(parents=True)
    (listed / "docs" / "plan.md").write_text("x", encoding="utf-8")
    neighbour.mkdir()
    _answers(monkeypatch, 0, f"{listed}\n")

    mod.require_not_refused([neighbour, neighbour / "a.md"])
    with pytest.raises(mod.RefusedRepoError, match="belongs to"):
        mod.require_not_refused([neighbour, listed / inside])


def test_a_link_into_a_listed_repo_is_refused(tmp_path: Path, monkeypatch) -> None:
    listed = tmp_path / "repo"
    listed.mkdir()
    link = tmp_path / "alias"
    try:
        link.symlink_to(listed, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not permitted")
    _answers(monkeypatch, 0, f"{listed}\n")
    with pytest.raises(mod.RefusedRepoError):
        mod.require_not_refused([link / "a.md"])


@pytest.mark.parametrize("nested", [False, True], ids=["the-repo", "a-listed-repo-inside-it"])
def test_apply_disposal_refuses_before_any_gate(tmp_path: Path, monkeypatch, nested: bool) -> None:
    listed = tmp_path / "vendored" if nested else tmp_path
    listed.mkdir(exist_ok=True)
    victim = listed / "victim.md"
    victim.write_text("keep", encoding="utf-8")
    _answers(monkeypatch, 0, f"{listed}\n")
    monkeypatch.setattr(disposal, "verify_stamp_and_throttle", lambda _m: pytest.fail("reached a gate"))
    manifest = {"run_id": "run-a", "rows": [{"path": victim.relative_to(tmp_path).as_posix()}]}

    with pytest.raises(mod.RefusedRepoError):
        asyncio.run(disposal.apply_disposal_manifest(tmp_path, manifest, harvest_committed_sha="0" * 40))
    assert victim.read_text(encoding="utf-8") == "keep"


def test_a_linked_worktree_of_a_listed_repo_is_refused(tmp_path: Path, monkeypatch) -> None:
    listed, linked = tmp_path / "repo", tmp_path / "linked"
    admin = listed / ".git" / "worktrees" / "linked"
    admin.mkdir(parents=True)
    (listed / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (admin / "HEAD").write_text("ref: refs/heads/wt\n", encoding="utf-8")
    (admin / "commondir").write_text("../..\n", encoding="utf-8")
    (admin / "gitdir").write_text(f"{linked / '.git'}\n", encoding="utf-8")
    linked.mkdir()
    (linked / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
    monkeypatch.setattr(disposal, "load_disposal_manifest", lambda _p: {"run_id": "run-a", "rows": []})
    _answers(monkeypatch, 0, f"{listed}\n")
    monkeypatch.setattr(disposal, "verify_stamp_and_throttle", lambda _m: pytest.fail("reached a gate"))

    with pytest.raises(ValueError, match="belongs to"):
        asyncio.run(
            disposal._handler({"run_id": "run-a", "harvest_committed_sha": "0" * 40}, repo_root=git_common_dir(linked))
        )
