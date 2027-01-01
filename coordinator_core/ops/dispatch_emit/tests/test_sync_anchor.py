"""sync_anchor: recorded upstream sha stays an ancestor of HEAD after upstream advances; unknown shas and missing upstreams read None."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.frontmatter.primitives import stamp_approved_body_sha
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import sync_anchor
from coordinator_core.ops.plan_tasks_mutate import _handler
from coordinator_core.ops.tests.test_plan_tasks_mutate import _make_git_repo, _seed_plan

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_PLAN = """\
---
title: "Sync Plan"
status: ready
---

# Sync Plan

## Tasks

```yaml plan-tasks
- id: S1
  title: Sync with origin
  change_kind: script-edit
  surface: some/path.py
  queue_scope: project
  deferred: false
  em_run: true
  body: |
    Merge origin.
- id: C1
  title: Build it
  change_kind: script-edit
  surface: some/path.py
  queue_scope: project
  deferred: false
  body: |
    Build.
```

## Trailer
"""


def _git(cwd: Path, *args: str) -> str:
    done = git_setup.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return done.stdout.strip()


def _commit(cwd: Path, name: str) -> None:
    (cwd / name).write_text(name, encoding="utf-8")
    _git(cwd, "add", name)
    _git(cwd, "commit", "-m", name)


def _repo_with_upstream(tmp_path: Path):
    repo = _make_git_repo(tmp_path)
    remote = tmp_path / "remote.git"
    _git(repo, "init", "--bare", "-b", "main", str(remote))
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-u", "origin", "main")
    other = tmp_path / "other"
    _git(tmp_path, "clone", str(remote), str(other))
    _git(other, "config", "user.email", "o@agent-klabauter.test")
    _git(other, "config", "user.name", "Other")
    _git(other, "config", "commit.gpgsign", "false")
    return repo, other


def _append(repo: Path, plan: Path, row: str) -> None:
    result = asyncio.run(
        _handler(
            {"verb": "evidence-append", "plan_path": str(plan), "id": row, "text": "synced"},
            repo_root=repo / ".git",
        )
    )
    assert result["exit_code"] == 0, result


def test_recorded_upstream_stays_reached_after_upstream_advances(tmp_path):
    repo, other = _repo_with_upstream(tmp_path)
    plan = _seed_plan(repo, "s.md", "")
    plan.write_text(stamp_approved_body_sha(_PLAN), encoding="utf-8", newline="")

    _append(repo, plan, "S1")
    _append(repo, plan, "C1")

    anchors = sync_anchor.recorded_anchors(plan.read_text(encoding="utf-8"), plan)
    assert list(anchors) == ["S1"]
    recorded = anchors["S1"]["upstream_sha"]
    assert recorded == sync_anchor.upstream_sha(repo)
    assert anchors["S1"]["head_sha"] == sync_anchor.head_sha(repo)

    _commit(other, "advance.txt")
    _git(other, "push", "origin", "main")
    _git(repo, "fetch", "origin")

    assert sync_anchor.upstream_sha(repo) != recorded
    assert _git(repo, "rev-list", "--count", "HEAD..@{upstream}") == "1"
    assert sync_anchor.reached(repo, recorded) is True
    assert sync_anchor.reached(repo, sync_anchor.upstream_sha(repo)) is False


def test_reached_unknown_sha_and_no_upstream_read_none(tmp_path):
    repo = _make_git_repo(tmp_path)
    assert sync_anchor.upstream_sha(repo) is None
    assert sync_anchor.head_sha(repo)
    assert sync_anchor.reached(repo, "0" * 40) is None
    assert sync_anchor.reached(repo, "--output=x") is None
    assert sync_anchor.reached(tmp_path / "not-a-repo", "abc") is None


def test_recorded_anchors_empty_without_evidence_or_plan(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "s.md", "")
    plan.write_text(stamp_approved_body_sha(_PLAN), encoding="utf-8", newline="")
    assert sync_anchor.recorded_anchors(plan.read_text(encoding="utf-8"), plan) == {}
    assert sync_anchor.recorded_anchors("no spine", tmp_path / "missing.md") == {}


def test_main_prints_anchors_with_reached(tmp_path, capsys):
    repo, other = _repo_with_upstream(tmp_path)
    plan = _seed_plan(repo, "s.md", "")
    plan.write_text(stamp_approved_body_sha(_PLAN), encoding="utf-8", newline="")
    _append(repo, plan, "S1")
    _commit(other, "advance.txt")
    _git(other, "push", "origin", "main")
    _git(repo, "fetch", "origin")

    assert sync_anchor.main([str(plan), "--root", str(repo)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["S1"]["reached"] is True

    bare = _seed_plan(repo, "none.md", "")
    bare.write_text(stamp_approved_body_sha(_PLAN), encoding="utf-8", newline="")
    assert sync_anchor.main([str(bare), "--root", str(repo)]) == 0
    assert json.loads(capsys.readouterr().out) == {}
