"""`emit_op_catalog --write` targets --repo or the cwd's git top-level, never the engine root."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.contract import emit_op_catalog as eoc

_FILES = ("coordinator_core/contract/op-catalog.json",
          "coordinator_core/contract/mcp-tools.json",
          "docs/reference/op-catalog.md")


@pytest.fixture(autouse=True)
def _fast_render(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(eoc, "render_all", lambda: {
        "op-catalog.json": "{}\n", "mcp-tools.json": "{}\n", "op-catalog.md": "x\n"})


def _repo(path: Path) -> Path:
    (path / ".git").mkdir(parents=True)
    return path


def _written(repo: Path) -> list[str]:
    return [f for f in _FILES if (repo / f).is_file()]


def test_cwd_repo_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path / "r")
    sub = repo / "a" / "b"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    assert eoc.main(["--write"]) == 0
    assert _written(repo) == list(_FILES)


def test_repo_option_overrides_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cwd_repo = _repo(tmp_path / "cwd")
    other = _repo(tmp_path / "other")
    monkeypatch.chdir(cwd_repo)
    assert eoc.main(["--write", "--repo", str(other)]) == 0
    assert _written(other) == list(_FILES)
    assert _written(cwd_repo) == []


def test_installed_clone_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path / "inst")
    (repo / "coordinator_core").mkdir()
    (repo / "coordinator_core" / "_engine_stamp").write_text("x", encoding="utf-8")
    monkeypatch.chdir(repo)
    assert eoc.main(["--write"]) == 2
    assert eoc.main(["--write", "--repo", str(repo)]) == 2
    assert _written(repo) == []


def test_non_git_cwd_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bare = tmp_path / "plain"
    bare.mkdir()
    monkeypatch.chdir(bare)
    assert eoc.main(["--write"]) == 2
    assert _written(bare) == []
