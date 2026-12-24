"""review.prep: a whole-diff freeze failure carries its typed cause and a next_action naming the resume call."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep
from coordinator_core.testing import git_setup
from coordinator_core.ops.review_freeze_diff import FreezeGitError
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

PLAN = "docs/plans/p.md"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True,
        **no_console_creationflags(),
    ).stdout


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    root = tmp_path / "repo"
    (root / "docs/plans").mkdir(parents=True)
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    (root / PLAN).write_text("---\ntitle: p\n---\n\nbody\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    base = _git(root, "rev-parse", "HEAD").strip()
    (root / "a.txt").write_text("two\n", encoding="utf-8")
    monkeypatch.setattr(review_prep, "_peer_bases", lambda *a, **k: {})
    return root, base


def _prep(root: Path, base: str, **kw) -> dict:
    return review_prep.review_prep(
        root, base=base, paths=["a.txt"], slice_prefix="freeze-fail-prep", plan_path=PLAN, session_id="s-freeze", **kw
    )


def _raises(cause: str, returncode: int):
    def boom(*a, **k):
        raise FreezeGitError(
            f"git diff failed while freezing: cause {cause}, exit {returncode}: (no stderr)",
            cause=cause, returncode=returncode,
        )

    return boom


@pytest.mark.parametrize("cause,rc", [("spawn", 127), ("timeout", -1), ("killed", -9)])
def test_freeze_failure_names_cause_and_resume_call_for_the_run(repo, monkeypatch, cause, rc) -> None:
    root, base = repo
    monkeypatch.setattr(review_prep, "freeze_diff", _raises(cause, rc))
    reply = _prep(root, base, run_id="ask-20261215T000000-abc123")
    assert reply["error"].startswith("freeze of freeze-fail-prep failed")
    assert f"cause {cause}" in reply["error"]
    assert reply["error_cause"] == cause
    from coordinator_core.ops.dispatch_emit.halt_pauses import resume_command_for

    assert resume_command_for("ask-20261215T000000-abc123") in reply["next_action"]
    assert "ask-20261215T000000-abc123" in reply["next_action"]


def test_freeze_failure_without_a_run_names_the_recall(repo, monkeypatch) -> None:
    root, base = repo
    monkeypatch.setattr(review_prep, "freeze_diff", _raises("exit", 128))
    reply = _prep(root, base)
    assert reply["error_cause"] == "exit"
    assert "re-call review.prep" in reply["next_action"]
    assert "dispatch.resume_paused" not in reply["next_action"]


def test_freeze_success_carries_no_next_action(repo) -> None:
    root, base = repo
    reply = _prep(root, base, run_id="ask-20261215T000000-abc123")
    assert not reply.get("error"), reply
    assert "next_action" not in reply and "error_cause" not in reply
