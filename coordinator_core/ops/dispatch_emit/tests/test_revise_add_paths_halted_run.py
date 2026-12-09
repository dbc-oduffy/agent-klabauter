"""workflow.revise on a halted sizing-bound run consumes add_paths (engine-written W<n> row, footprint_widened in
the reply and in applied), alone or beside a note, and lists any add_paths it cannot consume in refused."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT as DIR
from coordinator_core.ops.dispatch_emit.pipeline_run import REVISIONS_MARKER as MARKER

RUN = "warp-2026-11-02-x-6fcf46-20261102T200256-bf0de2"
SIZING_REL = "state/sizings/s.yaml"
PLAN_REL = "docs/plans/2026-11-02-p.md"
INSIDE = "pkg/inside.py"
OUTSIDE = "pkg/outside.py"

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


def _make(tmp_path: Path, *, plan: bool) -> Path:
    (tmp_path / ".git").mkdir()
    for rel in (INSIDE, OUTSIDE):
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
    rl.bind(tmp_path, RUN, SIZING_REL)
    dir_ = rl.run_dir(tmp_path, RUN)
    manifest = {"doc_writes": [], "rows": [{"id": "C1", "writes": [INSIDE], "writes_under": []}]}
    (dir_ / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    halted_run.write_halt_marker(dir_, halted="commit", sizing_rel=SIZING_REL)
    return tmp_path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _make(tmp_path, plan=True)


@pytest.fixture
def bare_repo(tmp_path: Path) -> Path:
    return _make(tmp_path, plan=False)


def _spine(repo: Path) -> list:
    located = locate_fenced_block((repo / PLAN_REL).read_text(encoding="utf-8"))
    assert located.status is LocateStatus.LOCATED
    return yaml.safe_load(located.body)


def _call(repo: Path, **params) -> dict:
    return rl._handler({"run_id": RUN, **params}, repo)


def test_halted_marker_is_set(repo: Path) -> None:
    assert halted_run.revised_halt(rl.run_dir(repo, RUN)) is None
    assert halted_run._read(rl.run_dir(repo, RUN))["status"] == halted_run.STATUS_HALTED


def test_add_paths_alone_widens_the_plan_and_replies_footprint_widened(repo: Path) -> None:
    reply = _call(repo, add_paths=[OUTSIDE])
    assert reply["ok"] is True, reply
    (row,) = [r for r in _spine(repo) if r["id"] != "C1"]
    assert row["id"].startswith("W") and row["writes"] == [OUTSIDE]
    assert reply["footprint_widened"] == [{"row": row["id"], "paths": [OUTSIDE]}]
    assert "footprint_widened" in reply["applied"]
    assert reply["refused"] == []


def test_add_paths_with_note_lists_both_in_applied(repo: Path) -> None:
    reply = _call(repo, add_paths=[OUTSIDE], note="cover the sibling file too")
    assert reply["ok"] is True, reply
    (row,) = [r for r in _spine(repo) if r["id"] != "C1"]
    assert reply["footprint_widened"] == [{"row": row["id"], "paths": [OUTSIDE]}]
    assert "footprint_widened" in reply["applied"] and "note" in reply["applied"]
    assert reply["refused"] == []


def test_a_covered_add_path_adds_no_row_and_is_listed_refused(repo: Path) -> None:
    reply = _call(repo, add_paths=[INSIDE], note="n")
    assert reply["ok"] is True
    assert [r["id"] for r in _spine(repo)] == ["C1"]
    assert "footprint_widened" not in reply
    (entry,) = [r for r in reply["refused"] if r.get("input") == "add_paths"]
    assert entry["paths"] == [INSIDE]


def test_a_covered_add_path_alone_is_not_silently_dropped(repo: Path) -> None:
    reply = _call(repo, add_paths=[INSIDE])
    assert reply["ok"] is False
    (entry,) = [r for r in reply["refused"] if r.get("input") == "add_paths"]
    assert entry["paths"] == [INSIDE] and "already covered" in entry["reason"]


def test_no_plan_add_paths_beside_a_note_is_never_silent(bare_repo: Path) -> None:
    reply = _call(bare_repo, add_paths=[OUTSIDE], note="n")
    named = [reply.get("error", ""), reply.get("refused", []), reply.get("footprint_widened", [])]
    assert any(OUTSIDE in json.dumps(part) for part in named), reply


def _resume_ledger_run(repo: Path) -> None:
    dir_ = rl.run_dir(repo, RUN)
    halted_run._write(dir_, {**halted_run._read(dir_), "status": halted_run.STATUS_RESUMED})


@pytest.mark.parametrize("live", [True, False])
def test_resumed_ledger_run_add_paths_alone_widens_and_replies(repo: Path, monkeypatch, live: bool) -> None:
    _resume_ledger_run(repo)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: live)
    reply = _call(repo, add_paths=[OUTSIDE])
    assert reply["ok"] is True, reply
    (row,) = [r for r in _spine(repo) if r["id"] != "C1"]
    assert row["writes"] == [OUTSIDE]
    assert reply["footprint_widened"] == [{"row": row["id"], "paths": [OUTSIDE]}]
    assert "footprint_widened" in reply["applied"] and reply["refused"] == []


@pytest.mark.parametrize("live", [True, False])
def test_resumed_ledger_run_add_path_a_plan_row_covers_is_refused_with_a_reason(
    repo: Path, monkeypatch, live: bool,
) -> None:
    _resume_ledger_run(repo)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: live)
    first = _call(repo, add_paths=[OUTSIDE])
    assert first["ok"] is True, first
    again = _call(repo, add_paths=[OUTSIDE])
    assert again["ok"] is False and "footprint_widened" not in again
    (entry,) = [r for r in again["refused"] if r.get("input") == "add_paths"]
    assert entry["paths"] == [OUTSIDE] and "already covered" in entry["reason"]
    assert OUTSIDE in again["error"]
    with_note = _call(repo, add_paths=[OUTSIDE], note="n")
    assert with_note["ok"] is True and with_note["applied"] == ["note"]
    assert [r["paths"] for r in with_note["refused"] if r.get("input") == "add_paths"] == [[OUTSIDE]]
    assert [r["id"] for r in _spine(repo)].count(first["footprint_widened"][0]["row"]) == 1


PIPE = "pipeline-research-20261024T000000-abc123"


def _halted_pipeline(repo: Path) -> None:
    base = repo / DIR
    base.mkdir(parents=True, exist_ok=True)
    (base / f"{PIPE}.workflow.mjs").write_text(
        f'// {MARKER}\nconst params = {{"sizing": {json.dumps(SIZING_REL)}}};\n', encoding="utf-8",
    )
    (base / f"{PIPE}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    (base / PIPE).mkdir(parents=True, exist_ok=True)
    (base / PIPE / "halted.md").write_text("halted", encoding="utf-8")


def test_halted_pipeline_run_add_paths_alone_widens_and_replies(repo: Path) -> None:
    _halted_pipeline(repo)
    reply = rl._handler({"run_id": PIPE, "add_paths": [OUTSIDE]}, repo)
    assert reply["ok"] is True, reply
    (row,) = [r for r in _spine(repo) if r["id"] != "C1"]
    assert row["writes"] == [OUTSIDE]
    assert reply["footprint_widened"] == [{"row": row["id"], "paths": [OUTSIDE]}]
    assert "footprint_widened" in reply["applied"] and reply["refused"] == []


def test_halted_pipeline_run_add_paths_with_note_lists_both(repo: Path) -> None:
    _halted_pipeline(repo)
    reply = rl._handler({"run_id": PIPE, "add_paths": [OUTSIDE], "note": "also this"}, repo)
    assert reply["ok"] is True and reply["pipeline_kept_for_refire"] is True
    assert "footprint_widened" in reply["applied"] and len(reply["applied"]) == 2
    assert reply["footprint_widened"][0]["paths"] == [OUTSIDE]
    assert reply["refused"] == []


def test_halted_pipeline_run_covered_add_path_is_refused_with_a_reason(repo: Path) -> None:
    _halted_pipeline(repo)
    reply = rl._handler({"run_id": PIPE, "add_paths": [INSIDE], "note": "n"}, repo)
    assert reply["ok"] is True and "footprint_widened" not in reply
    (entry,) = reply["refused"]
    assert entry["input"] == "add_paths" and entry["paths"] == [INSIDE] and "already covered" in entry["reason"]


def _resume_marker(repo: Path) -> None:
    dir_ = rl.run_dir(repo, PIPE)
    dir_.mkdir(parents=True, exist_ok=True)
    halted_run.write_halt_marker(dir_, halted="commit", sizing_rel=SIZING_REL)
    halted_run._write(dir_, {**halted_run._read(dir_), "status": halted_run.STATUS_RESUMED})


def test_resumed_pipeline_run_with_a_live_fire_is_not_kept_for_refire(repo: Path, monkeypatch) -> None:
    _halted_pipeline(repo)
    _resume_marker(repo)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: True)
    reply = rl._handler({"run_id": PIPE, "note": "while the resume drives"}, repo)
    assert reply["ok"] is True, reply
    assert "pipeline_kept_for_refire" not in reply


def test_resumed_pipeline_run_with_no_live_fire_is_kept_for_refire(repo: Path, monkeypatch) -> None:
    _halted_pipeline(repo)
    _resume_marker(repo)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: False)
    reply = rl._handler({"run_id": PIPE, "note": "no driver"}, repo)
    assert reply["ok"] is True, reply
    assert reply["pipeline_kept_for_refire"] is True
