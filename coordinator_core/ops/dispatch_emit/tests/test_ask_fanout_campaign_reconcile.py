"""dispatch.ask_fanout sizings arm: reconcile or supersede an orphaned campaign (the Example-Game-Repo shape)."""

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

PLAN = "docs/plans/2026-10-16-a.md"
PID = "ask-parent-20261204T005228-680573"
NAMES = ["adastock-07", "adastock-08", "wrap-04", "maker-05", "ada-06"]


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


@pytest.fixture
def orphan(repo: Path) -> list[str]:
    rels = []
    for i, name in enumerate(NAMES):
        rec = intake_record(name=name, turn={"text": "do the thing", "turn": 1}, today="2026-10-16")
        rec["interaction_mode"] = "pm"
        rec["plan"] = PLAN
        rec["em_analysis"]["ask_parent"] = c.ask_parent_marker(PID, f"ask-20261204T005228-00000{i}")
        rel = f"state/sizings/2026-10-16-{name}.yaml"
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(yaml.safe_dump(rec, sort_keys=False), encoding="utf-8", newline="\n")
        rels.append(rel)
    return rels


def _items(rels: list[str], **extra) -> dict:
    return {
        "sizings": [{"sizing": r, "label": f"s{i}", "writes": [f"pkg/{i}.py"]} for i, r in enumerate(rels)],
        **extra,
    }


def _snapshot(repo: Path) -> dict[str, bytes]:
    return {p.relative_to(repo).as_posix(): p.read_bytes() for p in repo.rglob("*") if p.is_file()}


def _record_files(repo: Path) -> list[Path]:
    return sorted((repo / "scratch" / "warp").glob("*/parent.json")) if (repo / "scratch" / "warp").is_dir() else []


def _reconcile(mode: str = "reconcile", **extra) -> dict:
    return {"reconcile": {"parent_id": PID, "mode": mode}, **extra}


def test_reconcile_dry_run_writes_nothing_and_names_one_parent_record(repo, orphan) -> None:
    before = _snapshot(repo)
    out = mod.fanout(_items(orphan, **_reconcile(dry_run=True)), repo)
    assert out["exit_code"] == 0 and out["applied"] is False, out
    assert out["would_write"] == [c.parent_record_rel(PID)]
    assert out["fire"] == [] and out["ready"] == []
    assert _snapshot(repo) == before


def test_reconcile_writes_the_record_releases_nothing_and_is_idempotent(repo, orphan) -> None:
    out = mod.fanout(_items(orphan, **_reconcile()), repo)
    assert out["exit_code"] == 0 and out["applied"] is True, out
    assert out["parent_id"] == PID and out["fire"] == [] and out["ready"] == []
    assert [p.parent.name for p in _record_files(repo)] == [PID]
    assert sibling_status({"parent_id": PID}, repo)["exit_code"] == 0
    after_first = _snapshot(repo)
    second = mod.fanout(_items(orphan, **_reconcile()), repo)
    assert second == out
    assert _snapshot(repo) == after_first
    assert sorted(p.parent.name for p in (repo / "scratch" / "warp").glob("*/*")) == [PID]


def test_default_call_over_the_orphan_lands_it_and_reconcile_after_is_a_no_op(repo, orphan) -> None:
    out = mod.fanout(_items(orphan), repo)
    assert out["applied"] is True and out["parent_id"] == PID
    assert len(_record_files(repo)) == 1
    again = mod.fanout(_items(orphan, **_reconcile()), repo)
    assert again["fire"] == [] and again["parent_id"] == PID
    assert len(_record_files(repo)) == 1


def test_reconcile_names_a_parent_the_markers_do_not_carry_and_refuses(repo, orphan) -> None:
    before = _snapshot(repo)
    out = mod.fanout(_items(orphan, reconcile={"parent_id": "ask-parent-other", "mode": "reconcile"}), repo)
    assert out["applied"] is False and "already carries ask_parent" in out["error"]
    assert _snapshot(repo) == before


def test_reconcile_with_no_markers_refuses(repo, orphan) -> None:
    for rel in orphan:
        doc = yaml.safe_load((repo / rel).read_text(encoding="utf-8"))
        doc["em_analysis"].pop("ask_parent")
        (repo / rel).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8", newline="\n")
    out = mod.fanout(_items(orphan, **_reconcile()), repo)
    assert out["applied"] is False and PID in out["error"]


def test_bad_reconcile_param_refuses(repo, orphan) -> None:
    assert mod.fanout(_items(orphan, reconcile={"parent_id": PID, "mode": "nope"}), repo)["applied"] is False
    assert mod.fanout(_items(orphan, reconcile={"parent_id": "../x", "mode": "reconcile"}), repo)["applied"] is False
    assert mod.fanout(_items(orphan, reconcile="reconcile"), repo)["applied"] is False


def test_supersede_over_an_orphan_strips_markers_then_a_fresh_fanout_lands_a_new_parent(repo, orphan) -> None:
    out = mod.fanout(_items(orphan, **_reconcile("supersede")), repo)
    assert out["exit_code"] == 0 and out["superseded"] == PID and out["fire"] == [], out
    for rel in orphan:
        doc = yaml.safe_load((repo / rel).read_text(encoding="utf-8"))
        assert "ask_parent" not in doc["em_analysis"]
    fresh = mod.fanout(_items(orphan), repo)
    assert fresh["applied"] is True and fresh["parent_id"] != PID
    assert [p.parent.name for p in _record_files(repo)] == [fresh["parent_id"]]


def test_supersede_removes_the_existing_record_and_a_second_supersede_is_a_no_op(repo, orphan) -> None:
    mod.fanout(_items(orphan, **_reconcile()), repo)
    assert len(_record_files(repo)) == 1
    out = mod.fanout(_items(orphan, **_reconcile("supersede")), repo)
    assert out["superseded"] == PID and _record_files(repo) == []
    again = mod.fanout(_items(orphan, **_reconcile("supersede")), repo)
    assert again["superseded"] == PID and again["stripped"] == []


def test_supersede_refuses_when_a_run_has_started_and_names_it(repo, orphan) -> None:
    mod.fanout(_items(orphan, **_reconcile()), repo)
    record = json.loads((repo / c.parent_record_rel(PID)).read_text(encoding="utf-8"))
    started = record["runs"][0]["run_id"]
    status = repo / c.status_rel(started)
    status.parent.mkdir(parents=True, exist_ok=True)
    status.write_text(json.dumps({"status": c.STATUS_RUNNING}), encoding="utf-8")
    before = _snapshot(repo)
    out = mod.fanout(_items(orphan, **_reconcile("supersede")), repo)
    assert out["applied"] is False and started in out["error"]
    assert _snapshot(repo) == before


def test_supersede_failure_restores_the_record_and_the_markers(repo, orphan) -> None:
    mod.fanout(_items(orphan, **_reconcile()), repo)
    before = _snapshot(repo)
    calls = {"n": 0}

    def abort() -> bool:
        calls["n"] += 1
        return calls["n"] > 3

    out = mod.fanout(_items(orphan, **_reconcile("supersede")), repo, abort=abort)
    assert out["applied"] is False and mod.FANOUT_ABORTED in out["error"]
    assert _snapshot(repo) == before
