"""A vitest or jest run of named folders is scoped while together they select 1 to 50 test files.

Spec backlink: coordinator_core/bash_guards/check_test_suite_invocation.py (_js_folders_bounded)
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.bash_guards import check_test_suite_invocation as guard
from coordinator_core.git import git_state

_MAX = guard._DIR_TEST_FILE_THRESHOLD


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    _add(tmp_path, "src/nav", 6)
    _add(tmp_path, "src/side", 13)
    _add(tmp_path, "src/auth", _MAX + 1)
    _track(tmp_path, monkeypatch)
    return tmp_path


def _add(repo: Path, folder: str, n: int, name: str = "f{}.test.ts") -> None:
    (repo / folder).mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (repo / folder / name.format(i)).write_text("", encoding="utf-8")


def _track(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = frozenset(p.relative_to(repo).as_posix() for p in repo.rglob("*") if p.is_file())
    monkeypatch.setattr(git_state, "read_index_paths", lambda _root: seen)


def _scoped(command: str, cwd: Path) -> bool:
    return not guard.classify_command(command, cwd=str(cwd))


@pytest.mark.parametrize("command", [
    "vitest run src/nav",
    "npx vitest run src/nav src/side",
    "pnpm exec vitest run src/side src/nav 2>&1 | tail -15",
    "pnpm exec vitest run ./src/nav/ --maxWorkers 2",
    "npx jest src/nav",
    "npx vitest run src/nav src/side/f1.test.ts",
])
def test_small_named_folders_are_scoped(repo, command) -> None:
    assert _scoped(command, repo)


@pytest.mark.parametrize("command", [
    "vitest run",
    "vitest run .",
    "vitest run src",
    "vitest run src/auth",
    "npx jest src/auth",
    "vitest run src/nav src/auth",
    "vitest run src/nav audit",
    "vitest run src/nav src/*",
    "vitest run src/nav/f1.test.ts src/auth",
    "vitest run src/nav ..",
    "mocha src/nav",
])
def test_large_unnamed_or_uncounted_targets_stay_refused(repo, command) -> None:
    assert not _scoped(command, repo)


def test_a_folder_counts_every_path_its_text_selects(repo, monkeypatch) -> None:
    _add(repo, "src/navigation", _MAX - 6)
    _track(repo, monkeypatch)
    assert _scoped("vitest run src/nav", repo)
    _add(repo, "src/navigation", 1, "extra{}.spec.tsx")
    _track(repo, monkeypatch)
    assert not _scoped("vitest run src/nav", repo)


def test_untracked_tests_in_the_named_folder_count(repo) -> None:
    (repo / "src/new").mkdir()
    assert not _scoped("vitest run src/new", repo)
    _add(repo, "src/new", 1)
    assert _scoped("vitest run src/new", repo)
    _add(repo, "src/new", _MAX + 1)
    assert not _scoped("vitest run src/new", repo)


def test_an_unreadable_index_or_an_oversized_folder_is_refused(repo, monkeypatch) -> None:
    monkeypatch.setattr(guard, "_JS_FOLDER_WALK_MAX_ENTRIES", 5)
    assert not _scoped("vitest run src/nav", repo)
    monkeypatch.undo()
    monkeypatch.setattr(git_state, "read_index_paths", lambda _root: frozenset())
    assert not _scoped("vitest run src/nav", repo)


def test_a_folder_named_from_a_package_folder_is_counted(repo, monkeypatch) -> None:
    _add(repo, "packages/web/lib/a", 3)
    _track(repo, monkeypatch)
    assert _scoped("vitest run lib/a", repo / "packages/web")
    assert not _scoped("vitest run ../../src/auth", repo / "packages/web")


@pytest.mark.parametrize("agent_type", ["coordinator:executor", "general-purpose"])
def test_the_refusal_names_folders_and_never_pytest(repo, agent_type) -> None:
    record = guard.check({"tool_name": "Bash", "tool_input": {"command": "vitest run src/auth"}, "session_id": "s1",
                          "cwd": str(repo), "agent_id": "a0123456789abcdef", "agent_type": agent_type})
    assert record.verdict_kind == "deny"
    assert f"folders with at most {_MAX} test files together" in record.summary
    assert "pytest" not in record.summary + record.members[0].template
