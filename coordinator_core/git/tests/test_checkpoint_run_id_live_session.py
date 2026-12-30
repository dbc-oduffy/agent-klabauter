"""checkpoint_run_id resolves the live run of the calling session from the main checkout and from a
linked isolated checkout, whose own tree lacks the run's untracked sizing and emit receipt."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import checkpoint_hunks as ch
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import run_token

_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
}
PLAN = "docs/plans/p.md"
SIZING = "state/sizings/s.yaml"
SESSION = "sess-live"
RUN = "ask-20261212T000000-aaaaaa"
OLD_RUN = "ask-20261212T000100-bbbbbb"
MSG = f"checkpoint(wave 0): 1 row - C1\n\nCheckpoint-Plan: {PLAN}\nCheckpoint-Base: abc1234\n"
SCRIPT = "scratch/warp/run.workflow.mjs"


def _git(cwd: Path, *args: str) -> None:
    import os

    git_setup.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True,
        env={**os.environ, **_ENV}, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.fixture()
def repos(tmp_path: Path) -> tuple[Path, Path]:
    """(main checkout, linked isolated checkout) of one tmp_path repo."""
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "trunk")
    (main / "README.md").write_text("x\n", encoding="utf-8")
    _git(main, "add", "README.md")
    _git(main, "commit", "-q", "-m", "base")
    linked = tmp_path / "isolated"
    _git(main, "worktree", "add", "-q", str(linked), "-b", "iso")
    return main, linked


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _sizing(root: Path, plan: str | None = PLAN) -> None:
    _write(root, SIZING, f"plan: {plan}\n" if plan else "title: no plan edge yet\n")


def _receipt(root: Path, plan: str = PLAN) -> None:
    _write(root, f"{SCRIPT}.emitted.json", json.dumps({"plan_relpath": plan}))


def _mint(root: Path, run_id: str = RUN, session: str = SESSION, sizing: str | None = SIZING) -> None:
    run_token.mint(root, run_id, SCRIPT, session_id=session, sizing_rel=sizing)


def _halt(root: Path, run_id: str) -> None:
    import os
    import time

    marker = root / "state" / "warp" / run_id / "halted.json"
    _write(root, f"state/warp/{run_id}/halted.json", json.dumps({"status": "halted"}))
    later = time.time() + 5
    os.utime(marker, (later, later))


def test_main_checkout_resolves_the_live_run(repos: tuple[Path, Path]) -> None:
    main, _ = repos
    _sizing(main)
    _mint(main)
    assert ch.checkpoint_run_id(main, MSG, SESSION) == RUN


def test_linked_checkout_resolves_when_run_sizing_lives_only_in_the_main_worktree(repos: tuple[Path, Path]) -> None:
    main, linked = repos
    _sizing(main)
    _mint(main)
    assert not (linked / SIZING).exists()
    assert ch.checkpoint_run_id(linked, MSG, SESSION) == RUN


def test_linked_checkout_resolves_through_the_main_worktree_receipt_when_sizing_has_no_plan_edge(
    repos: tuple[Path, Path],
) -> None:
    main, linked = repos
    _sizing(main, plan=None)
    _receipt(main)
    _mint(main)
    assert ch.checkpoint_run_id(main, MSG, SESSION) == RUN
    assert ch.checkpoint_run_id(linked, MSG, SESSION) == RUN


def test_linked_checkout_prefers_its_own_copy_of_the_sizing(repos: tuple[Path, Path]) -> None:
    main, linked = repos
    _sizing(main, plan="docs/plans/other.md")
    _sizing(linked)
    _mint(main)
    assert ch.checkpoint_run_id(linked, MSG, SESSION) == RUN


def test_linked_checkout_does_not_resolve_a_run_working_a_different_plan(repos: tuple[Path, Path]) -> None:
    main, linked = repos
    _sizing(main, plan="docs/plans/other.md")
    _mint(main)
    assert ch.checkpoint_run_id(linked, MSG, SESSION) is None


def test_a_halted_predecessor_run_of_the_same_plan_does_not_make_the_lookup_ambiguous(
    repos: tuple[Path, Path],
) -> None:
    main, linked = repos
    _sizing(main)
    _mint(main, OLD_RUN)
    _halt(main, OLD_RUN)
    _mint(main, RUN)
    assert ch.checkpoint_run_id(main, MSG, SESSION) == RUN
    assert ch.checkpoint_run_id(linked, MSG, SESSION) == RUN


def test_two_live_runs_of_the_session_on_one_plan_still_resolve_to_none(repos: tuple[Path, Path]) -> None:
    main, linked = repos
    _sizing(main)
    _mint(main, OLD_RUN)
    _mint(main, RUN)
    assert ch.checkpoint_run_id(main, MSG, SESSION) is None
    assert ch.checkpoint_run_id(linked, MSG, SESSION) is None


def test_a_session_that_owns_no_run_resolves_to_none(repos: tuple[Path, Path]) -> None:
    main, linked = repos
    _sizing(main)
    _mint(main)
    for root in (main, linked):
        assert ch.checkpoint_run_id(root, MSG, "spawning-session") is None
        assert ch.checkpoint_run_id(root, MSG, None) is None


def test_an_explicit_run_id_trailer_selects_among_the_session_runs_from_a_linked_checkout(
    repos: tuple[Path, Path],
) -> None:
    main, linked = repos
    _sizing(main)
    _mint(main, OLD_RUN)
    _mint(main, RUN)
    assert ch.checkpoint_run_id(linked, f"{MSG}Checkpoint-Run-Id: {RUN}\n", SESSION) == RUN
