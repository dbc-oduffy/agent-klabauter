"""A revise `note` naming an existing repo file outside a staged run's footprint warns in the reply
(`note_uncovered {paths, reason}` naming `add_paths`); it still never widens, adds no row and is still stored."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts

RUN = "ask-20261216T000000-abc123"
REL = "state/sizings/2026-12-16-note-names-paths.yaml"
PLAN_REL = "docs/plans/2026-12-16-note-names-paths.md"
INSIDE = "pkg/inside.py"
OUTSIDE = "docs/x.md"

PLAN = f"""---
deliverable_id: dlv-notenamespaths-abc123
---
# Note names paths

## Tasks

```yaml plan-tasks
- id: C7
  title: probe
  change_kind: code-edit
  surface: {INSIDE}
  writes:
    - {INSIDE}
```
"""


@pytest.fixture
def bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A halted, staged run bound to a sizing whose readable plan holds the one-file row C7."""
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda *a, **k: None)
    (tmp_path / ".git").mkdir()
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / PLAN_REL).write_text(PLAN, encoding="utf-8", newline="\n")
    doc = {
        "schema": "sizing-object", "intent": "x", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "do x"}], "plan": PLAN_REL,
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    write_run_scripts(tmp_path, RUN)
    rl.start(tmp_path, RUN, all_of_pm_ask=False)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    record_dir = tmp_path / RECORD_DIR_ROOT / RUN
    record_dir.mkdir(parents=True, exist_ok=True)
    halted_run.write_halt_marker(
        record_dir, halted="dependents_unstarted", sizing_rel=REL, plan_rel=PLAN_REL, reason="C8 held on C7",
    )
    for rel in (INSIDE, OUTSIDE):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x = 1\n", encoding="utf-8")
    manifest = {"doc_writes": [], "rows": [{"id": "C7", "writes": [INSIDE], "writes_under": []}]}
    (rl.run_dir(tmp_path, RUN) / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def _register_texts(repo: Path) -> list[str]:
    from coordinator_core.ops import requirement_register as rr

    return [r["source_text"] for r in rr.read_register((repo / REL).read_text(encoding="utf-8")).rows]


def test_a_note_naming_an_uncovered_file_warns_naming_add_paths_and_widens_nothing(bound: Path) -> None:
    before = _register_texts(bound)
    outcome: dict = {}
    rl.revise(bound, RUN, note=f"edit {OUTSIDE}", outcome=outcome)
    assert outcome["note_uncovered"]["paths"] == [OUTSIDE]
    assert "add_paths" in outcome["note_uncovered"]["reason"]
    assert "id: W1" not in (bound / PLAN_REL).read_text(encoding="utf-8")
    assert "footprint_widened" not in outcome
    assert _register_texts(bound) == before
    assert f"edit {OUTSIDE}" in (rl.run_dir(bound, RUN) / rl.NOTES_FILE).read_text(encoding="utf-8")


def test_a_note_naming_only_a_covered_file_carries_no_warning(bound: Path) -> None:
    outcome: dict = {}
    rl.revise(bound, RUN, note=f"edit {INSIDE}", outcome=outcome)
    assert "note_uncovered" not in outcome


def test_a_note_naming_no_path_carries_no_warning(bound: Path) -> None:
    outcome: dict = {}
    rl.revise(bound, RUN, note="the build is slow today", outcome=outcome)
    assert "note_uncovered" not in outcome


def test_the_op_reply_carries_the_warning_and_the_note_is_stored(bound: Path) -> None:
    reply = rl._handler({"run_id": RUN, "note": f"edit {OUTSIDE}"}, repo_root=bound)
    assert reply["note_uncovered"]["paths"] == [OUTSIDE]
    assert "add_paths" in reply["note_uncovered"]["reason"]
    stored = (rl.run_dir(bound, RUN) / rl.NOTES_FILE).read_text(encoding="utf-8")
    assert f"edit {OUTSIDE}" in stored
