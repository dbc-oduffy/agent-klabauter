from __future__ import annotations

import subprocess

import pytest

from coordinator_core.plan_assemble.predicates import PredicateContext
from coordinator_core.testing import git_setup
from coordinator_core.plan_assemble.predicates.composition_graph import (
    amends_assumption,
    chunk_overlap,
    cross_plan_conflict,
    path_rename_or_move,
)
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

pytestmark = [
    pytest.mark.cadence,
    pytest.mark.spawns_process,
]

_SPINE_HEADER = "# fixture plan\n\n## Tasks\n\n"
_NO_CONSOLE = no_console_creationflags()


def _ctx(repo_root, plan_path=None, plan_frontmatter=None, plan_body=None) -> PredicateContext:
    return PredicateContext(
        repo_root=repo_root,
        plan_path=plan_path,
        plan_frontmatter=plan_frontmatter,
        plan_body=plan_body,
        sizing_object_path=None,
        sizing_frontmatter=None,
        resolved_route="clean",
        caller_flags={},
    )


def _write_spine_plan(path, spine_body: str, frontmatter: str = "") -> None:
    text = ""
    if frontmatter:
        text += f"---\n{frontmatter}\n---\n"
    text += _SPINE_HEADER + "```yaml plan-tasks\n" + spine_body + "\n```\n"
    path.write_text(text, encoding="utf-8")


def test_chunk_overlap_no_plan_undetermined(tmp_path: Path) -> None:
    result = chunk_overlap(_ctx(tmp_path))
    assert result["undetermined"] is True
    assert "no --plan" in result["reason"]


def test_chunk_overlap_unreadable_spine_undetermined(tmp_path: Path) -> None:
    plan_path = tmp_path / "plan.md"
    plan_path.write_text("# no task-spine block here\n", encoding="utf-8")
    result = chunk_overlap(_ctx(tmp_path, plan_path=plan_path))
    assert result["undetermined"] is True


def test_chunk_overlap_reports_pairwise_intersection(tmp_path: Path) -> None:
    spine = """\
- id: C1
  title: writes a shared dir
  surface: some/surface
  writes:
    - some/shared/
- id: C2
  title: writes a file under that dir
  surface: some/surface
  writes:
    - some/shared/file.py
- id: C3
  title: disjoint writer
  surface: some/surface
  writes:
    - other/place.py
"""
    plan_path = tmp_path / "plan.md"
    _write_spine_plan(plan_path, spine)
    result = chunk_overlap(_ctx(tmp_path, plan_path=plan_path))

    assert result["pairs"] == [
        {
            "chunk_a": "C1",
            "chunk_b": "C2",
            "overlapping_paths": ["some/shared/", "some/shared/file.py"],
        }
    ]


def test_chunk_overlap_skips_undeclared_writes(tmp_path: Path) -> None:
    spine = """\
- id: C1
  title: undeclared writes
  surface: some/surface
- id: C2
  title: declared writes
  surface: some/surface
  writes:
    - some/file.py
"""
    plan_path = tmp_path / "plan.md"
    _write_spine_plan(plan_path, spine)
    result = chunk_overlap(_ctx(tmp_path, plan_path=plan_path))
    assert result["pairs"] == []


def test_path_rename_or_move_no_plan_undetermined(tmp_path: Path) -> None:
    result = path_rename_or_move(_ctx(tmp_path))
    assert result["undetermined"] is True


def test_path_rename_or_move_no_cited_paths(tmp_path: Path) -> None:
    spine = """\
- id: C1
  title: no writes or reads
  surface: some/surface
"""
    plan_path = tmp_path / "plan.md"
    _write_spine_plan(plan_path, spine)
    result = path_rename_or_move(_ctx(tmp_path, plan_path=plan_path))
    assert result == {"fires": False, "paths": []}


def test_path_rename_or_move_detects_a_real_rename(tmp_path: Path) -> None:
    repo = tmp_path
    git_setup.run(["git", "init", "-q"], cwd=repo, check=True, **_NO_CONSOLE)
    git_setup.run(
        ["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, **_NO_CONSOLE
    )
    git_setup.run(["git", "config", "user.name", "tester"], cwd=repo, check=True, **_NO_CONSOLE)

    old_file = repo / "old_name.py"
    old_file.write_text("x = 1\n" * 5, encoding="utf-8")
    git_setup.run(["git", "add", "old_name.py"], cwd=repo, check=True, **_NO_CONSOLE)
    git_setup.run(
        ["git", "commit", "-q", "-m", "add old_name.py"], cwd=repo, check=True, **_NO_CONSOLE
    )

    new_file = repo / "new_name.py"
    subprocess.run(["git", "mv", "old_name.py", "new_name.py"], cwd=repo, check=True, **_NO_CONSOLE)
    git_setup.run(
        ["git", "commit", "-q", "-m", "rename to new_name.py"], cwd=repo, check=True, **_NO_CONSOLE
    )

    spine = """\
- id: C1
  title: cites the renamed file
  surface: some/surface
  writes:
    - new_name.py
"""
    plan_path = repo / "plan.md"
    _write_spine_plan(plan_path, spine)
    result = path_rename_or_move(_ctx(repo, plan_path=plan_path))
    assert result["fires"] is True
    assert result["paths"] == ["new_name.py"]


def test_path_rename_or_move_process_count_does_not_grow_with_the_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path
    git_setup.run(["git", "init", "-q"], cwd=repo, check=True, **_NO_CONSOLE)
    git_setup.run(
        ["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, **_NO_CONSOLE
    )
    git_setup.run(["git", "config", "user.name", "tester"], cwd=repo, check=True, **_NO_CONSOLE)

    for name in ("old_a.py", "old_b.py", "old_c.py"):
        (repo / name).write_text("x = 1\n", encoding="utf-8")
    git_setup.run(["git", "add", "old_a.py", "old_b.py", "old_c.py"], cwd=repo, check=True, **_NO_CONSOLE)
    git_setup.run(["git", "commit", "-q", "-m", "add three files"], cwd=repo, check=True, **_NO_CONSOLE)

    for old, new in (("old_a.py", "new_a.py"), ("old_b.py", "new_b.py"), ("old_c.py", "new_c.py")):
        subprocess.run(["git", "mv", old, new], cwd=repo, check=True, **_NO_CONSOLE)
    git_setup.run(["git", "commit", "-q", "-m", "rename all three"], cwd=repo, check=True, **_NO_CONSOLE)

    spine = """\
- id: C1
  title: cites three renamed files
  surface: some/surface
  writes:
    - new_a.py
    - new_b.py
    - new_c.py
"""
    plan_path = repo / "plan.md"
    _write_spine_plan(plan_path, spine)

    real_run_git = (
        __import__(
            "coordinator_core.plan_assemble.predicates.composition_graph", fromlist=["_run_git"]
        )._run_git
    )
    calls: list[list[str]] = []

    def _counting_run_git(argv, cwd):
        calls.append(list(argv))
        return real_run_git(argv, cwd=cwd)

    monkeypatch.setattr(
        "coordinator_core.plan_assemble.predicates.composition_graph._run_git",
        _counting_run_git,
    )

    result = path_rename_or_move(_ctx(repo, plan_path=plan_path))

    assert result["fires"] is True
    assert result["paths"] == ["new_a.py", "new_b.py", "new_c.py"]
    assert len(calls) == 1, f"3 cited paths cost {len(calls)} `_run_git` calls: {calls}"


def test_path_rename_or_move_git_timeout_is_undetermined(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spine = """\
- id: C1
  title: cites a path
  surface: some/surface
  writes:
    - some/file.py
"""
    plan_path = tmp_path / "plan.md"
    _write_spine_plan(plan_path, spine)

    def _raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=["git", "log"], timeout=15)

    monkeypatch.setattr(
        "coordinator_core.plan_assemble.predicates.composition_graph._run_git",
        _raise_timeout,
    )
    result = path_rename_or_move(_ctx(tmp_path, plan_path=plan_path))
    assert result["undetermined"] is True
    assert "git log --diff-filter=R failed" in result["reason"]


def test_path_rename_or_move_git_oserror_is_undetermined(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spine = """\
- id: C1
  title: cites a path
  surface: some/surface
  writes:
    - some/file.py
"""
    plan_path = tmp_path / "plan.md"
    _write_spine_plan(plan_path, spine)

    def _raise_oserror(*args, **kwargs):
        raise OSError("git executable not found")

    monkeypatch.setattr(
        "coordinator_core.plan_assemble.predicates.composition_graph._run_git",
        _raise_oserror,
    )
    result = path_rename_or_move(_ctx(tmp_path, plan_path=plan_path))
    assert result["undetermined"] is True
    assert "git log --diff-filter=R failed" in result["reason"]


def test_cross_plan_conflict_no_plan_undetermined(tmp_path: Path) -> None:
    result = cross_plan_conflict(_ctx(tmp_path))
    assert result["undetermined"] is True


def test_cross_plan_conflict_no_own_scope_returns_empty(tmp_path: Path) -> None:
    result = cross_plan_conflict(_ctx(tmp_path, plan_frontmatter={}))
    assert result == {"hits": []}


def test_cross_plan_conflict_finds_scope_overlap(tmp_path: Path) -> None:
    plans_dir = tmp_path / "docs" / "plans"
    plans_dir.mkdir(parents=True)

    this_plan = plans_dir / "this-plan.md"
    this_plan.write_text("---\nscope:\n  - some/shared/\n---\nbody\n", encoding="utf-8")

    sibling = plans_dir / "sibling-plan.md"
    sibling.write_text(
        "---\nscope:\n  - some/shared/file.py\n---\nsibling body\n", encoding="utf-8"
    )

    disjoint = plans_dir / "disjoint-plan.md"
    disjoint.write_text("---\nscope:\n  - other/place.py\n---\nbody\n", encoding="utf-8")

    ctx = _ctx(
        tmp_path,
        plan_path=this_plan,
        plan_frontmatter={"scope": ["some/shared/"]},
    )
    result = cross_plan_conflict(ctx)

    assert result["hits"] == [
        {
            "plan_path": "docs/plans/sibling-plan.md",
            "overlapping_paths": ["some/shared/", "some/shared/file.py"],
            "beyond_declared_scope": [],
        }
    ]


_SPINE_SIBLING = """---
scope:
  - coordinator_core/session/touched.py
---

## Tasks

```yaml plan-tasks
- id: AC13
  title: teach the reaper the new record shape
  surface: coordinator_core/ops/session/reap.py
  writes:
    - coordinator_core/ops/session/reap.py
```
"""

_AC_SIBLING = """---
scope:
  - elsewhere/other.py
---

## Acceptance Criteria

| # | criterion | state |
|---|---|---|
| AC1 | `pkg/mod.py` grows a positive gate, proven by `_some_symbol`. | open |
"""

_CITATION_OUTSIDE_AC_SIBLING = """---
scope:
  - elsewhere/other.py
---

## Problem

`pkg/mod.py` is where the symptom shows up.

## Anti-scope

Do not touch `pkg/mod.py`.
"""

_MALFORMED_SPINE_SIBLING = """---
scope:
  - pkg/mod.py
---

## Tasks

```yaml plan-tasks
- id: C1
  writes: not-a-list
  depends_on: [{nope: true}]
```
"""


def test_cross_plan_conflict_sees_a_write_site_only_the_spine_declares(tmp_path: Path) -> None:
    plans_dir = tmp_path / "docs" / "plans"
    plans_dir.mkdir(parents=True)

    this_plan = plans_dir / "this-plan.md"
    this_plan.write_text(
        "---\nscope:\n  - coordinator_core/ops/session/reap.py\n---\nbody\n",
        encoding="utf-8",
    )
    (plans_dir / "sibling-plan.md").write_text(_SPINE_SIBLING, encoding="utf-8")

    ctx = _ctx(
        tmp_path,
        plan_path=this_plan,
        plan_frontmatter={"scope": ["coordinator_core/ops/session/reap.py"]},
        plan_body="body\n",
    )
    result = cross_plan_conflict(ctx)

    assert result["hits"] == [
        {
            "plan_path": "docs/plans/sibling-plan.md",
            "overlapping_paths": ["coordinator_core/ops/session/reap.py"],
            "beyond_declared_scope": ["coordinator_core/ops/session/reap.py"],
        }
    ]


def test_cross_plan_conflict_sees_a_write_site_only_an_ac_body_names(tmp_path: Path) -> None:
    plans_dir = tmp_path / "docs" / "plans"
    plans_dir.mkdir(parents=True)

    this_plan = plans_dir / "this-plan.md"
    this_plan.write_text("---\nscope:\n  - pkg/mod.py\n---\nbody\n", encoding="utf-8")
    (plans_dir / "sibling-plan.md").write_text(_AC_SIBLING, encoding="utf-8")

    ctx = _ctx(
        tmp_path,
        plan_path=this_plan,
        plan_frontmatter={"scope": ["pkg/mod.py"]},
        plan_body="body\n",
    )
    result = cross_plan_conflict(ctx)

    assert result["hits"] == [
        {
            "plan_path": "docs/plans/sibling-plan.md",
            "overlapping_paths": ["pkg/mod.py"],
            "beyond_declared_scope": ["pkg/mod.py"],
        }
    ]


def test_cross_plan_conflict_ignores_paths_cited_outside_the_ac_section(tmp_path: Path) -> None:
    plans_dir = tmp_path / "docs" / "plans"
    plans_dir.mkdir(parents=True)

    this_plan = plans_dir / "this-plan.md"
    this_plan.write_text("---\nscope:\n  - pkg/mod.py\n---\nbody\n", encoding="utf-8")
    (plans_dir / "sibling-plan.md").write_text(
        _CITATION_OUTSIDE_AC_SIBLING, encoding="utf-8"
    )

    ctx = _ctx(
        tmp_path,
        plan_path=this_plan,
        plan_frontmatter={"scope": ["pkg/mod.py"]},
        plan_body="body\n",
    )

    assert cross_plan_conflict(ctx)["hits"] == []


def test_cross_plan_conflict_survives_a_siblings_malformed_spine(tmp_path: Path) -> None:
    plans_dir = tmp_path / "docs" / "plans"
    plans_dir.mkdir(parents=True)

    this_plan = plans_dir / "this-plan.md"
    this_plan.write_text("---\nscope:\n  - pkg/mod.py\n---\nbody\n", encoding="utf-8")
    (plans_dir / "sibling-plan.md").write_text(
        _MALFORMED_SPINE_SIBLING, encoding="utf-8"
    )

    ctx = _ctx(
        tmp_path,
        plan_path=this_plan,
        plan_frontmatter={"scope": ["pkg/mod.py"]},
        plan_body="body\n",
    )
    result = cross_plan_conflict(ctx)

    assert [hit["plan_path"] for hit in result["hits"]] == ["docs/plans/sibling-plan.md"]
    assert result["hits"][0]["overlapping_paths"] == ["pkg/mod.py"]


def test_cross_plan_conflict_finds_overlap_when_sibling_site_carries_dot_slash(tmp_path: Path) -> None:
    plans_dir = tmp_path / "docs" / "plans"
    plans_dir.mkdir(parents=True)

    this_plan = plans_dir / "this-plan.md"
    this_plan.write_text(
        "---\nscope:\n  - coordinator_core/x.py\n---\nbody\n", encoding="utf-8"
    )
    sibling = plans_dir / "sibling-plan.md"
    sibling.write_text(
        "---\nscope:\n  - ./coordinator_core/x.py\n---\nsibling body\n", encoding="utf-8"
    )

    ctx = _ctx(
        tmp_path,
        plan_path=this_plan,
        plan_frontmatter={"scope": ["coordinator_core/x.py"]},
        plan_body="body\n",
    )
    result = cross_plan_conflict(ctx)

    assert result["hits"] == [
        {
            "plan_path": "docs/plans/sibling-plan.md",
            "overlapping_paths": ["./coordinator_core/x.py", "coordinator_core/x.py"],
            "beyond_declared_scope": [],
        }
    ]


def test_cross_plan_conflict_finds_overlap_when_own_site_carries_dot_slash(tmp_path: Path) -> None:
    plans_dir = tmp_path / "docs" / "plans"
    plans_dir.mkdir(parents=True)

    this_plan = plans_dir / "this-plan.md"
    this_plan.write_text(
        "---\nscope:\n  - ./coordinator_core/y.py\n---\nbody\n", encoding="utf-8"
    )
    sibling = plans_dir / "sibling-plan.md"
    sibling.write_text(
        "---\nscope:\n  - coordinator_core/y.py\n---\nsibling body\n", encoding="utf-8"
    )

    ctx = _ctx(
        tmp_path,
        plan_path=this_plan,
        plan_frontmatter={"scope": ["./coordinator_core/y.py"]},
        plan_body="body\n",
    )
    result = cross_plan_conflict(ctx)

    assert result["hits"] == [
        {
            "plan_path": "docs/plans/sibling-plan.md",
            "overlapping_paths": ["./coordinator_core/y.py", "coordinator_core/y.py"],
            "beyond_declared_scope": [],
        }
    ]


def test_cross_plan_conflict_stops_ac_section_at_malformed_next_heading(tmp_path: Path) -> None:
    """`_NEXT_H2_RE` bounds the AC section on ANY `##` line regardless of
    spacing — early truncation is the priced failure mode, not over-running
    a malformed heading (`##Anti-scope`, no space) into the next section and
    harvesting its deliberately-disclaimed citation as a write site.
    Review: coordinator:code-reviewer (WSC-B, a676367b)."""
    plans_dir = tmp_path / "docs" / "plans"
    plans_dir.mkdir(parents=True)

    this_plan = plans_dir / "this-plan.md"
    this_plan.write_text("---\nscope:\n  - pkg/mod.py\n---\nbody\n", encoding="utf-8")

    sibling = plans_dir / "sibling-plan.md"
    sibling.write_text(
        "---\nscope:\n  - elsewhere/other.py\n---\n\n"
        "## Acceptance Criteria\n\n"
        "| # | criterion | state |\n"
        "|---|---|---|\n"
        "| AC1 | nothing cited here | open |\n"
        "##Anti-scope\n\n"
        "Do not touch `pkg/mod.py`.\n",
        encoding="utf-8",
    )

    ctx = _ctx(
        tmp_path,
        plan_path=this_plan,
        plan_frontmatter={"scope": ["pkg/mod.py"]},
        plan_body="body\n",
    )

    assert cross_plan_conflict(ctx)["hits"] == []


def test_cross_plan_conflict_skips_closed_sibling(tmp_path: Path) -> None:
    plans_dir = tmp_path / "docs" / "plans"
    plans_dir.mkdir(parents=True)

    this_plan = plans_dir / "this-plan.md"
    this_plan.write_text("---\nscope:\n  - some/shared/\n---\nbody\n", encoding="utf-8")

    closed_sibling = plans_dir / "closed-sibling-plan.md"
    closed_sibling.write_text(
        "---\nstatus: closed\nscope:\n  - some/shared/file.py\n---\nbody\n", encoding="utf-8"
    )

    ctx = _ctx(
        tmp_path,
        plan_path=this_plan,
        plan_frontmatter={"scope": ["some/shared/"]},
    )
    result = cross_plan_conflict(ctx)

    assert result["hits"] == []


def test_amends_assumption_no_plan_undetermined(tmp_path: Path) -> None:
    result = amends_assumption(_ctx(tmp_path))
    assert result["undetermined"] is True


def test_amends_assumption_no_table_undetermined(tmp_path: Path) -> None:
    plan_path = tmp_path / "plan.md"
    result = amends_assumption(
        _ctx(tmp_path, plan_path=plan_path, plan_body="# just prose, no table\n")
    )
    assert result["undetermined"] is True
    assert "Cross-plan coordination" in result["reason"]


def test_amends_assumption_finds_a_text_match(tmp_path: Path) -> None:
    plans_dir = tmp_path / "docs" / "plans"
    plans_dir.mkdir(parents=True)

    this_plan = plans_dir / "this-plan.md"
    body = (
        "## Cross-plan coordination\n\n"
        "| Sibling plan | Assumption it carries | Disposition |\n"
        "|---|---|---|\n"
        "| `sibling-plan.md` | Wave 1 always returns gates as an empty dict | Extended |\n"
    )
    this_plan.write_text(body, encoding="utf-8")

    sibling = plans_dir / "sibling-plan.md"
    sibling.write_text(
        "---\nstatus: open\n---\n"
        "Wave 1 always returns gates as an empty dict, by construction.\n",
        encoding="utf-8",
    )

    closed_sibling = plans_dir / "closed-plan.md"
    closed_sibling.write_text(
        "---\nstatus: closed\n---\n"
        "Wave 1 always returns gates as an empty dict, by construction.\n",
        encoding="utf-8",
    )

    result = amends_assumption(_ctx(tmp_path, plan_path=this_plan, plan_body=body))
    assert result["candidate"] is True
    assert result["matched_plan"] == "docs/plans/sibling-plan.md"


def test_amends_assumption_no_match_returns_false(tmp_path: Path) -> None:
    plans_dir = tmp_path / "docs" / "plans"
    plans_dir.mkdir(parents=True)

    this_plan = plans_dir / "this-plan.md"
    body = (
        "## Cross-plan coordination\n\n"
        "| Sibling plan | Assumption it carries | Disposition |\n"
        "|---|---|---|\n"
        "| `sibling-plan.md` | A wildly specific and unmatched assumption string | Extended |\n"
    )
    this_plan.write_text(body, encoding="utf-8")

    sibling = plans_dir / "sibling-plan.md"
    sibling.write_text(
        "---\nstatus: open\n---\nSomething entirely unrelated.\n", encoding="utf-8"
    )

    result = amends_assumption(_ctx(tmp_path, plan_path=this_plan, plan_body=body))
    assert result == {"candidate": False, "matched_plan": None}
