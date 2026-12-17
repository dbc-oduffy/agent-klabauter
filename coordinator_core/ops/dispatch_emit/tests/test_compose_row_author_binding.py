"""compose stages a widened row under its bound `author` (widen_row.jsonl); a judge row keeps its judge agent type,
and an external-scope write reaches the row's brief as an absolute path with its receipt."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import emit as _emit, falsifier_integrity_phase as fip
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.ask_stage import external_scope_clause, stage, widen_row_bindings
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts

PLAN_REL = "docs/plans/2026-12-16-author-binding.md"
REVIEWED_REL = "docs/plans/2026-12-16-reviewed.md"
EXECUTOR = "coordinator:executor"
AUTHOR = _emit._ENRICHER_AGENT_TYPE  # a pinned non-executor type
JUDGE = fip.REVIEWER_AGENT_TYPE
EXT = "/Users/dev/scratch/probe/x"
RECEIPT = "ext-0123456789abcdef"

_REVIEWED = """---
title: Reviewed
prime_exit_criterion:
  statement: the gate can fail
  falsifier:
    how: run tools/inst.py
    baseline_output: green today
    baseline_ref: abc1234
    expected_when_true: red
---
# Reviewed
"""

_PLAN = f"""---
title: Host
---
# Host

## Tasks

```yaml plan-tasks
- id: X1
  title: Write a module
  change_kind: script-edit
  surface: pkg/a.py
  writes:
    - pkg/a.py
- id: X2
  title: Write another module
  change_kind: script-edit
  surface: pkg/b.py
  writes:
    - pkg/b.py
- id: S1
  title: Blinded review
  change_kind: verification
  agent_type: {JUDGE}
  falsifier_review_of: {REVIEWED_REL}
  surface: {REVIEWED_REL}
  writes: []
```
"""


@pytest.fixture(autouse=True)
def _rubric(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path_factory.mktemp("rubric") / "falsifier-integrity-reviewer.md"
    path.write_text("rubric A\n", encoding="utf-8")
    monkeypatch.setattr(fip, "_reviewer_rubric_path", lambda: path)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "inst.py").write_text("print('ok')\n", encoding="utf-8", newline="\n")
    write_run_scripts(tmp_path, "r1")
    (tmp_path / PLAN_REL).write_text(_PLAN, encoding="utf-8", newline="\n")
    (tmp_path / REVIEWED_REL).write_text(_REVIEWED, encoding="utf-8", newline="\n")
    return tmp_path


def _record(root: Path, *lines: dict) -> None:
    d = record_dir(root, "r1")
    d.mkdir(parents=True, exist_ok=True)
    (d / "widen_row.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8", newline="\n")


def _rows(root: Path) -> dict:
    manifest = stage(root, run_id="r1", plan_rel=PLAN_REL)
    return {r.id: (r, (root / r.brief_path).read_text(encoding="utf-8")) for r in manifest.rows}


def test_a_widened_row_composes_under_its_author_and_other_rows_keep_theirs(repo: Path) -> None:
    _record(repo, {"chunk": "X1", "path": "pkg/a.py", "reason": "r", "author": AUTHOR})

    rows = _rows(repo)

    assert rows["X1"][0].agent_type == AUTHOR
    assert rows["X2"][0].agent_type == EXECUTOR


def test_no_widen_record_leaves_every_row_on_its_derived_type(repo: Path) -> None:
    rows = _rows(repo)

    assert rows["X1"][0].agent_type == EXECUTOR and rows["S1"][0].agent_type == JUDGE


def test_a_judge_row_keeps_the_judge_agent_type_when_an_author_is_recorded_for_it(repo: Path) -> None:
    _record(repo, {"chunk": "S1", "path": "pkg/a.py", "reason": "r", "author": AUTHOR})

    assert _rows(repo)["S1"][0].agent_type == JUDGE


def test_a_judge_type_never_binds_as_an_author(repo: Path) -> None:
    _record(repo, {"chunk": "X1", "path": "pkg/a.py", "reason": "r", "author": JUDGE})

    assert _rows(repo)["X1"][0].agent_type == EXECUTOR


def test_an_external_path_reaches_the_row_brief_absolute_with_its_receipt(repo: Path) -> None:
    _record(repo, {"chunk": "X1", "path": EXT, "reason": "r", "scope": "external", "receipt": RECEIPT})

    rows = _rows(repo)

    assert f"{EXT} (receipt {RECEIPT})" in rows["X1"][1]
    assert EXT not in rows["X2"][1]
    assert EXT not in rows["X1"][0].writes


def test_bindings_read_the_last_author_and_each_external_path_once(tmp_path: Path) -> None:
    (tmp_path / "widen_row.jsonl").write_text(
        "".join(json.dumps(x) + "\n" for x in (
            {"chunk": "X1", "author": "a:one"},
            {"chunk": "X1", "author": "a:two", "path": EXT, "scope": "external", "receipt": RECEIPT},
            {"chunk": "X1", "path": EXT, "scope": "external", "receipt": RECEIPT},
            {"chunk": "X1", "path": "pkg/a.py", "receipt": "ignored-not-external"},
        )) + "not json\n",
        encoding="utf-8", newline="\n",
    )

    authors, external = widen_row_bindings([tmp_path, tmp_path / "absent"])

    assert authors == {"X1": "a:two"}
    assert external == {"X1": [{"path": EXT, "receipt": RECEIPT}]}
    assert external_scope_clause([]) == ""
