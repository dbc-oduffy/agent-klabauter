"""The never-launched sweep closes an ask a live or landed run with overlapping writes supersedes, and refires the rest."""

from __future__ import annotations

import json
import os
import time

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ask_spool.tests.test_minted_never_launched import NOW, Fire, _ask, _marker
from coordinator_core.group_em import gem_home
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

SIZING = "state/sizings/2026-12/2026-12-11-dup.yaml"
LIVE = "warp-2026-12-11-eyelash-20261211T194907-e7c139"
LANDED = "warp-2026-12-11-eyelash-20261211T180000-aaaaaa"
PLAN = """---
title: t
---

## Tasks

```yaml plan-tasks
- id: C1
  title: t
  writes:
    - src/eyelash/shader.py
```
"""


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(gem_home, "gem_holder", lambda: {"session_id": "gem-sess", "live": True})


def _candidate(root, n=1, *, plan=True):
    """A minted ask with no manifest.json whose sizing's plan spine writes src/eyelash/shader.py."""
    run_id = _ask(root, n, age=1000, sizing=SIZING)
    assert not (root / RECORD_DIR_ROOT / run_id / "manifest.json").exists()
    sizing = root / SIZING
    sizing.parent.mkdir(parents=True, exist_ok=True)
    sizing.write_text("plan: docs/plans/p.md\n" if plan else "title: none\n", encoding="utf-8")
    (root / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "plans" / "p.md").write_text(PLAN, encoding="utf-8")
    return run_id


def _run_dir(root, name, writes, stage=None, started="2099-01-01T00:00:00Z"):
    rd = root / RECORD_DIR_ROOT / name
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "manifest.json").write_text(json.dumps({"review_declared_paths": writes}), encoding="utf-8")
    if stage:
        (rd / "run-stage.json").write_text(json.dumps({"stage": stage, "started_at": started}), encoding="utf-8")
    os.utime(rd, (NOW, NOW))


def _tokens(monkeypatch, *records):
    recs = [{"minted_at": time.time(), **r} for r in records]
    monkeypatch.setattr(run_token, "live_records", lambda root: iter(list(recs)))


def _superseded_by(root, run_id):
    path = root / RECORD_DIR_ROOT / run_id / "never-launched.json"
    return json.loads(path.read_text(encoding="utf-8")).get("superseded_by") if path.exists() else None


def _sweep(root):
    fire = Fire()
    return drain.run(str(root), now=NOW, fire=fire), fire


def test_a_live_run_with_overlapping_writes_supersedes_the_candidate(tmp_path, monkeypatch):
    run_id = _candidate(tmp_path)
    _run_dir(tmp_path, LIVE, ["src/eyelash"])
    _tokens(monkeypatch, {"run_id": LIVE})
    result, fire = _sweep(tmp_path)
    assert fire.calls == [] and result["refired"] == 0 and result["closed"] == 1
    assert _superseded_by(tmp_path, run_id) == LIVE
    assert _marker(tmp_path, run_id)["halted"] == drain.MINTED_NEVER_LAUNCHED


def test_a_landed_run_started_after_the_candidate_supersedes_it(tmp_path, monkeypatch):
    run_id = _candidate(tmp_path)
    _run_dir(tmp_path, LANDED, ["src/eyelash/shader.py"], stage="landed")
    _tokens(monkeypatch)
    result, fire = _sweep(tmp_path)
    assert fire.calls == [] and result["closed"] == 1
    assert _superseded_by(tmp_path, run_id) == LANDED


def test_a_landed_run_started_before_the_candidate_does_not_supersede_it(tmp_path, monkeypatch):
    run_id = _candidate(tmp_path)
    _run_dir(tmp_path, LANDED, ["src/eyelash/shader.py"], stage="landed", started="2000-01-01T00:00:00Z")
    _tokens(monkeypatch)
    result, fire = _sweep(tmp_path)
    assert fire.calls == [run_id] and result["refired"] == 1 and result["closed"] == 0
    assert _superseded_by(tmp_path, run_id) is None


def test_continued_by_supersedes_without_any_overlap(tmp_path, monkeypatch):
    run_id = _candidate(tmp_path)
    (tmp_path / RECORD_DIR_ROOT / run_id / "run.json").write_text(
        json.dumps({"sizing_rel": SIZING, "continued_by": LIVE}), encoding="utf-8"
    )
    _tokens(monkeypatch)
    result, fire = _sweep(tmp_path)
    assert fire.calls == [] and result["closed"] == 1
    assert _superseded_by(tmp_path, run_id) == LIVE


def test_a_live_run_with_disjoint_writes_leaves_the_candidate_refired(tmp_path, monkeypatch):
    run_id = _candidate(tmp_path)
    _run_dir(tmp_path, LIVE, ["docs/other.md"])
    _tokens(monkeypatch, {"run_id": LIVE})
    result, fire = _sweep(tmp_path)
    assert fire.calls == [run_id] and result["refired"] == 1 and result["closed"] == 0
    assert _superseded_by(tmp_path, run_id) is None


def test_a_candidate_with_no_writes_matches_a_live_run_by_ask_hash(tmp_path, monkeypatch):
    run_id = _candidate(tmp_path, plan=False)
    _run_dir(tmp_path, LIVE, ["src/eyelash"])
    old = {"run_id": run_id, "ask_sha256": "h1", "minted_at": NOW - 5000}
    _tokens(monkeypatch, old, {"run_id": LIVE, "ask_sha256": "h1"})
    result, fire = _sweep(tmp_path)
    assert fire.calls == [] and result["closed"] == 1
    assert _superseded_by(tmp_path, run_id) == LIVE


def test_a_candidate_with_no_writes_and_a_different_hash_is_refired(tmp_path, monkeypatch):
    run_id = _candidate(tmp_path, plan=False)
    _run_dir(tmp_path, LIVE, ["src/eyelash"])
    old = {"run_id": run_id, "ask_sha256": "h1", "minted_at": NOW - 5000}
    _tokens(monkeypatch, old, {"run_id": LIVE, "ask_sha256": "h2"})
    result, fire = _sweep(tmp_path)
    assert fire.calls == [run_id] and result["closed"] == 0
