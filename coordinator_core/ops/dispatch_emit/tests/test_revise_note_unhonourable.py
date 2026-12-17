"""workflow.revise `note`: a note naming a row the plan spine lacks, or a path no widen_row can admit, is refused
with code `revise-note-unhonourable` and writes nothing; a note naming nothing (or only spine rows) stays accepted."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

RUN = "ask-20261216T000000-abc999"
SIZING_REL = "state/sizings/2026-12-16-note-unhonourable.yaml"
PLAN_REL = "docs/plans/2026-12-16-note-unhonourable.md"

PLAN = """---
title: p
---

# p

## Tasks

```yaml plan-tasks
- id: C1
  title: first
  change_kind: script-edit
  surface: pkg/a.py
  writes:
    - pkg/a.py
- id: C2
  title: second
  change_kind: script-edit
  surface: pkg/b.py
  writes:
    - pkg/b.py
```
"""


@pytest.fixture
def world(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / PLAN_REL).parent.mkdir(parents=True)
    (tmp_path / PLAN_REL).write_text(PLAN, encoding="utf-8", newline="\n")
    (tmp_path / SIZING_REL).parent.mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "x", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "do x"}], "plan": PLAN_REL,
    }
    (tmp_path / SIZING_REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8", newline="\n")
    rl.start(tmp_path, RUN, all_of_pm_ask=False)
    rl.bind(tmp_path, RUN, SIZING_REL, ask_text="a raw ask")
    return tmp_path


def _notes(root: Path) -> list:
    return rl._note_entries(rl.run_dir(root, RUN), RUN)


def _revise(root: Path, note: str) -> dict:
    return rl._handler({"run_id": RUN, "note": note}, repo_root=root)


def test_a_note_naming_a_row_off_the_spine_is_refused_with_the_code_and_nothing_stored(world: Path) -> None:
    reply = _revise(world, "please also redo C9 after C1")

    assert reply["code"] == "revise-note-unhonourable" and "C9" in reply["error"], reply
    assert _notes(world) == []


@pytest.mark.parametrize("note", ["tighten C1 and C2", "R1 and AC3 and UTF8 are fine", "free prose naming nothing", "see C1."])
def test_a_note_naming_spine_rows_or_nothing_is_accepted(world: Path, note: str) -> None:
    reply = _revise(world, note)

    assert "error" not in reply, reply
    assert len(_notes(world)) == 1


@pytest.mark.parametrize("path", ["/etc/x", "../../escape.py"])
def test_a_widen_to_path_no_row_can_admit_is_refused(world: Path, path: str) -> None:
    reply = _revise(world, f"widen to {path}")

    assert reply["code"] == "revise-note-unhonourable" and path in reply["error"], reply
    assert _notes(world) == []


def test_a_widen_to_path_under_scratch_root_is_admissible(world: Path, monkeypatch, tmp_path: Path) -> None:
    from coordinator_core import machine_resolver

    root = (tmp_path / "scratch").as_posix()
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, *a, **k: root if key == "paths.scratch_root" else None)

    reply = _revise(world, f"widen to {root}/probe/x")

    assert "error" not in reply, reply
    assert len(_notes(world)) == 1
