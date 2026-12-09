"""workflow.revise `unwiden` withdraws an engine-written footprint-widen row (`W<n>`, body marked
`Engine-written by workflow.revise on run `) and its widen records so `run_footprint` stops covering the
paths; any other row, and any combination with a write-early input, refuses with nothing written."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block
from coordinator_core.ops.dispatch_emit import in_run_widen
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

RUN = "warp-2026-11-02-x-6fcf46-20261102T200256-bf0de2"
PRED = "warp-2026-11-01-x-6fcf46-20261101T200256-aaaaaa"
SIZING_REL = "state/sizings/s.yaml"
PLAN_REL = "docs/plans/2026-11-02-p.md"
INSIDE = "pkg/inside.py"
OUTSIDE = "pkg/outside.py"
OTHER = "pkg/other.py"

_PLAN = """---
title: p
created: 2026-11-02
grouping_approvals:
  do:
    status: pending
  spun_off:
    status: pending
  defer:
    status: pending
  ruled_out:
    status: pending
---

# p

## Tasks

```yaml plan-tasks
- id: C1
  title: first
  writes:
    - pkg/inside.py
```
"""


def _make(tmp_path: Path, *, plan: bool = True, bind: bool = True) -> Path:
    (tmp_path / ".git").mkdir()
    for rel in (INSIDE, OUTSIDE, OTHER):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x = 1\n", encoding="utf-8")
    sizing = {"schema": "sizing-object", "intent": "x"}
    if plan:
        (tmp_path / "docs" / "plans").mkdir(parents=True)
        (tmp_path / PLAN_REL).write_text(_PLAN, encoding="utf-8")
        sizing["plan"] = PLAN_REL
    (tmp_path / SIZING_REL).parent.mkdir(parents=True)
    (tmp_path / SIZING_REL).write_text(yaml.safe_dump(sizing), encoding="utf-8")
    rl.start(tmp_path, RUN)
    if bind:
        rl.bind(tmp_path, RUN, SIZING_REL)
    manifest = {"doc_writes": [], "rows": [{"id": "C1", "writes": [INSIDE], "writes_under": []}]}
    (rl.run_dir(tmp_path, RUN) / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _make(tmp_path)


def _plan_text(repo: Path) -> str:
    return (repo / PLAN_REL).read_text(encoding="utf-8")


def _spine(repo: Path) -> list:
    located = locate_fenced_block(_plan_text(repo))
    assert located.status is LocateStatus.LOCATED
    return yaml.safe_load(located.body)


def _edit_spine(repo: Path, fn) -> None:
    """Rewrite the plan's spine rows through `fn(rows)` (a hand edit the engine never makes)."""
    text = _plan_text(repo)
    located = locate_fenced_block(text)
    rows = yaml.safe_load(located.body)
    fn(rows)
    start, end = located.span
    (repo / PLAN_REL).write_text(
        text[:start] + yaml.safe_dump(rows, sort_keys=False) + text[end:], encoding="utf-8"
    )


def _call(repo: Path, **params) -> dict:
    return rl._handler({"run_id": RUN, **params}, repo)


def _unwiden(repo: Path, row: str = "W1", reason: str = "widened by mistake", **extra) -> dict:
    return _call(repo, unwiden=[{"row": row, "reason": reason}], **extra)


def _footprint(repo: Path) -> set:
    got = rl.run_footprint(repo, rl.run_dir(repo, RUN), SIZING_REL)
    assert got is not None
    return got[0]


def _widen(repo: Path, path: str = OUTSIDE) -> str:
    reply = _call(repo, add_paths=[path])
    assert reply["ok"] is True
    return reply["footprint_widened"][0]["row"]


def _record(repo: Path) -> Path:
    return rl.run_dir(repo, RUN) / in_run_widen.WIDEN_RECORD_NAME


def _refused_untouched(repo: Path, reply: dict, *needles: str) -> None:
    assert "error" in reply, reply
    for needle in needles:
        assert needle in reply["error"], reply["error"]


def test_unwiden_removes_the_row_its_records_and_the_footprint(repo) -> None:
    assert _widen(repo) == "W1"
    assert OUTSIDE in _footprint(repo)
    reply = _unwiden(repo)
    assert reply["ok"] is True and "unwidened" in reply["applied"]
    assert reply["unwidened"] == [{"row": "W1", "paths": [OUTSIDE], "still_covered": []}]
    assert [r["id"] for r in _spine(repo)] == ["C1"]
    assert in_run_widen.unwidened_rows(rl.run_dir(repo, RUN)) == {"W1"}
    assert in_run_widen.widened_paths(rl.run_dir(repo, RUN)) == []
    assert OUTSIDE not in _footprint(repo)
    lines = _record(repo).read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[0])["path"] == OUTSIDE and json.loads(lines[-1]) == {"unwiden": "W1"}


def test_unwiden_stops_a_manifest_frozen_widen_row_counting(repo) -> None:
    _widen(repo)
    manifest = rl.run_dir(repo, RUN) / "manifest.json"
    doc = json.loads(manifest.read_text(encoding="utf-8"))
    doc["rows"].append({"id": "W1", "writes": [OUTSIDE], "writes_under": []})
    manifest.write_text(json.dumps(doc), encoding="utf-8")
    frozen = manifest.read_text(encoding="utf-8")
    assert OUTSIDE in _footprint(repo)
    assert _unwiden(repo)["ok"] is True
    assert OUTSIDE not in _footprint(repo)
    assert manifest.read_text(encoding="utf-8") == frozen


def test_unwiden_tombstones_a_predecessor_run_holding_the_row(repo) -> None:
    _widen(repo)
    rl.start(repo, PRED)
    pred_dir = rl.run_dir(repo, PRED)
    run = rl.read_run(rl.run_dir(repo, RUN))
    rl._write_run(rl.run_dir(repo, RUN), {**run, rl.RESUMED_FROM_FIELD: PRED})
    in_run_widen.record_widen(pred_dir, "W1", OUTSIDE)
    assert _unwiden(repo)["ok"] is True
    assert in_run_widen.unwidened_rows(pred_dir) == {"W1"}
    assert in_run_widen.widened_paths(pred_dir) == []


def test_unwiden_tombstones_a_predecessor_manifest_row_with_no_record(repo) -> None:
    _widen(repo)
    rl.start(repo, PRED)
    pred_dir = rl.run_dir(repo, PRED)
    run = rl.read_run(rl.run_dir(repo, RUN))
    rl._write_run(rl.run_dir(repo, RUN), {**run, rl.RESUMED_FROM_FIELD: PRED})
    (pred_dir / "manifest.json").write_text(
        json.dumps({"doc_writes": [], "rows": [{"id": "W1", "writes": [OUTSIDE], "writes_under": []}]}),
        encoding="utf-8",
    )
    assert not (pred_dir / in_run_widen.WIDEN_RECORD_NAME).exists()
    assert _unwiden(repo)["ok"] is True
    assert in_run_widen.unwidened_rows(pred_dir) == {"W1"}


def test_a_spine_row_that_is_not_engine_written_is_refused_byte_identically(repo) -> None:
    before = _plan_text(repo)
    reply = _unwiden(repo, row="C1")
    _refused_untouched(repo, reply, "C1")
    assert _plan_text(repo) == before
    assert not _record(repo).exists()


def test_an_em_written_w_row_without_the_marker_is_refused(repo) -> None:
    _widen(repo)

    def hand_written(rows: list) -> None:
        row = next(r for r in rows if r["id"] == "W1")
        row["id"] = "W9"
        row["body"] = "Hand-written by the EM to cover a path.\n"

    _edit_spine(repo, hand_written)
    before = _plan_text(repo)
    _refused_untouched(repo, _unwiden(repo, row="W9"), "W9", "engine")
    assert _plan_text(repo) == before
    assert in_run_widen.unwidened_rows(rl.run_dir(repo, RUN)) == frozenset()


def test_a_marker_body_under_a_non_w_id_is_refused(repo) -> None:
    _widen(repo)
    _edit_spine(repo, lambda rows: next(r for r in rows if r["id"] == "W1").update(id="C9"))
    before = _plan_text(repo)
    _refused_untouched(repo, _unwiden(repo, row="C9"), "C9")
    assert _plan_text(repo) == before


def test_an_engine_row_that_is_not_open_is_refused(repo) -> None:
    _widen(repo)
    _edit_spine(repo, lambda rows: next(r for r in rows if r["id"] == "W1").update(disposition="closed"))
    before = _plan_text(repo)
    _refused_untouched(repo, _unwiden(repo), "W1", "open")
    assert _plan_text(repo) == before
    assert in_run_widen.unwidened_rows(rl.run_dir(repo, RUN)) == frozenset()


@pytest.mark.parametrize("entry", [{"row": "W1"}, {"row": "W1", "reason": "  "}, {"reason": "r"}, {"row": 1, "reason": "r"}])
def test_an_entry_without_a_row_and_a_reason_is_refused(repo, entry) -> None:
    _widen(repo)
    before = _plan_text(repo)
    _refused_untouched(repo, _call(repo, unwiden=[entry]))
    assert _plan_text(repo) == before
    assert in_run_widen.unwidened_rows(rl.run_dir(repo, RUN)) == frozenset()


def test_a_depended_on_w_row_is_refused_before_any_tombstone(repo) -> None:
    _widen(repo)
    _edit_spine(
        repo,
        lambda rows: rows[0].update(
            depends_on=[{"chunk": "W1", "gate_kind": "output-consumption-runtime", "note": "needs the widen"}]
        ),
    )
    before = _plan_text(repo)
    _refused_untouched(repo, _unwiden(repo), "C1", "W1")
    assert _plan_text(repo) == before
    assert in_run_widen.unwidened_rows(rl.run_dir(repo, RUN)) == frozenset()
    assert OUTSIDE in _footprint(repo)


def test_unwiden_beside_add_paths_is_refused_and_writes_nothing(repo) -> None:
    _widen(repo)
    before = _plan_text(repo)
    _refused_untouched(repo, _unwiden(repo, add_paths=[OTHER]))
    assert _plan_text(repo) == before
    assert in_run_widen.unwidened_rows(rl.run_dir(repo, RUN)) == frozenset()


@pytest.mark.parametrize("other", [{"verbatim": "also fix pkg/other.py"}, {"retract_row": {"row_id": "R1", "reason": "r"}}])
def test_unwiden_beside_another_input_is_refused(repo, other) -> None:
    _widen(repo)
    before = _plan_text(repo)
    _refused_untouched(repo, _unwiden(repo, **other))
    assert _plan_text(repo) == before


def test_note_with_unwiden_still_unwidens_the_named_run_past_an_executing_successor(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import pipeline_run

    _widen(repo)
    monkeypatch.setattr(pipeline_run, "executing_run", lambda root, sizing_rel: "pipeline-research-x")
    reply = _unwiden(repo, note="withdrawing the widen")
    assert reply["ok"] is True and reply["run_id"] == RUN and "executing_run" not in reply
    assert [r["id"] for r in _spine(repo)] == ["C1"]
    assert rl.read_notes(rl.run_dir(repo, RUN)) == ["withdrawing the widen"]


def test_a_note_alone_on_a_warp_run_is_kept_on_that_run_and_leaves_the_widen_row(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import pipeline_run

    _widen(repo)
    monkeypatch.setattr(pipeline_run, "executing_run", lambda root, sizing_rel: "pipeline-research-x")
    reply = _call(repo, note="a plain note")
    assert reply["ok"] is True and reply["run_id"] == RUN and "executing_run" not in reply, reply
    assert rl.read_notes(rl.run_dir(repo, RUN)) == ["a plain note"]
    assert [r["id"] for r in _spine(repo)] == ["C1", "W1"]


def test_a_path_another_row_declares_is_reported_in_still_covered(repo) -> None:
    _widen(repo)
    _edit_spine(repo, lambda rows: next(r for r in rows if r["id"] == "W1").update(writes=[OUTSIDE, INSIDE]))
    reply = _unwiden(repo)
    assert reply["ok"] is True
    (entry,) = reply["unwidened"]
    assert entry["paths"] == [OUTSIDE, INSIDE] and entry["still_covered"] == [INSIDE]
    assert OUTSIDE not in _footprint(repo) and INSIDE in _footprint(repo)


def test_add_paths_after_unwiden_mints_a_new_id_and_covers_again(repo) -> None:
    assert _widen(repo) == "W1"
    assert _unwiden(repo)["ok"] is True
    assert _widen(repo) == "W2"
    assert OUTSIDE in _footprint(repo)
    assert in_run_widen.unwidened_rows(rl.run_dir(repo, RUN)) == {"W1"}
    assert in_run_widen.widened_paths(rl.run_dir(repo, RUN)) == [OUTSIDE]


def test_a_repeat_call_after_removal_refuses_and_adds_no_second_tombstone(repo) -> None:
    _widen(repo)
    assert _unwiden(repo)["ok"] is True
    first = _record(repo).read_text(encoding="utf-8")
    _refused_untouched(repo, _unwiden(repo), "W1")
    assert _record(repo).read_text(encoding="utf-8") == first


def test_a_tombstone_left_by_an_interrupted_call_is_finished_by_the_repeat(repo) -> None:
    _widen(repo)
    in_run_widen.record_unwiden(rl.run_dir(repo, RUN), "W1")
    assert [r["id"] for r in _spine(repo)] == ["C1", "W1"]
    assert _unwiden(repo)["ok"] is True
    assert [r["id"] for r in _spine(repo)] == ["C1"]


def test_unwiden_on_a_run_with_no_plan_is_refused(tmp_path) -> None:
    bare = _make(tmp_path, plan=False)
    _refused_untouched(bare, _unwiden(bare), "plan")


def test_unwiden_on_a_run_with_no_bound_sizing_is_refused(tmp_path) -> None:
    unbound = _make(tmp_path, bind=False)
    _refused_untouched(unbound, _unwiden(unbound), "sizing")


def test_unwiden_on_a_held_run_is_refused(repo) -> None:
    reply = rl._handler({"run_id": "warp-2026-11-02-held-6fcf46-20261102T200256-cccccc", "unwiden": [{"row": "W1", "reason": "r"}]}, repo)
    assert "error" in reply
    assert [r["id"] for r in _spine(repo)] == ["C1"]
