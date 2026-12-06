"""A roadmap fire's run id resolves to the fan-out it committed through a run_id-keyed sibling_status read."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_fanout as mod
from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c
from coordinator_core.ops.dispatch_emit.sibling_status import sibling_status
from coordinator_core.ops.sizing_intake_contract import intake_record

pytestmark = pytest.mark.complete

FIRE = "ask-20261203T223630-bcd114"
PLAN = "docs/plans/2026-10-16-a.md"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    plan = tmp_path / PLAN
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        "---\nrun_id: fixture\n---\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: A1\n  title: T\n  disposition: open\n  writes:\n    - some/a.py\n```\n",
        encoding="utf-8",
        newline="\n",
    )
    return tmp_path


def _sizing(repo: Path) -> str:
    rec = intake_record(name="a", turn={"text": "do the thing", "turn": 1}, today="2026-10-16")
    rec["interaction_mode"] = "pm"
    rec["plan"] = PLAN
    rel = "state/sizings/2026-10-16-a.yaml"
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(rec, sort_keys=False), encoding="utf-8", newline="\n")
    return rel


def _fan(repo: Path, **extra) -> dict:
    return mod.fanout({"sizings": [{"sizing": _sizing(repo), "label": "a", "writes": ["pkg/a.py"]}], **extra}, repo)


def test_fire_run_id_read_finds_the_fanout_parent(repo) -> None:
    out = _fan(repo, **{mod.FIRE_RUN_ID_PARAM: FIRE})
    assert out["exit_code"] == 0, out
    reply = sibling_status({"run_id": FIRE}, repo)
    assert reply["exit_code"] == 0, reply
    assert reply["parent_id"] == out["parent_id"]
    assert [s["run_id"] for s in reply["siblings"]] == [r["run_id"] for r in out["runs"]]
    copy = json.loads((repo / c.run_parent_copy_rel(FIRE)).read_text(encoding="utf-8"))
    assert c.ParentRecord.from_json(copy).parent_id == out["parent_id"]


def test_without_a_fire_run_id_the_read_still_misses(repo) -> None:
    out = _fan(repo)
    assert out["exit_code"] == 0, out
    reply = sibling_status({"run_id": FIRE}, repo)
    assert reply["exit_code"] == 1
    assert "no parent record found" in reply["error"]
    assert not (repo / c.run_parent_copy_rel(FIRE)).exists()


def test_unsafe_fire_run_id_is_refused_and_writes_nothing(repo) -> None:
    before = {p for p in repo.rglob("*") if p.is_file()}
    out = _fan(repo, **{mod.FIRE_RUN_ID_PARAM: "../escape"})
    assert out["exit_code"] == 1 and mod.FIRE_RUN_ID_PARAM in out["error"]
    assert {p for p in repo.rglob("*") if p.is_file()} - before == {repo / "state/sizings/2026-10-16-a.yaml"}


def test_a_run_that_already_holds_a_parent_copy_keeps_it(repo) -> None:
    copy = repo / c.run_parent_copy_rel(FIRE)
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_text("{}\n", encoding="utf-8")
    out = _fan(repo, **{mod.FIRE_RUN_ID_PARAM: FIRE})
    assert out["exit_code"] == 0, out
    assert copy.read_text(encoding="utf-8") == "{}\n"
