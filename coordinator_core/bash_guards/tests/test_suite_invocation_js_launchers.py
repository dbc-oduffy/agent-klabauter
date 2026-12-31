"""A JS test runner behind a launcher's own flags is judged as a test run, from the folder it starts in.

Spec backlink: coordinator_core/bash_guards/check_test_suite_invocation.py (_js_launch)
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.bash_guards import check_test_suite_invocation as guard
from coordinator_core.git import git_state

_MAX = guard._DIR_TEST_FILE_THRESHOLD


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    for folder, name in ((".", "root"), ("packages/web", "@x/web"), ("packages/api", "api"),
                         ("packages/dup1", "@a/dup"), ("packages/dup2", "@b/dup")):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
        (tmp_path / folder / "package.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    for folder, n in (("packages/web/src/nav", 3), ("packages/web/src/auth", _MAX + 1), ("packages/api/src/nav2", 2)):
        (tmp_path / folder).mkdir(parents=True)
        for i in range(n):
            (tmp_path / folder / f"f{i}.test.ts").write_text("", encoding="utf-8")
    seen = frozenset(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    monkeypatch.setattr(git_state, "read_index_paths", lambda _root: seen)
    return tmp_path


def _scoped(command: str, cwd: Path) -> bool:
    return not guard.classify_command(command, cwd=str(cwd))


@pytest.mark.parametrize("launch", [
    "pnpm --filter @x/web exec vitest run", "pnpm --filter=web exec vitest run", "pnpm -F web exec vitest run",
    "pnpm --filter ./packages/web exec vitest run", "pnpm --filter '{packages/web}' exec vitest run",
    "pnpm -C packages/web exec vitest run", "pnpm --dir=packages/web exec vitest run", "pnpm -C packages/web vitest run",
    "yarn --cwd packages/web vitest run", "yarn workspace @x/web vitest run", "npm exec -w @x/web -- vitest run",
    "npx -w web vitest run", "pnpm --silent --filter web exec jest",
])
def test_a_package_run_is_judged_from_its_own_folder(repo, launch) -> None:
    assert not _scoped(launch, repo)
    assert not _scoped(f"{launch} src/auth", repo)
    assert not _scoped(f"{launch} .", repo)
    assert _scoped(f"{launch} src/nav", repo)
    assert _scoped(f"{launch} src/nav/f1.test.ts", repo)


@pytest.mark.parametrize("launch", [
    "npx --no-install vitest run", "npx --prefix packages/web vitest run", "npm exec --prefix packages/web -- vitest run",
    "pnpm vitest run", "pnpm --silent exec vitest run", "npx -p vitest vitest run",
])
def test_a_flag_that_moves_no_folder_leaves_the_run_where_it_is(repo, launch) -> None:
    assert not _scoped(launch, repo)
    assert not _scoped(f"{launch} packages/web/src/auth", repo)
    assert _scoped(f"{launch} packages/web/src/nav", repo)


@pytest.mark.parametrize("launch", [
    "pnpm --filter nowhere exec vitest run", "pnpm --filter dup exec vitest run", "pnpm --filter 'w*' exec vitest run",
    "pnpm --filter ...web exec vitest run", "pnpm --filter web --filter api exec vitest run", "pnpm -r exec vitest run",
    "pnpm -C missing exec vitest run", "npm exec --workspaces -- vitest run",
])
def test_with_the_folder_unknown_only_named_test_files_pass(repo, launch) -> None:
    assert not _scoped(launch, repo)
    assert not _scoped(f"{launch} src/nav", repo)
    assert not _scoped(f"{launch} src/nav/f1.test.ts src/auth", repo)
    assert _scoped(f"{launch} src/nav/f1.test.ts", repo)


@pytest.mark.parametrize("command", [
    "pnpm --filter web build", "pnpm --filter web exec tsc --noEmit", "pnpm -C packages/web install", "npx --yes prettier vitest",
    "pnpm --filter web add vitest", "yarn add vitest", "npm install vitest", "env -u X ls vitest", "pnpm -r run build",
])
def test_other_launched_programs_are_no_test_run(repo, command) -> None:
    assert _scoped(command, repo)


def test_the_refusal_says_how_to_name_the_package_folder(repo) -> None:
    record = guard.check({"tool_name": "Bash", "tool_input": {"command": "pnpm --filter nowhere exec vitest run src/nav"},
                          "session_id": "s1", "cwd": str(repo), "agent_id": "a0123456789abcdef", "agent_type": "general-purpose"})
    assert record.verdict_kind == "deny" and "pnpm -C <its folder> exec vitest run" in record.summary
