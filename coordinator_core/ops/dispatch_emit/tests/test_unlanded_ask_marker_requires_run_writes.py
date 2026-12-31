"""unlanded_ask: a landing marker settles a run only when its commit carries the run's writes or own trailer."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import unlanded_ask
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.tests.test_unlanded_ask import (  # noqa: F401
    _now,
    _run,
    _stamp,
    ended,
    gem,
    live,
    mail,
    repo,
)

pytestmark = pytest.mark.complete

SIZING_A = "state/sizings/2026-12/2026-12-08-run-a-aaaaa1.yaml"
SIZING_B = "state/sizings/2026-12/2026-12-08-run-b-bbbbb2.yaml"
WRITES_A = "pkg/module_a.py"
WRITES_B = "pkg/module_b.py"


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _state(root: Path) -> dict:
    return json.loads((root / unlanded_ask.STATE_DIR / unlanded_ask._STATE_FILE).read_text(encoding="utf-8"))


def _halted_run(root: Path, now: float, tail: str, sizing: str, writes: list) -> str:
    run = f"ask-{_stamp(now - 7200, tail)}"
    rd = _run(root, run, now=now, stage="halted", sizing=sizing, marker={"status": "halted", "halted": "room", "reason": "boom"})
    (rd / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": writes}]}), encoding="utf-8")
    (root / sizing).parent.mkdir(parents=True, exist_ok=True)
    (root / sizing).write_text("status: routed\n", encoding="utf-8")
    return run


def _commit(root: Path, subject: str, files: dict, body: str = "") -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    _git(root, "add", *files)
    _git(root, "commit", "-q", "-m", subject + ("\n\n" + body if body else ""))


@pytest.fixture
def git_repo(repo) -> Path:
    shutil.rmtree(repo / ".git")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _two_runs(root: Path, now: float) -> tuple:
    run_a = _halted_run(root, now, "aaaaa1", SIZING_A, [WRITES_A])
    run_b = _halted_run(root, now, "bbbbb2", SIZING_B, [WRITES_B])
    unlanded_ask.tick(root, now)
    unlanded_ask.reset()
    return run_a, run_b


def test_a_commit_naming_a_foreign_tag_settles_its_own_run_alone(git_repo, ended, gem, mail) -> None:
    now = _now()
    run_a, run_b = _two_runs(git_repo, now)
    _commit(git_repo, "fix: module a (aaaaa1), a bug also seen by run bbbbb2", {WRITES_A: "a = 1\n"})

    unlanded_ask.tick(git_repo, now + 120)

    state = _state(git_repo)
    assert state["settled"].get(run_a) == "sizing-landed"
    assert run_b not in state["settled"]
    assert "2026-12-08-run-b-bbbbb2" not in state["landed"]
    assert state["refused"]["2026-12-08-run-b-bbbbb2"].startswith(unlanded_ask.MARKER_LACKS_WRITES)
    assert any(run_a in text and "landed" in text for text in gem)
    assert not any(run_b in text and "closed: its sizing" in text for text in gem)


def test_a_tag_only_commit_touching_none_of_the_runs_writes_is_refused(git_repo, ended, gem, mail) -> None:
    now = _now()
    _, run_b = _two_runs(git_repo, now)
    _commit(git_repo, "test: unrelated guard (bbbbb2)", {"tests/unrelated.py": "x = 1\n"})

    unlanded_ask.tick(git_repo, now + 120)

    state = _state(git_repo)
    assert run_b not in state["settled"] and "2026-12-08-run-b-bbbbb2" not in state["landed"]
    assert unlanded_ask.MARKER_LACKS_WRITES in state["refused"]["2026-12-08-run-b-bbbbb2"]
    assert not any("closed: its sizing" in text for text in gem)


def test_a_commit_with_the_runs_own_trailer_settles_it_without_touching_its_writes(git_repo, ended, gem, mail) -> None:
    now = _now()
    _, run_b = _two_runs(git_repo, now)
    _commit(git_repo, "docs: record (bbbbb2)", {"docs/note.md": "n\n"}, body=f"Run-Id: {run_b}")

    unlanded_ask.tick(git_repo, now + 120)

    assert _state(git_repo)["settled"].get(run_b) == "sizing-landed"


def test_a_bare_tag_commit_is_refused_when_no_run_declares_writes(git_repo, ended, gem, mail) -> None:
    now = _now()
    run = _halted_run(git_repo, now, "bbbbb2", SIZING_B, [WRITES_B])
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    (record_dir(git_repo, run) / "manifest.json").unlink()
    unlanded_ask.tick(git_repo, now)
    unlanded_ask.reset()
    _commit(git_repo, "fix: something (bbbbb2)", {WRITES_B: "b = 1\n"})

    unlanded_ask.tick(git_repo, now + 120)

    state = _state(git_repo)
    assert run not in state["settled"] and "2026-12-08-run-b-bbbbb2" not in state["landed"]
    assert "no declared writes recoverable" in state["refused"]["2026-12-08-run-b-bbbbb2"]


def test_a_commit_whose_files_git_cannot_list_is_refused(git_repo, ended, gem, mail, monkeypatch) -> None:
    now = _now()
    _, run_b = _two_runs(git_repo, now)
    _commit(git_repo, "fix: module b (bbbbb2)", {WRITES_B: "b = 1\n"})
    monkeypatch.setattr(unlanded_ask, "_commit_files", lambda root, sha: None)

    unlanded_ask.tick(git_repo, now + 120)

    state = _state(git_repo)
    assert run_b not in state["settled"]
    assert "files unreadable" in state["refused"]["2026-12-08-run-b-bbbbb2"]
