"""release_view never frees a held build slice whose ask rules out builds; the drain path never fires it."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c
from coordinator_core.ops.dispatch_emit import fire_next_sibling, run_close
from coordinator_core.warp_fire import fire_command

SHA = "a" * 40
PARENT = "ask-parent-20261213T000000-abcdef"
WITNESS = "Critique the goal-net design. No builds or launches for this critique."


def _run(rid, after=(), status=c.STATUS_READY):
    return c.SiblingRun(rid, rid, tuple(after), f"state/sizings/{rid}.yaml", status)


def _sizing(root: Path, rid: str, **fields) -> None:
    path = root / f"state/sizings/{rid}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"intent": "work", **fields}), encoding="utf-8")


def _seed(root: Path, runs, bound=()) -> None:
    parent = c.ParentRecord(PARENT, tuple(runs))
    rec = root / c.parent_record_rel(PARENT)
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text(json.dumps(parent.to_json()), encoding="utf-8")
    for rid in bound:
        st = root / c.status_rel(rid)
        st.parent.mkdir(parents=True, exist_ok=True)
        st.write_text(json.dumps({"status": c.STATUS_RUNNING, "parent_id": PARENT}), encoding="utf-8")


def _split(root: Path, build_intent: str, build_extra=None) -> None:
    _sizing(root, "R", research={"value_class": "scouts"})
    _sizing(root, "B", intent=build_intent, **(build_extra or {}))
    _seed(root, [_run("R"), _run("B", ["R"], c.STATUS_AFTER)], bound=["R"])


def test_read_only_build_slice_is_held_and_named_blocked_on_a_research_close(tmp_path: Path) -> None:
    _split(tmp_path, WITNESS)
    out = run_close.sibling_release(tmp_path, "R", None, closed_by="docs/plans/p.md")
    assert out["released"] == []
    assert out["blocked"] == [
        {"run_id": "B", "slice_sizing": "state/sizings/B.yaml", "reason": "read_only_ask"}
    ]


def test_landed_research_close_also_holds_the_read_only_build_slice(tmp_path: Path) -> None:
    _split(tmp_path, WITNESS)
    out = run_close.sibling_release(tmp_path, "R", SHA)
    assert out["released"] == [] and [b["run_id"] for b in out["blocked"]] == ["B"]


def test_control_build_slice_without_negation_is_released(tmp_path: Path) -> None:
    _split(tmp_path, "Implement the exporter.")
    out = run_close.sibling_release(tmp_path, "R", SHA)
    assert out["released"] == [fire_command("state/sizings/B.yaml")]
    assert out["blocked"] == []


def test_a_read_only_slice_carrying_a_research_block_is_not_held(tmp_path: Path) -> None:
    _split(tmp_path, WITNESS, build_extra={"research": {"value_class": "scouts"}})
    out = run_close.sibling_release(tmp_path, "R", SHA)
    assert out["released"] == [fire_command("state/sizings/B.yaml")]
    assert out["blocked"] == []


def test_unreadable_slice_sizing_releases_as_before_without_raising(tmp_path: Path) -> None:
    _split(tmp_path, WITNESS)
    (tmp_path / "state/sizings/B.yaml").write_text(": : [unterminated", encoding="utf-8")
    out = run_close.sibling_release(tmp_path, "R", SHA)
    assert out["released"] == [fire_command("state/sizings/B.yaml")]
    (tmp_path / "state/sizings/B.yaml").unlink()
    again = run_close.sibling_release(tmp_path, "R", SHA)
    assert again["released"] == [fire_command("state/sizings/B.yaml")]


def test_a_successor_of_the_held_slice_is_blocked_too(tmp_path: Path) -> None:
    _sizing(tmp_path, "R", research={"value_class": "scouts"})
    _sizing(tmp_path, "B", intent=WITNESS)
    _sizing(tmp_path, "D")
    _seed(
        tmp_path,
        [_run("R"), _run("B", ["R"], c.STATUS_AFTER), _run("D", ["B"], c.STATUS_AFTER)],
        bound=["R"],
    )
    out = run_close.sibling_release(tmp_path, "R", SHA)
    assert out["released"] == []
    assert [b["run_id"] for b in out["blocked"]] == ["B", "D"]
    assert out["blocked"][0]["reason"] == "read_only_ask" and "reason" not in out["blocked"][1]


def test_fire_next_sibling_never_dispatches_the_held_build_slice(tmp_path: Path) -> None:
    _split(tmp_path, WITNESS)
    run_close.sibling_release(tmp_path, "R", SHA)
    calls: list = []

    def submit(**kwargs):
        calls.append(kwargs)
        return {"refused": "must not be called"}

    reply = fire_next_sibling.fire_next_sibling(
        {"parent_id": PARENT, "session_id": "s", "caller": "claude-em"}, tmp_path, submit=submit,
        fire=lambda params, cwd: calls.append(params) or {},
    )
    assert calls == []
    assert reply["applied"] is False and reply["exit_code"] == 0
    assert reply["blocked"] == [
        {"run_id": "B", "slice_sizing": "state/sizings/B.yaml", "reason": "read_only_ask"}
    ]
