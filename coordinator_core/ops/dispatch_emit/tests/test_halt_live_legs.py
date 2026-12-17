"""Unit tests for halt_live_legs: unreturned_legs journal probe and rederive_held_rows."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import halt_live_legs

RUN = "warp-2026-12-16-x-aaaaaa-20261216T100000-bbbbbb"
SID = "sess-1"


def _event(kind: str, agent: str) -> str:
    return json.dumps({"type": kind, "agentId": agent})


def _wf(tmp_path: Path, monkeypatch, events: list, metas: dict, naming: str) -> Path:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    wf = tmp_path / "projects" / "slug" / SID / "subagents" / "workflows" / "wf_1"
    wf.mkdir(parents=True)
    (wf / "journal.jsonl").write_text("\n".join(events) + "\n", encoding="utf-8")
    for agent, desc in metas.items():
        (wf / f"agent-{agent}.meta.json").write_text(json.dumps({"description": desc}), encoding="utf-8")
    (wf / f"agent-{naming}.jsonl").write_text(
        f"scratch/warp/{RUN}/terminal-commit-params.json", encoding="utf-8"
    )
    return wf


def test_started_with_result_is_not_live(tmp_path, monkeypatch):
    _wf(
        tmp_path, monkeypatch,
        [_event("started", "a1"), _event("result", "a1"), _event("started", "h1")],
        {"a1": "executor", "h1": "halt-commit"}, "h1",
    )
    assert halt_live_legs.unreturned_legs(tmp_path, RUN, SID) == []


def test_started_only_leg_is_live_and_sorted(tmp_path, monkeypatch):
    _wf(
        tmp_path, monkeypatch,
        [_event("started", "b2"), _event("started", "a1"), _event("started", "h1")],
        {"a1": "executor", "b2": "review", "h1": "commit"}, "h1",
    )
    assert halt_live_legs.unreturned_legs(tmp_path, RUN, SID) == ["a1", "b2"]


def test_only_halt_commit_unsettled_is_empty(tmp_path, monkeypatch):
    _wf(tmp_path, monkeypatch, [_event("started", "h1")], {"h1": "halt-commit"}, "h1")
    assert halt_live_legs.unreturned_legs(tmp_path, RUN, SID) == []


def test_unlocated_is_none(tmp_path, monkeypatch):
    _wf(tmp_path, monkeypatch, [_event("started", "h1")], {"h1": "halt-commit"}, "h1")
    assert halt_live_legs.unreturned_legs(tmp_path, RUN, None) is None
    assert halt_live_legs.unreturned_legs(tmp_path, RUN, "") is None
    assert halt_live_legs.unreturned_legs(tmp_path, RUN, "no-such-session") is None
    assert halt_live_legs.unreturned_legs(tmp_path, "warp-other-20261216T100000", SID) is None


def test_never_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert halt_live_legs.unreturned_legs(tmp_path, RUN, SID) is None


PLAN = """---
title: p
---

## Tasks

```yaml plan-tasks
- id: X1
  title: one
  disposition: open
  writes: [a.py]
- id: Y2
  title: two
  disposition: open
  writes: [b.py]
- id: Z3
  title: three
  disposition: coded
  writes: [c.py]
- id: W4
  title: four
  disposition: done
  writes: [d.py]
```
"""


def _plan(tmp_path: Path, text: str = PLAN) -> str:
    rel = "docs/plans/p.md"
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return rel


def test_open_rows_are_kept(tmp_path):
    rel = _plan(tmp_path)
    held = [{"id": "X1", "reason": "waits on Y2"}, {"id": "Y2", "reason": "gate"}]
    kept, resolved = halt_live_legs.rederive_held_rows(tmp_path, rel, held)
    assert kept == held and resolved == []


def test_closed_dispositions_are_resolved(tmp_path):
    rel = _plan(tmp_path)
    held = [{"id": "Z3", "reason": "r"}, {"id": "W4", "reason": "r"}, {"id": "X1", "reason": "r"}]
    kept, resolved = halt_live_legs.rederive_held_rows(tmp_path, rel, held)
    assert [h["id"] for h in kept] == ["X1"]
    assert resolved == ["Z3", "W4"]


def test_reason_naming_only_closed_rows_is_resolved(tmp_path):
    rel = _plan(tmp_path)
    held = [
        {"id": "X1", "reason": "depends on Z3 and W4"},
        {"id": "Y2", "reason": "depends on Z3 and X1"},
    ]
    kept, resolved = halt_live_legs.rederive_held_rows(tmp_path, rel, held)
    assert [h["id"] for h in kept] == ["Y2"]
    assert resolved == ["X1"]


def test_em_discharged_row_is_resolved(tmp_path):
    rel = _plan(tmp_path)
    (tmp_path / "docs/plans/p.evidence.yaml").write_text(
        "em_discharged:\n  X1:\n    commit: " + "a" * 40 + "\n    evidence: landed\n    writes_verified: true\n",
        encoding="utf-8",
    )
    held = [{"id": "X1", "reason": "r"}, {"id": "Y2", "reason": "r"}]
    kept, resolved = halt_live_legs.rederive_held_rows(tmp_path, rel, held)
    assert [h["id"] for h in kept] == ["Y2"]
    assert resolved == ["X1"]


def test_unreadable_plan_keeps_everything(tmp_path):
    held = [{"id": "X1", "reason": "r"}]
    assert halt_live_legs.rederive_held_rows(tmp_path, "docs/plans/missing.md", held) == (held, [])
    assert halt_live_legs.rederive_held_rows(tmp_path, None, held) == (held, [])
