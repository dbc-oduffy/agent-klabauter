"""The commit route refuses an execute-run checkpoint that would re-land a
row the EM closed on the spine or reverted outside the run."""

import subprocess

import pytest

from coordinator_core.git import commit as gcommit
from coordinator_core.testing import git_setup
from coordinator_core.git.commit import CommitRefused
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}

_PLAN = """---
title: p
---
# P

## Tasks

```yaml plan-tasks
- id: A1
  title: a
  status: {a1}
  writes: [src/a.py]
- id: B1
  title: b
  writes: [src/b.py]
```
"""


def _git(repo, *args) -> None:
    git_setup.run(["git", *args], cwd=str(repo), capture_output=True, check=True, **_NOWIN)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "r"
    (r / "src").mkdir(parents=True)
    (r / "docs").mkdir()
    _git(r, "init", "-q", "-b", "work/z")
    _git(r, "config", "user.email", "t@local")
    _git(r, "config", "user.name", "t")
    (r / "src/a.py").write_text("v0\n", encoding="utf-8", newline="\n")
    (r / "docs/p.md").write_text(_PLAN.format(a1="open"), encoding="utf-8", newline="\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "seed")
    return r


def _message(base, rows: str = "A1") -> str:
    n = len(rows.split(", "))
    return (
        f"checkpoint(wave 1): {n} rows — {rows}\n\n"
        f"Checkpoint-Plan: docs/p.md\nCheckpoint-Base: {base}"
    )


def _write(repo, path, text) -> None:
    (repo / path).write_text(text, encoding="utf-8", newline="\n")


def test_a_clean_checkpoint_lands(repo) -> None:
    base = gcommit.head_sha(repo)
    _write(repo, "src/a.py", "v1\n")
    assert gcommit.commit_paths(repo, ["src/a.py"], _message(base))


@pytest.mark.parametrize("status", ["wont_do", "delivered_elsewhere"])
def test_a_row_closed_on_the_spine_is_refused(repo, status) -> None:
    base = gcommit.head_sha(repo)
    _write(repo, "docs/p.md", _PLAN.format(a1=status))
    gcommit.commit_paths(repo, ["docs/p.md"], f"plan: A1 {status}")
    _write(repo, "src/a.py", "v1\n")
    with pytest.raises(CommitRefused, match="closed on the spine: A1"):
        gcommit.commit_paths(repo, ["src/a.py"], _message(base))


def test_writes_reverted_outside_the_run_are_refused(repo) -> None:
    base = gcommit.head_sha(repo)
    _write(repo, "src/a.py", "v1\n")
    gcommit.commit_paths(repo, ["src/a.py"], _message(base))
    _write(repo, "src/a.py", "v0\n")
    gcommit.commit_paths(repo, ["src/a.py"], "revert A1")
    _write(repo, "src/a.py", "v1\n")
    with pytest.raises(CommitRefused, match="changed outside this run: src/a.py"):
        gcommit.commit_paths(repo, ["src/a.py"], _message(base))


def _halt_record(base, trailer_base=None) -> str:
    return (
        "warp: record halted run-1 run artifacts\n\nHalted-By: test_infra_failure\n"
        f"Checkpoint-Run-Halted: {trailer_base or base}"
    )


def test_the_runs_own_halt_record_commits_are_not_outside_the_run(repo) -> None:
    base = gcommit.head_sha(repo)
    for i in range(3):
        _write(repo, "src/a.py", f"halt{i}\n")
        gcommit.commit_paths(repo, ["src/a.py"], _halt_record(base))
    _write(repo, "src/a.py", "v1\n")
    assert gcommit.commit_paths(repo, ["src/a.py"], _message(base))


def test_a_halt_subject_naming_another_runs_base_is_refused(repo) -> None:
    base = gcommit.head_sha(repo)
    _write(repo, "src/a.py", "other\n")
    gcommit.commit_paths(repo, ["src/a.py"], _halt_record(base, trailer_base="0" * 40))
    _write(repo, "src/a.py", "v1\n")
    with pytest.raises(CommitRefused, match="changed outside this run: src/a.py"):
        gcommit.commit_paths(repo, ["src/a.py"], _message(base))


def test_a_revert_after_the_runs_halt_record_is_still_refused(repo) -> None:
    base = gcommit.head_sha(repo)
    _write(repo, "src/a.py", "halt\n")
    gcommit.commit_paths(repo, ["src/a.py"], _halt_record(base))
    _write(repo, "src/a.py", "v0\n")
    gcommit.commit_paths(repo, ["src/a.py"], "revert A1")
    _write(repo, "src/a.py", "v1\n")
    with pytest.raises(CommitRefused, match=r"by \w+ \(revert A1\)"):
        gcommit.commit_paths(repo, ["src/a.py"], _message(base))


_STAMP = "plan: gated_exit_criteria met (x) — docs/p.md"


def _checkpoint_over_plan_commit(repo, plan_text, subject):
    base = gcommit.head_sha(repo)
    _write(repo, "docs/p.md", plan_text)
    gcommit.commit_paths(repo, ["docs/p.md"], subject)
    _write(repo, "docs/p.md", plan_text + "\nrow edit\n")
    return gcommit.commit_paths(repo, ["docs/p.md"], _message(base))


def test_the_engine_frontmatter_stamp_is_not_outside_the_run(repo) -> None:
    stamped = _PLAN.format(a1="open").replace("title: p\n", "title: p\nmet: true\n")
    assert _checkpoint_over_plan_commit(repo, stamped, _STAMP)


def test_a_same_session_body_edit_under_the_stamp_subject_is_refused(repo) -> None:
    edited = _PLAN.format(a1="open").replace("title: a", "title: reverted")
    with pytest.raises(CommitRefused, match="changed outside this run: docs/p.md"):
        _checkpoint_over_plan_commit(repo, edited, _STAMP + "\n\nSession-Id: s1")


def test_a_frontmatter_only_stamp_naming_another_plan_is_refused(repo) -> None:
    stamped = _PLAN.format(a1="open").replace("title: p\n", "title: p\nmet: true\n")
    with pytest.raises(CommitRefused, match="changed outside this run: docs/p.md"):
        _checkpoint_over_plan_commit(
            repo, stamped, "plan: gated_exit_criteria met (x) — docs/other.md"
        )


def test_a_frontmatter_only_edit_under_a_non_stamp_subject_is_refused(repo) -> None:
    stamped = _PLAN.format(a1="open").replace("title: p\n", "title: p\nmet: true\n")
    with pytest.raises(CommitRefused, match="changed outside this run: docs/p.md"):
        _checkpoint_over_plan_commit(repo, stamped, "hand edit\n\nSession-Id: s1")


def test_a_checkpoint_without_the_guard_lines_is_refused(repo) -> None:
    _write(repo, "src/a.py", "v1\n")
    with pytest.raises(CommitRefused, match="re-emit"):
        gcommit.commit_paths(repo, ["src/a.py"], "checkpoint(wave 1): 1 rows — A1")


@pytest.mark.parametrize(
    "subject, ids",
    [
        ("C1: TYPES add it", ["C1"]),
        ("C2, C9, C3: land", ["C2", "C9", "C3"]),
        ("checkpoint(wave 1): 2 rows — A1, B1", ["A1", "B1"]),
        ("plan(x): note", []),
        ("mark 3 rows coded (abc)", []),
        ("review trail: stuff", []),
    ],
)
def test_plan_commit_row_ids(subject, ids) -> None:
    from coordinator_core.git.checkpoint_guard import plan_commit_row_ids

    assert plan_commit_row_ids(subject) == ids


@pytest.mark.parametrize("message,expected", [
    ("checkpoint(wave 0): 5 rows", True),
    ("checkpoint(wave 1): 1 rows — r1\n\nCheckpoint-Plan: p.md\nCheckpoint-Base: abc1234\n", True),
    ("wave done\n\nCheckpoint-Plan: p.md\nCheckpoint-Base: abc1234\n", True),
    ("wave done\n\nCheckpoint-Plan: p.md\n", False),
    ("land\n\nCheckpoint-Plan: p.md\nCheckpoint-Base: abc1234\nLands-Chunks: C1\n", False),
    ("C1: do it", False),
    ("plain", False),
])
def test_is_checkpoint_commit(message, expected) -> None:
    from coordinator_core.git.checkpoint_guard import is_checkpoint_commit

    assert is_checkpoint_commit(message) is expected


def test_a_leading_id_subject_is_not_a_checkpoint_refusal(repo) -> None:
    from coordinator_core.git.checkpoint_guard import checkpoint_refusal, checkpoint_row_ids

    assert checkpoint_row_ids("C1: do it") == []
    assert checkpoint_refusal(repo, repo / ".git", None, "C1: do it", []) is None


def _out(repo, *args):
    return git_setup.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True, **_NOWIN
    ).stdout.strip()


def _merged_head_with_base_on_second_parent(repo):
    """Base sits on a merge's second parent; HEAD is that merge. Returns the base sha."""
    seed = _out(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "upstream", seed)
    _write(repo, "docs/up.txt", "u\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "upstream line")
    _git(repo, "checkout", "-q", "-b", "run", seed)
    _write(repo, "src/a.py", "v1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "run base")
    base = _out(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "upstream")
    _git(repo, "merge", "-q", "--no-ff", "-m", "ladder merge", "run")
    return base


def test_a_merge_that_leaves_the_declared_path_alone_is_not_outside_the_run(repo) -> None:
    from coordinator_core.git.checkpoint_guard import _moved_outside_run

    base = _merged_head_with_base_on_second_parent(repo)
    _write(repo, "docs/later.txt", "l\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "plain")
    head = _out(repo, "rev-parse", "HEAD")
    assert _moved_outside_run(repo / ".git", head, base, ["src/a.py"], "docs/p.md") == []


def test_a_revert_after_a_merge_is_still_outside_the_run(repo) -> None:
    from coordinator_core.git.checkpoint_guard import _moved_outside_run

    base = _merged_head_with_base_on_second_parent(repo)
    _write(repo, "src/a.py", "v0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "peer reverts a")
    head = _out(repo, "rev-parse", "HEAD")
    moved = _moved_outside_run(repo / ".git", head, base, ["src/a.py"], "docs/p.md")
    assert len(moved) == 1 and moved[0].startswith("src/a.py by ")


def test_an_abbreviated_base_still_bounds_the_walk(repo) -> None:
    from coordinator_core.git.checkpoint_guard import _moved_outside_run

    base = _merged_head_with_base_on_second_parent(repo)
    head = _out(repo, "rev-parse", "HEAD")
    assert _moved_outside_run(repo / ".git", head, base[:8], ["src/a.py"], "docs/p.md") == []


def test_an_ordinary_commit_is_untouched(repo) -> None:
    _write(repo, "src/a.py", "v1\n")
    assert gcommit.commit_paths(repo, ["src/a.py"], "fix a")
