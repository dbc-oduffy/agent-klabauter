"""A revise note is owed as a row unless one executor row's footprint covers every path it names."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import in_run_widen
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import revise_absorb as ra
from coordinator_core.ops.dispatch_emit.tests.test_revise_absorb import PLAN, REL, RUN, _pending, _repo

OLD = "coordinator_core/ops/dispatch_emit/op.py"
NEW = "coordinator_core/ops/dispatch_emit/new_mod.py"
EM_ROW_WRITE = "docs/em_notes.md"

SPINE = """## Tasks

```yaml plan-tasks
- id: C1
  title: executor row
  agent_type: coordinator:executor
  writes:
    - {old}
  body: |
    edit the op
- id: C4
  title: em row
  em_run: true
  writes:
    - {em_write}
  body: |
    run it by hand
```
"""


@pytest.fixture
def root(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    (repo / OLD).parent.mkdir(parents=True)
    (repo / OLD).write_text("x = 1\n", encoding="utf-8")
    (repo / EM_ROW_WRITE).write_text("y = 1\n", encoding="utf-8")
    monkeypatch.setattr(rl._TrackedIndex, "paths", lambda self: frozenset({OLD, EM_ROW_WRITE}))
    plan = repo / PLAN
    plan.write_text(plan.read_text(encoding="utf-8") + SPINE.format(old=OLD, em_write=EM_ROW_WRITE), encoding="utf-8")
    return repo


def _note(root, text):
    assert rl._handler({"run_id": RUN, "note": text}, repo_root=root)["ok"] is True


def _owed(root):
    return [r["id"] for r in _pending(root)["rows"] if r.get("kind") == ra.NOTE_KIND]


def test_a_note_naming_an_existing_write_and_a_new_path_is_owed(root):
    _note(root, f"edit {OLD} and create {NEW}")

    assert _owed(root) == ["N1"]


def test_a_note_naming_an_em_owed_row_with_new_paths_is_owed(root):
    _note(root, f"C4 is executor work: create {NEW}")

    assert _owed(root) == ["N1"]
    assert ra.promises_replan(root, RUN, PLAN)


def test_a_note_naming_only_an_em_owed_rows_id_is_owed(root):
    _note(root, "C4 must run as executor work")

    assert _owed(root) == ["N1"]


def test_a_note_whose_every_path_is_in_one_executor_rows_writes_is_not_owed(root):
    _note(root, f"edit {OLD} to log the refire")

    assert _owed(root) == []
    assert not ra.promises_replan(root, RUN, PLAN)


def test_a_note_citing_an_executor_rows_write_without_an_edit_verb_is_not_owed(root):
    _note(root, f"{OLD} already logs the refire")

    assert _owed(root) == []


def test_a_note_path_inside_an_em_owed_rows_writes_is_owed(root):
    _note(root, f"edit {EM_ROW_WRITE}")

    assert _owed(root) == ["N1"]


def test_a_widen_recorded_against_the_row_counts_as_its_write(root):
    _note(root, f"edit {OLD} and create {NEW}")
    assert _owed(root) == ["N1"]

    in_run_widen.record_widen(rl.run_dir(root, RUN), "C1", NEW)

    assert _owed(root) == []


def test_a_revise_attributed_widen_belongs_to_no_row(root):
    _note(root, f"edit {OLD} and create {NEW}")

    in_run_widen.record_widen(rl.run_dir(root, RUN), "revise", NEW)

    assert _owed(root) == ["N1"]


def test_promises_replan_is_true_for_an_owed_note_and_false_without_one(root):
    assert not ra.promises_replan(root, RUN, PLAN)

    _note(root, f"create {NEW}")

    assert ra.promises_replan(root, RUN, PLAN)


def test_the_author_prompt_flips_an_em_owed_row_and_keeps_edit_guarded_paths_em_owed():
    js = ra.absorb_tail_js(plan_path=PLAN, run_id=RUN)

    assert "EM-owed row" in js and "verb stamp" in js and "coordinator:executor" in js
    assert "is_edit_guarded" in js and "stays EM-owed" in js
