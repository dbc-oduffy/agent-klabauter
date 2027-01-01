"""judge() holds a `met` row mapped to an untrack spine row as owed before the landing and settles it from
`git ls-files` after it; terminal_commit_ledger discharges `index_untrack` only on clean evidence."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import terminal_commit_ledger as tcl
from coordinator_core.win_portability import no_console_creationflags

PLAN = """---
title: p
---

## Tasks

```yaml plan-tasks
- id: C1
  title: untrack a
  writes:
    - a.py
  register_rows: ["R1"]
  disposition: open
  acceptance: "untracked: git ls-files a.py prints nothing"
- id: C2
  title: ordinary
  writes:
    - b.py
  register_rows: ["R2"]
  disposition: open
  acceptance: "pytest passes"
```
"""


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True,
        capture_output=True, text=True, **no_console_creationflags(),
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    for name in ("a.py", "b.py"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    return tmp_path


def _ledger() -> rl.Ledger:
    return rl.Ledger(
        items=[
            rl.Item(id="R1", text="untrack a", anchor="a", origin="pm", at="2026-11-18"),
            rl.Item(id="R2", text="other", anchor="b", origin="plan-row", at="2026-11-18"),
        ],
        all_of_pm_ask=False, sizing_rel=None, withheld=[],
    )


def _judge(repo: Path, items: list) -> dict:
    return rl.judge(_ledger(), {"items": items}, repo_root=repo, plan_text=PLAN)


_MET1 = {"id": "R1", "status": "met", "evidence": "removed from the index"}
_MET2 = {"id": "R2", "status": "met", "evidence": "tests pass"}


def test_a_still_indexed_file_on_disk_is_held_as_post_commit_and_never_open(repo) -> None:
    out = _judge(repo, [_MET1, _MET2])
    assert out["failures"] == [] and out["open"] == [], out


def test_a_removed_file_on_disk_stands_as_met(repo) -> None:
    _git(repo, "rm", "--cached", "-q", "a.py")
    out = _judge(repo, [_MET1, _MET2])
    assert out["failures"] == [] and out["open"] == [], out


def test_an_unlinked_file_is_a_failure(repo) -> None:
    _git(repo, "rm", "--cached", "-q", "a.py")
    (repo / "a.py").unlink()
    out = _judge(repo, [_MET1, _MET2])
    assert [f["id"] for f in out["failures"]] == ["R1"]
    assert "not a file on disk" in out["failures"][0]["reason"]


def test_index_untrack_on_a_non_untrack_row_is_a_failure(repo) -> None:
    item = {"id": "R2", "status": "post_commit", "post_commit_acts": ["index_untrack"]}
    out = _judge(repo, [_MET1, item])
    assert [f["id"] for f in out["failures"]] == ["R2"]


def test_an_omitted_row_credited_through_the_criterion_is_checked_too(repo) -> None:
    _git(repo, "rm", "--cached", "-q", "a.py")
    (repo / "a.py").unlink()
    plan = PLAN.replace("---\n\n## Tasks", "register_claims:\n  rows: [R1]\n---\n\n## Tasks", 1)
    out = rl.judge(
        _ledger(), {"items": [{"id": "criterion", "status": "met", "evidence": "x"}, _MET2]},
        repo_root=repo, plan_text=plan, verdict_basis=(datetime.now(timezone.utc), {i.id: rl._row_digest({rl.rr.ROW_TEXT: i.text}) for i in _ledger().items}),
    )
    assert [f["id"] for f in out["failures"]] == ["R1"]


@pytest.mark.parametrize("reply, owed", [
    ({"untrack_evidence": {"clean": True, "reason": None}}, False),
    ({"untrack_evidence": {"clean": False, "reason": "still in the index: a.py"}}, True),
    ({}, True),
])
def test_the_landing_discharges_index_untrack_only_on_clean_evidence(reply, owed) -> None:
    verdict = {"items": [{"id": "R1", "status": "post_commit", "post_commit_acts": ["index_untrack"]}]}
    got = tcl._lifecycle_owed(verdict, "abc", reply, None, None)
    assert bool(got) is owed
    if owed:
        assert got[0]["acts"] == ["index_untrack"]


def test_the_close_discharges_index_untrack_as_a_landing_act() -> None:
    assert rl.close_dischargeable({"id": "R1", "status": "post_commit", "post_commit_acts": ["index_untrack"]})
