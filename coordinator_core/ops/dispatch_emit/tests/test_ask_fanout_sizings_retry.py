"""dispatch.ask_fanout sizings arm: atomic publish, and a retry recognises its own backlinks."""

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


def _sizing(repo: Path, name: str, marker: str | None = None) -> str:
    rec = intake_record(name=name, turn={"text": "do the thing", "turn": 1}, today="2026-10-16")
    rec["interaction_mode"] = "pm"
    rec["plan"] = PLAN
    if marker:
        rec["em_analysis"]["ask_parent"] = marker
    rel = f"state/sizings/2026-10-16-{name}.yaml"
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(rec, sort_keys=False), encoding="utf-8", newline="\n")
    return rel


def _items(rels: list[str]) -> list[dict]:
    return [{"sizing": rel, "label": rel[-6:-5] + str(i), "writes": [f"pkg/{i}.py"]} for i, rel in enumerate(rels)]


def _snapshot(repo: Path) -> dict[str, bytes]:
    return {p.relative_to(repo).as_posix(): p.read_bytes() for p in repo.rglob("*") if p.is_file()}


def _parents(repo: Path) -> list[Path]:
    return sorted((repo / "scratch" / "warp").glob("*/parent.json")) if (repo / "scratch" / "warp").is_dir() else []


def _abort_after(polls: int):
    count = {"n": 0}

    def abort() -> bool:
        count["n"] += 1
        return count["n"] > polls

    return abort


@pytest.mark.parametrize("polls", [0, 1, 2, 3])
def test_abort_after_staging_leaves_sizings_identical_and_no_parent_then_retry_lands_one(repo, polls) -> None:
    rels = [_sizing(repo, "a"), _sizing(repo, "b")]
    before = _snapshot(repo)
    out = mod.fanout({"sizings": _items(rels)}, repo, abort=_abort_after(polls))
    assert out["applied"] is False and mod.FANOUT_ABORTED in out["error"]
    assert _snapshot(repo) == before
    assert _parents(repo) == []
    retry = mod.fanout({"sizings": _items(rels)}, repo)
    assert retry["exit_code"] == 0 and retry["applied"] is True, retry
    assert len(_parents(repo)) == 1
    assert "replayed" not in retry


def test_failure_in_the_fire_run_link_restores_every_sizing(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    rels = [_sizing(repo, "a"), _sizing(repo, "b")]
    before = _snapshot(repo)

    def boom(*_a, **_k):
        raise OSError("link failed")

    monkeypatch.setattr(mod.claimed_write, "create_exclusive", boom)
    with pytest.raises(OSError):
        mod.fanout({"sizings": _items(rels), mod.FIRE_RUN_ID_PARAM: "ask-20261204T000000-aaaaaa"}, repo)
    monkeypatch.undo()
    assert _snapshot(repo) == before


def test_retry_after_a_published_parent_replays_without_a_second_record(repo) -> None:
    rels = [_sizing(repo, "a"), _sizing(repo, "b")]
    first = mod.fanout({"sizings": _items(rels)}, repo)
    again = mod.fanout({"sizings": _items(rels)}, repo)
    assert again["exit_code"] == 0 and again["applied"] is True, again
    assert again["replayed"] is True
    assert again["parent_id"] == first["parent_id"]
    assert [r["run_id"] for r in again["runs"]] == [r["run_id"] for r in first["runs"]]
    assert len(_parents(repo)) == 1


def test_replay_releases_only_runs_not_started(repo) -> None:
    rels = [_sizing(repo, "a"), _sizing(repo, "b")]
    first = mod.fanout({"sizings": _items(rels)}, repo)
    started = first["runs"][0]["run_id"]
    status = repo / c.status_rel(started)
    status.parent.mkdir(parents=True, exist_ok=True)
    status.write_text(json.dumps({"status": c.STATUS_RUNNING}), encoding="utf-8")
    again = mod.fanout({"sizings": _items(rels)}, repo)
    assert started not in [r["run_id"] for r in again["ready"]]
    assert [r["run_id"] for r in again["ready"]] == [first["runs"][1]["run_id"]]


def test_orphan_stamps_with_no_parent_record_land_under_the_same_parent(repo) -> None:
    pid = "ask-parent-20261204T005228-680573"
    rels = [_sizing(repo, "a", f"{pid} ask-20261204T005228-000001"), _sizing(repo, "b", f"{pid} ask-20261204T005228-000002")]
    out = mod.fanout({"sizings": _items(rels)}, repo)
    assert out["exit_code"] == 0 and out["applied"] is True, out
    assert out["parent_id"] == pid
    assert [r["run_id"] for r in out["runs"]] == ["ask-20261204T005228-000001", "ask-20261204T005228-000002"]
    assert [p.parent.name for p in _parents(repo)] == [pid]
    assert sibling_status({"parent_id": pid}, repo)["exit_code"] == 0


def test_publish_interrupted_between_parent_and_stamps_stamps_the_unmarked(repo) -> None:
    rels = [_sizing(repo, "a"), _sizing(repo, "b")]
    first = mod.fanout({"sizings": _items(rels)}, repo)
    doc = yaml.safe_load((repo / rels[1]).read_text(encoding="utf-8"))
    del doc["em_analysis"]["ask_parent"]
    (repo / rels[1]).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8", newline="\n")
    again = mod.fanout({"sizings": _items(rels)}, repo)
    assert again["exit_code"] == 0 and again["replayed"] is True, again
    stamped = yaml.safe_load((repo / rels[1]).read_text(encoding="utf-8"))["em_analysis"]["ask_parent"]
    assert stamped == c.ask_parent_marker(first["parent_id"], first["runs"][1]["run_id"])
    assert len(_parents(repo)) == 1


def test_mixed_parent_ids_still_refuse_naming_already_carries(repo) -> None:
    rels = [_sizing(repo, "a", "ask-parent-one ask-1"), _sizing(repo, "b", "ask-parent-two ask-2")]
    before = _snapshot(repo)
    out = mod.fanout({"sizings": _items(rels)}, repo)
    assert out["applied"] is False
    assert "already carries ask_parent" in out["error"]
    assert _snapshot(repo) == before


def test_marker_naming_a_run_the_record_assigns_elsewhere_refuses(repo) -> None:
    rels = [_sizing(repo, "a"), _sizing(repo, "b")]
    first = mod.fanout({"sizings": _items(rels)}, repo)
    doc = yaml.safe_load((repo / rels[0]).read_text(encoding="utf-8"))
    doc["em_analysis"]["ask_parent"] = c.ask_parent_marker(first["parent_id"], "ask-other-run")
    (repo / rels[0]).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8", newline="\n")
    out = mod.fanout({"sizings": _items(rels)}, repo)
    assert out["applied"] is False and "already carries ask_parent" in out["error"]


def test_submission_differing_from_the_recorded_sizings_refuses(repo) -> None:
    rels = [_sizing(repo, "a"), _sizing(repo, "b")]
    mod.fanout({"sizings": _items(rels)}, repo)
    out = mod.fanout({"sizings": _items(rels[:1])}, repo)
    assert out["applied"] is False and "already carries ask_parent" in out["error"]
