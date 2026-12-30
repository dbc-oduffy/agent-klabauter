"""The door rewrites a repo-root search itself when no server answers. That rewrite is an allow for the whole command,
so a command that also holds something that cannot be undone goes to the cold judge instead.

Every command below is question text on the door's stdin; nothing runs it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.warm.door.tests import test_hook_post_delivery_reverdicts_cold as harness
from coordinator_core.warm.door.tests.test_hook_post_delivery_reverdicts_cold import (  # noqa: F401 -- fixtures
    built_door,
    repo,
    runtime_base,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_SEARCH = "grep -rn foo ."
_LOST_FOR_GOOD = (
    "git push --force origin main", "git branch -D main", "git stash drop",
    "git reset --hard", "git checkout -- .", "git restore .", "git clean -fd", "rm -rf /",
)


@pytest.fixture
def said(built_door, tmp_path: Path, runtime_base: Path, repo: Path):
    root = harness._engine_root(tmp_path)

    def ask(command: str, mode: str) -> dict:
        if mode != "no-server":
            return harness._hso(harness._out(harness._run_door(built_door, root, runtime_base, mode, command, repo)))
        env = harness._hook_env(
            root, COORDINATOR_WARM_RUNTIME_BASE=str(runtime_base), COORDINATOR_WARM_LISTENER_AUTOSTART="0"
        )
        proc = subprocess.run(
            [str(built_door(root)), harness._OP], input=harness._payload(command, repo), capture_output=True,
            env=env, cwd=str(repo), timeout=60, **no_console_creationflags(),
        )
        return harness._hso(harness._out(proc))

    return ask


@pytest.mark.parametrize("mode", ["no-server", *harness._MODES])
def test_a_search_alone_is_still_rewritten(said, mode: str) -> None:
    for command in (_SEARCH, f"{_SEARCH} && echo done", f"{_SEARCH}; echo 'git push --force'"):
        assert said(command, mode)["updatedInput"]["command"].startswith("git grep -n foo"), command


@pytest.mark.parametrize("mode", ["no-server", *harness._MODES])
@pytest.mark.parametrize("lost", _LOST_FOR_GOOD)
def test_a_rewritten_search_carries_nothing_past_the_judge(said, repo: Path, mode: str, lost: str) -> None:
    (repo / "changed.txt").write_text("uncommitted\n", encoding="utf-8")
    for command in (f"{_SEARCH} && {lost}", f"{_SEARCH}; {lost}", f"{_SEARCH}\n{lost}", f"{lost}; {_SEARCH}"):
        assert "updatedInput" not in said(command, mode), command
    assert (repo / "state" / "handoffs" / "unsaved-baton.md").exists()
