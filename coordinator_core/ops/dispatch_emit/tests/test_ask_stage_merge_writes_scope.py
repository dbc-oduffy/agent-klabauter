"""A local-branch-merge ask never stages an Execute leg with an empty writes scope."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit.ask_stage import MERGE_HELD_KEY, AskStageError, _handler, stage
from coordinator_core.testing import git_setup
from coordinator_core.session import touch_record

SIZING_REL = "state/sizings/2026-12-11-merge-fixture.yaml"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo, check=True, capture_output=True, creationflags=NO_WINDOW,
    )


def _repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "base.txt").write_text("base\n", encoding="utf-8")
    _git(tmp_path, "add", "base.txt")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "checkout", "-q", "-b", "feature/side")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("a\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b\n", encoding="utf-8")
    _git(tmp_path, "add", "pkg/a.py", "b.txt")
    _git(tmp_path, "commit", "-q", "-m", "side")
    _git(tmp_path, "checkout", "-q", "main")
    return tmp_path


def _sizing(repo: Path, intent: str) -> None:
    doc = {"intent": intent, "exit_criterion": {"statement": "merged"}, "estimate": {"tshirt": "XS"}}
    (repo / "state" / "sizings").mkdir(parents=True, exist_ok=True)
    (repo / SIZING_REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")


def _x1_writes(manifest) -> list[str]:
    return [w for r in manifest.rows if r.id == "X1" for w in r.writes]


def test_merge_ask_with_no_writes_stages_the_merged_paths(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, "Merge the local branch `feature/side` into main.")
    m = stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[])
    assert sorted(_x1_writes(m)) == ["b.txt", "pkg/a.py"]


def test_merge_ask_naming_branch_in_prose_resolves(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, "Please merge branch feature/side into the current branch.")
    m = stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[])
    assert sorted(_x1_writes(m)) == ["b.txt", "pkg/a.py"]


def test_merge_ask_with_unresolvable_branch_is_refused_naming_the_merge(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, "Merge the local branch `feature/missing` into main.")
    with pytest.raises(AskStageError, match="^MERGE-WRITES-UNRESOLVED: .*feature/missing"):
        stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[])


def test_explicit_writes_are_kept_for_a_merge_ask(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, "Merge the local branch `feature/side` into main.")
    m = stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=["b.txt"])
    assert _x1_writes(m) == ["b.txt"]


def test_a_non_merge_ask_with_no_writes_is_still_refused_as_before(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, "Fix the thing in pkg/a.py.")
    with pytest.raises(AskStageError, match="^XS-MINT-NO-WRITES: "):
        stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[])


PLAN_REL = "docs/plans/2026-12-11-merge-fixture.md"
EMPTY_PLAN = """---
deliverable_id: dlv-merge-fixture
sizing_object: {sizing}
---
# Merge fixture

## Tasks

```yaml plan-tasks
- id: C1
  title: merge the branch
  change_kind: code-edit
  surface: b.txt
  writes: []
```
"""


def test_plan_path_merge_ask_with_all_empty_writes_is_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, "Merge the local branch `feature/side` into main.")
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / PLAN_REL).write_text(EMPTY_PLAN.format(sizing=SIZING_REL), encoding="utf-8", newline="\n")
    with pytest.raises(AskStageError, match="^MERGE-WRITES-EMPTY: .*pkg/a.py"):
        stage(repo, run_id="r1", plan_rel=PLAN_REL)


def test_plan_path_non_merge_ask_with_empty_writes_still_stages(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, "Review the thing.")
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / PLAN_REL).write_text(EMPTY_PLAN.format(sizing=SIZING_REL), encoding="utf-8", newline="\n")
    m = stage(repo, run_id="r1", plan_rel=PLAN_REL)
    assert [r.writes for r in m.rows] == [()]


NEGATED_INTENTS = [
    "Do not merge the branch `feature/side`.",
    "Don't merge branch feature/side.",
    "Never merge the branch `feature/side`.",
    "We must not directly merge the branch `feature/side`.",
    "Port the fix from branch feature/side without merging it.",
]


@pytest.mark.parametrize("intent", NEGATED_INTENTS)
def test_negated_merge_on_the_sizing_path_is_not_a_merge_ask(tmp_path: Path, intent: str) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, intent)
    with pytest.raises(AskStageError, match="^XS-MINT-NO-WRITES: "):
        stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[])


@pytest.mark.parametrize("intent", NEGATED_INTENTS)
def test_negated_merge_on_the_plan_path_is_not_refused(tmp_path: Path, intent: str) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, intent)
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / PLAN_REL).write_text(EMPTY_PLAN.format(sizing=SIZING_REL), encoding="utf-8", newline="\n")
    m = stage(repo, run_id="r1", plan_rel=PLAN_REL)
    assert [r.writes for r in m.rows] == [()]


def test_negating_something_else_keeps_the_merge_ask(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, "Merge the branch `feature/side`, do not delete it.")
    m = stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[])
    assert sorted(_x1_writes(m)) == ["b.txt", "pkg/a.py"]


def test_a_renamed_file_lists_both_paths(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature/rename")
    _git(repo, "mv", "base.txt", "renamed.txt")
    _git(repo, "commit", "-q", "-m", "rename")
    _git(repo, "checkout", "-q", "main")
    _sizing(repo, "Merge the branch `feature/rename` into main.")
    m = stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[])
    assert sorted(_x1_writes(m)) == ["base.txt", "renamed.txt"]


@pytest.mark.parametrize("intent", [
    "Merge the duplicate branches in `parse_args`.",
    "Find out why merging the branch failed last night.",
])
def test_an_ask_that_is_no_git_merge_is_not_refused_on_the_plan_path(tmp_path: Path, intent: str) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, intent)
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / PLAN_REL).write_text(EMPTY_PLAN.format(sizing=SIZING_REL), encoding="utf-8", newline="\n")
    m = stage(repo, run_id="r1", plan_rel=PLAN_REL)
    assert [r.writes for r in m.rows] == [()]


MERGE_INTENT = "Merge the local branch `feature/side` into main."


def _dirty(repo: Path, rel: str) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text("someone else\n", encoding="utf-8")


def test_a_merged_path_with_a_foreign_uncommitted_edit_is_left_out_and_named(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, MERGE_INTENT)
    _dirty(repo, "pkg/a.py")
    m = stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[])
    assert _x1_writes(m) == ["b.txt"]
    assert [d["path"] for d in m.dropped_writes] == ["pkg/a.py"]


def test_the_handler_reply_names_the_held_path(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, MERGE_INTENT)
    _dirty(repo, "pkg/a.py")
    reply = _handler({"run_id": "r1", "sizing_path": SIZING_REL}, repo_root=repo)
    assert reply[MERGE_HELD_KEY] == ["pkg/a.py"], reply


def test_a_replayed_reply_and_a_refire_still_name_the_held_path(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, MERGE_INTENT)
    _dirty(repo, "pkg/a.py")
    params = {"run_id": "r1", "sizing_path": SIZING_REL}
    _handler(params, repo_root=repo)
    replay = _handler(params, repo_root=repo)
    assert replay[MERGE_HELD_KEY] == ["pkg/a.py"], replay
    m = stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[])
    assert _x1_writes(m) == ["b.txt"]
    assert [d["path"] for d in m.dropped_writes] == ["pkg/a.py"]


@pytest.mark.parametrize("staged", [False, True])
def test_a_modified_tracked_merged_file_is_held(tmp_path: Path, staged: bool) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature/edit")
    (repo / "base.txt").write_text("edited\n", encoding="utf-8")
    (repo / "c.txt").write_text("c\n", encoding="utf-8")
    _git(repo, "add", "base.txt", "c.txt")
    _git(repo, "commit", "-q", "-m", "edit")
    _git(repo, "checkout", "-q", "main")
    _sizing(repo, "Merge the branch `feature/edit` into main.")
    _dirty(repo, "base.txt")
    if staged:
        _git(repo, "add", "base.txt")
    m = stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[])
    assert _x1_writes(m) == ["c.txt"]
    assert [d["path"] for d in m.dropped_writes] == ["base.txt"]


def test_this_sessions_own_uncommitted_edit_stays_in_the_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, MERGE_INTENT)
    _dirty(repo, "pkg/a.py")
    mine = touch_record.compute_content_hash(repo / "pkg" / "a.py")
    monkeypatch.setattr(
        touch_record, "last_seen_hashes",
        lambda sid, paths, root: {p: mine for p in paths if p == "pkg/a.py"},
    )
    m = stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[], session_id="sess-mine")
    assert sorted(_x1_writes(m)) == ["b.txt", "pkg/a.py"]
    assert not m.dropped_writes


def test_a_merge_whose_every_path_is_held_is_refused_naming_them(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, MERGE_INTENT)
    _dirty(repo, "pkg/a.py")
    _dirty(repo, "b.txt")
    with pytest.raises(AskStageError, match="^MERGE-WRITES-HELD: .*b.txt, pkg/a.py"):
        stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[])


def test_the_branch_merged_into_adds_no_writes(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "release")
    (repo / "only_release.txt").write_text("r\n", encoding="utf-8")
    _git(repo, "add", "only_release.txt")
    _git(repo, "commit", "-q", "-m", "release")
    _git(repo, "checkout", "-q", "main")
    _sizing(repo, "Merge branch `feature/side` into the `release` branch.")
    m = stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[])
    assert sorted(_x1_writes(m)) == ["b.txt", "pkg/a.py"]


def _x1_body(repo: Path) -> str:
    return next((repo / "state" / "warp" / "r1").glob("*.spine.md")).read_text(encoding="utf-8")


def test_a_pure_merge_records_why_it_has_no_test(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, MERGE_INTENT)
    for _ in ("first stage", "refire, whose writes come from the record"):
        m = stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[])
        assert sorted(_x1_writes(m)) == ["b.txt", "pkg/a.py"]
        body = _x1_body(repo)
        assert "write the failing test" not in body and "test_a.py" not in body
        assert '"kind":"xs_none"' in body and "A conflict resolved by hand" in body and "xs_test" in body


@pytest.mark.parametrize("tail", [
    "", ".", ", do not push.", " and push.", " and push it to origin.", " without squashing.", ". Do not change any other file.",
])
def test_a_merge_with_a_push_or_a_prohibition_stays_pure(tmp_path: Path, tail: str) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, "Merge the local branch `feature/side` into main" + tail)
    m = stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[])
    assert sorted(_x1_writes(m)) == ["b.txt", "pkg/a.py"]
    assert '"kind":"xs_none"' in _x1_body(repo)


@pytest.mark.parametrize("intent", [
    "Merge the local branch `feature/side` into main and fix the parser.",
    "Merge the local branch `feature/side` into main. Rename the option in pkg/a.py.",
    "Merge the local branch `feature/side` into main. The parser must accept tabs.",
    "Merge the local branch `feature/side` into main, then refactor pkg/a.py.",
    "Merge the local branch `feature/side` into main without conflicts and fix the parser.",
    "Merge the local branch `feature/side` into main and do not push it but rename the option in pkg/a.py.",
    "Merge the local branch `feature/side` into main without squashing and update the docs.",
    "Merge the local branch `feature/side` into main so that the parser accepts tabs.",
    "Merge the local branch `feature/side` into main with tabs accepted by the parser.",
    "Merge the local branch `feature/side` into main, do not let the parser reject tabs.",
    "Merge the local branch `feature/side` into main and push `strict_tabs` into the parser.",
])
def test_a_merge_plus_a_change_keeps_its_test(tmp_path: Path, intent: str) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, intent)
    m = stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=[])
    assert sorted(_x1_writes(m)) == ["b.txt", "pkg/a.py", "pkg/test_a.py"]
    assert "Order: write the failing test" in _x1_body(repo)


@pytest.mark.parametrize("intent", ["Fix the thing in pkg/a.py.", "Merge the duplicate branches in `parse_args`."])
def test_an_ask_that_is_no_git_merge_keeps_its_test(tmp_path: Path, intent: str) -> None:
    repo = _repo(tmp_path)
    _sizing(repo, intent)
    m = stage(repo, run_id="r1", sizing_rel=SIZING_REL, writes=["pkg/a.py"])
    assert _x1_writes(m) == ["pkg/a.py", "pkg/test_a.py"]
    assert "Order: write the failing test" in _x1_body(repo)
